"""Swap an existing file for another version, keeping the old one until the new one is ready.

Radarr and Sonarr won't import a version they rank the same as, or lower than, the current
file. When a requested replacement has downloaded, we check it with their import preview and
then run their manual import, which does the swap. The bot itself never deletes files.
"""
import logging
from datetime import datetime, timedelta, timezone

import discord
from sqlalchemy import select

from discord_app.db import Replacement

log = logging.getLogger(__name__)

START_LIMIT = timedelta(minutes=15)  # for the grab to show up in history
MISSING_LIMIT = timedelta(minutes=15)  # for a download that left the queue
IMPORT_GRACE = timedelta(minutes=3)  # let Radarr/Sonarr import it themselves first
STUCK_LIMIT = timedelta(hours=1)  # for a finished download with nothing we can import
TOTAL_LIMIT = timedelta(days=7)
MAX_ATTEMPTS = 2

# The only import objections we may override: the ones about ranking against the old file
OVERRIDABLE = ("not an upgrade for existing", "not a custom format upgrade", "not a quality revision upgrade")


class ReplaceError(Exception):
    """A problem to show to the user."""


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def item_ids(record: dict, service: str) -> set[int]:
    """Movie or episode ids that an import preview file belongs to."""
    if service == "radarr":
        movie_id = (record.get("movie") or {}).get("id")
        return {movie_id} if movie_id else set()
    return {e["id"] for e in record.get("episodes") or [] if e.get("id")}


def choose_files(preview: list[dict], service: str, targets: set[int]) -> tuple[list[dict], list[str]]:
    """Return (files that are safe to import, reasons others were refused)."""
    chosen, problems, covered = [], [], set()
    for file in sorted(preview, key=lambda f: f.get("size") or 0, reverse=True):
        blockers = [
            str(r.get("reason")) for r in file.get("rejections") or []
            if not str(r.get("reason")).lower().startswith(OVERRIDABLE)
        ]
        ids = item_ids(file, service)
        if blockers:
            problems += blockers
        elif not ids or not ids <= targets:
            problems.append("The file doesn't match what was requested")
        elif not file.get("path") or not file.get("quality"):
            problems.append("The file couldn't be identified")
        elif ids & covered:
            continue  # a smaller duplicate
        else:
            covered |= ids
            chosen.append(file)
    return chosen, list(dict.fromkeys(problems))


def release_titles(history: list[dict], file_ids: set[int]) -> list[str]:
    """Names of the releases that the given files came from."""
    downloads, titles = set(), set()
    for r in history:
        if r.get("eventType") == "downloadFolderImported" and str((r.get("data") or {}).get("fileId")) in {
            str(i) for i in file_ids
        }:
            titles.add(r.get("sourceTitle"))
            downloads.add(r.get("downloadId"))
    titles |= {
        r.get("sourceTitle") for r in history
        if r.get("eventType") == "grabbed" and r.get("downloadId") and r["downloadId"] in downloads
    }
    return sorted(t for t in titles if t)


class Replacer:
    def __init__(self, bot):
        self.bot = bot

    def _service(self, name: str):
        return self.bot.radarr if name == "radarr" else self.bot.sonarr

    async def _history(self, service: str, item_id: int, season: int | None) -> list[dict]:
        if service == "radarr":
            return await self.bot.radarr.get_history_for_movie(item_id)
        return await self.bot.sonarr.get_history_for_series(item_id, season_number=season)

    async def releases_to_avoid(self, service: str, item_id: int, season: int | None, file_ids: set[int]) -> dict[str, str]:
        """Map release name to the reason to avoid it."""
        with self.bot.Session() as session:
            rows = session.scalars(
                select(Replacement).where(
                    Replacement.service == service, Replacement.item_id == item_id, Replacement.state == "done"
                )
            )
            avoid = {title: "Someone replaced this version before" for row in rows for title in row.old_releases}
        history = await self._history(service, item_id, season)
        return avoid | {title: "This is the version you have now" for title in release_titles(history, file_ids)}

    async def start(
        self, *, service: str, item_id: int, title: str, files: dict[int, int], release: dict,
        user_id: int, season: int | None = None,
    ):
        """Grab a release and remember to swap it in. `files` maps movie/episode id to its current file id."""
        targets = set(files)
        if service == "sonarr" and not release.get("fullSeason"):
            targets = {e["id"] for e in release.get("mappedEpisodeInfo") or [] if e.get("id")} or targets
        with self.bot.Session() as session:
            active = session.scalars(
                select(Replacement).where(
                    Replacement.state == "active", Replacement.service == service, Replacement.item_id == item_id
                )
            )
            if any(targets & set(job.targets) for job in active):
                raise ReplaceError("A replacement for this is already on its way.")

        history = await self._history(service, item_id, season)
        job = Replacement(
            user_id=user_id,
            service=service,
            item_id=item_id,
            season=season,
            title=title,
            release_title=release.get("title") or "Unnamed release",
            release_guid=release["guid"],
            targets=sorted(targets),
            old_releases=release_titles(history, {files[t] for t in targets if files.get(t)}),
            last_history_id=max((r["id"] for r in history), default=0),
            created_at=now(),
        )
        # Saved first, so a restart can't lose track of a download that has begun
        with self.bot.Session() as session:
            session.add(job)
            session.commit()
        try:
            await self._service(service).post_release(release["guid"], int(release.get("indexerId") or 0))
        except Exception:
            with self.bot.Session() as session:
                session.delete(session.get(Replacement, job.id))
                session.commit()
            raise

    async def tick(self):
        """Move every active replacement forward."""
        with self.bot.Session() as session:
            ids = session.scalars(select(Replacement.id).where(Replacement.state == "active")).all()
        for job_id in ids:
            try:
                await self._process(job_id)
            except Exception:
                log.exception("Replacement %s could not be processed", job_id)

    async def _process(self, job_id: int):
        with self.bot.Session() as session:
            job = session.get(Replacement, job_id)
            if not job:
                return  # the grab failed in the meantime
            try:
                message = await self._advance(job)
            except Exception as e:
                log.warning("Replacement %s (%s) will be retried: %r", job.id, job.title, e)
                if now() - job.created_at <= TOTAL_LIMIT:
                    return
                message = self._finish(job, "failed", "It kept failing for 7 days.")
            session.commit()
        if message:
            log.info("Replacement %s (%s): %s %s", job.id, job.title, job.state, job.detail)
            await self._notify(job.user_id, message)

    async def _advance(self, job: Replacement) -> str | None:
        """Take one step. Returns a message for the user once the job is over."""
        service = self._service(job.service)
        history = [
            r for r in await self._history(job.service, job.item_id, job.season) if r["id"] > job.last_history_id
        ]

        if not job.download_id:
            grabs = [
                r for r in history
                if r.get("eventType") == "grabbed" and (r.get("data") or {}).get("guid") == job.release_guid
            ]
            if not grabs or not grabs[0].get("downloadId"):
                if now() - job.created_at > START_LIMIT:
                    return self._finish(job, "failed", "The download never started.")
                return None
            job.download_id = grabs[0]["downloadId"]
            if job.service == "sonarr":
                job.targets = sorted({r["episodeId"] for r in grabs if r.get("episodeId")}) or job.targets

        id_field = "movieId" if job.service == "radarr" else "episodeId"
        imported = {
            r.get(id_field) for r in history
            if r.get("eventType") == "downloadFolderImported" and r.get("downloadId") == job.download_id
        }
        remaining = set(job.targets) - imported
        if not remaining:
            return self._finish(job, "done")

        if job.command_id:
            command = await service.get_command(job.command_id)
            if command and command.get("status") in ("queued", "started"):
                return None
            job.command_id = None
            return None  # look at the history again next time

        if now() - job.created_at > TOTAL_LIMIT:
            return await self._give_up(job, imported, "The download didn't finish within 7 days.")

        item = next((q for q in await service.get_queue() if q.get("downloadId") == job.download_id), None)
        if not item:
            job.missing_since = job.missing_since or now()
            if now() - job.missing_since > MISSING_LIMIT:
                return await self._give_up(job, imported, "The download was removed before it could be imported.")
            return None
        job.missing_since = None

        state = item.get("trackedDownloadState")
        if state in ("failed", "failedPending"):
            return await self._give_up(job, imported, "The download failed.")
        if state not in ("importPending", "importBlocked"):
            job.stuck_since = None
            return None

        job.stuck_since = job.stuck_since or now()
        if now() - job.stuck_since < IMPORT_GRACE:
            return None
        preview = await service.preview_import(job.download_id)
        files, problems = choose_files(preview, job.service, set(job.targets))
        files = [f for f in files if item_ids(f, job.service) & remaining]
        if files and job.attempts < MAX_ATTEMPTS:
            command = await service.import_files(files, job.download_id)
            job.command_id = command.get("id")
            job.attempts += 1
            return None
        if files or now() - job.stuck_since > STUCK_LIMIT:
            reason = "; ".join(problems[:3]) or (
                "The import didn't work." if files else "No video was found; it may need extracting."
            )
            return await self._give_up(job, imported, reason)
        return None

    async def _give_up(self, job: Replacement, imported: set, reason: str) -> str:
        if imported:
            return self._finish(job, "done", f"{len(set(job.targets) - imported)} episode(s) were not replaced: {reason}")
        current = await self._service(job.service).current_files(job.item_id)
        if any(current.get(t) for t in job.targets):
            reason += " Your current copy is still there."
        else:
            log.error("Replacement %s (%s) failed and no file is present", job.id, job.title)
            reason += " ⚠️ There is no copy in the library right now, so please tell the server owner."
        return self._finish(job, "failed", reason)

    @staticmethod
    def _finish(job: Replacement, state: str, detail: str = "") -> str:
        job.state, job.detail = state, detail
        if state == "done":
            return f"✅ **{job.title}** was replaced with the version you picked. {detail}".strip()
        return f"❌ Couldn't replace **{job.title}**. {detail}"

    async def _notify(self, user_id: int, message: str):
        try:
            user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
            await user.send(message)
        except discord.HTTPException as e:
            log.warning("Could not send a direct message: %s", e)

    def recent(self, user_id: int, limit: int = 10) -> list[Replacement]:
        with self.bot.Session() as session:
            query = select(Replacement).where(Replacement.user_id == user_id)
            return list(session.scalars(query.order_by(Replacement.id.desc()).limit(limit)))
