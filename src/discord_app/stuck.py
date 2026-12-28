"""Tell the owner when Radarr or Sonarr can't import a finished download. Only reports; never deletes or imports."""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from discord_app.db import Replacement, StuckDownload

log = logging.getLogger(__name__)

STATES = ("importPending", "importBlocked")
STUCK_LIMIT = timedelta(hours=2)
MESSAGE_LIMIT = 2000
FIRST_RUN_MARK = ""  # download_id of the row that says the first summary was sent


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_time(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
    except (AttributeError, ValueError, TypeError):
        return None


def size_text(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def group(records: list[dict], service: str) -> dict[str, dict]:
    """One entry per download: a season pack has a record for each episode."""
    found: dict[str, dict] = {}
    for r in records:
        did = r.get("downloadId")
        if not did or r.get("trackedDownloadState") not in STATES:
            continue
        g = found.setdefault(
            did, {"id": did, "service": service, "name": r.get("title") or "Unnamed download", "size": 0, "reasons": [], "added": None}
        )
        g["size"] = max(g["size"], r.get("size") or 0)  # every record has the size of the whole download
        added = parse_time(r.get("added"))
        if added and (g["added"] is None or added < g["added"]):
            g["added"] = added
        for status in r.get("statusMessages") or []:
            for text in status.get("messages") or []:
                if text not in g["reasons"]:
                    g["reasons"].append(text)
    return found


def line(d: dict) -> str:
    reason = "; ".join(d["reasons"]) or "no reason given"
    if len(reason) > 300:
        reason = reason[:297] + "..."
    name = d["name"] if len(d["name"]) <= 150 else d["name"][:147] + "..."
    return f"- {name} ({size_text(d['size'])}, {d['service']}): {reason}"


def messages(items: list[dict]) -> list[str]:
    """Group the lines into as few messages as fit, each under Discord's limit."""
    head = "These downloads finished but can't be imported (stuck for over 2 hours):"
    out, current = [], head
    for d in items:
        text = line(d)
        if len(current) + len(text) + 1 > MESSAGE_LIMIT - 40:
            out.append(current)
            current = head
        current += "\n" + text
    out.append(current)
    return out


class StuckWatcher:
    def __init__(self, bot):
        self.bot = bot

    async def _queue(self, name: str):
        client = getattr(self.bot, name, None)
        if client is None:
            return None
        try:
            return group(await client.get_queue(), name)
        except Exception as e:
            log.warning("Could not read the %s queue: %r", name, e)
            return None

    async def tick(self):
        owner = self.bot.settings.owner_discord_id
        if not owner:
            return
        seen = {}
        reachable = []
        for name in ("radarr", "sonarr"):
            queue = await self._queue(name)
            if queue is not None:
                reachable.append(name)
                seen.update(queue)
        if not reachable:
            return
        current = now()
        with self.bot.Session() as session:
            handled = {
                j.download_id for j in session.scalars(select(Replacement).where(Replacement.state == "active"))
                if j.download_id
            }
            rows = {r.download_id: r for r in session.scalars(select(StuckDownload))}
            for did, d in seen.items():
                if did not in rows:
                    rows[did] = StuckDownload(
                        download_id=did, service=d["service"], first_seen=min(current, d["added"] or current)
                    )
                    session.add(rows[did])
            # Forget unreported ones that left the queue, so a later stall starts the clock again
            for did, row in list(rows.items()):
                if did and not row.reported and row.service in reachable and did not in seen:
                    session.delete(row)
                    del rows[did]
            session.commit()
            first_run = FIRST_RUN_MARK not in rows
            due = [
                d for did, d in seen.items()
                if not rows[did].reported and did not in handled and current - rows[did].first_seen > STUCK_LIMIT
            ]
        if not due:
            return
        due.sort(key=lambda d: d["name"])
        if first_run:
            total = sum(d["size"] for d in due)
            texts = [
                f"{len(due)} finished download{'s' if len(due) != 1 else ''} can't be imported "
                f"({size_text(total)} in total) and {'have' if len(due) != 1 else 'has'} been stuck for over 2 hours. "
                "I'll message you about new ones."
            ]
        else:
            texts = messages(due)
        for text in texts:
            if await self.bot.notify(owner, text) is False:
                return  # try again next time
        with self.bot.Session() as session:
            for d in due:
                session.get(StuckDownload, d["id"]).reported = True
            if first_run:
                session.add(StuckDownload(download_id=FIRST_RUN_MARK, first_seen=current, reported=True))
            session.commit()
