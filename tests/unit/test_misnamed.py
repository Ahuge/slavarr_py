"""Tests for importing a season's one misnamed episode. Modelled on a real download (Bookish season 1)."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import discord_app.misnamed as m
import discord_app.stuck as s
from discord_app.db import Replacement, init_engine, make_session_factory
from discord_app.services.sonarr import SonarrClient

ALREADY = {"reason": "Episode file already imported at 12/27/2026 19:50:55"}
WHOLE = {"reason": "Single episode file contains all episodes in seasons. Review file name or manually import"}


def episode(n, season=1, has=True, aired="2025-07-16T20:00:00Z"):
    return {"id": season * 100 + n, "seasonNumber": season, "episodeNumber": n, "title": f"Part {n}", "runtime": 50,
            "hasFile": has, "episodeFileId": 9 if has else 0, "airDateUtc": aired}


def file(name, numbers, rejections=(ALREADY,), size=600):
    return {"path": f"/dl/{name}.mkv", "size": size, "quality": {"q": 1}, "series": {"id": 194, "title": "Show"},
            "episodes": [episode(n) for n in numbers], "rejections": list(rejections)}


def odd(**extra):
    return {**file("Show-S01", range(1, 7), (ALREADY, WHOLE), 620), **extra}


def episodes(*missing):
    return [episode(n, has=n not in missing) for n in range(1, 7)] + [episode(1, season=2, has=False)]


PACK = [file(f"Show.S01E0{n}", [n]) for n in range(2, 7)]


def test_finds_the_missing_episode():
    f, e = m.match([odd(), *PACK], episodes(1))
    assert f["path"] == "/dl/Show-S01.mkv" and e["id"] == 101


@pytest.mark.parametrize("preview, eps", [
    ([odd(), odd(), *PACK], episodes(1)),  # two odd files
    ([odd(), *PACK[1:]], episodes(1, 2)),  # two missing
    ([odd(), *PACK], episodes()),  # it has a file already
    ([odd(size=1250), *PACK], episodes(1)),  # probably two episodes in one
    ([odd(size=100), *PACK], episodes(1)),  # a sample or an extra
    ([odd(rejections=[WHOLE, {"reason": "Not enough free space"}]), *PACK], episodes(1)),
    ([odd(), *PACK, file("Extra", [])], episodes(1)),  # another file nobody can place
    ([odd(), {**PACK[0], "episodes": [episode(1, season=2)]}, *PACK[1:]], episodes(1)),  # more than one season
    ([odd(quality=None), *PACK], episodes(1)),
    ([odd(), PACK[0]], [episode(1, has=False), episode(2)]),  # too little to compare with
    (PACK, episodes(1)),
    ([], []),
])
def test_leaves_doubtful_ones_alone(preview, eps):
    assert m.match(preview, eps) is None


def test_episodes_that_have_not_aired_do_not_count():
    later = episode(7, has=False, aired="2999-01-01T00:00:00Z")
    assert m.match([odd(), *PACK], episodes(1) + [later])[1]["id"] == 101


@pytest.mark.parametrize("text, expected", [("50:30", 50.5), ("1:02:00", 62), ("1:02:00.5", 62), (None, None), ("", None)])
def test_minutes(text, expected):
    assert m.minutes(text) == expected


def test_length_note():
    assert "⚠️" not in m.length_note(50.7, 50)
    assert "⚠️" in m.length_note(101, 50)
    assert "couldn't check" in m.length_note(None, 50)


class Sonarr:
    """Answers Sonarr's requests, and imports what it is asked to."""

    def __init__(self, renames=True, works=True, command="completed"):
        self.renames, self.works, self.command = renames, works, command
        self.eps, self.commands = episodes(1), []
        self.client = SonarrClient("http://host", "key")
        self.client._client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request):
        path = request.url.path.removeprefix("/api/v3/")
        if request.method == "POST":
            body = json.loads(request.content)
            self.commands.append(body)
            if self.works:
                self.eps = episodes()
            return httpx.Response(200, json={"id": 5})
        if path == "command/5" and self.command is None:
            return httpx.Response(500)
        records = [] if self.commands and self.works else [
            {"downloadId": "D", "title": "Show S01", "size": 1, "seriesId": 194, "trackedDownloadState": "importBlocked",
             "statusMessages": [{"messages": [ALREADY["reason"], WHOLE["reason"]]}]}
        ] * 6
        return httpx.Response(200, json={
            "config/naming": {"renameEpisodes": self.renames}, "manualimport": [odd(), *PACK], "episode": self.eps,
            "command/5": {"status": self.command}, "episodefile/9": {"mediaInfo": {"runTime": "50:44"}},
            "queue": {"records": records},
        }[path])


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(m.asyncio, "sleep", AsyncMock())

    async def _run(sonarr, ticks=1, job=None):
        bot = SimpleNamespace(
            radarr=None, sonarr=sonarr.client, notify=AsyncMock(return_value=True),
            settings=SimpleNamespace(owner_discord_id=42), Session=make_session_factory(init_engine(":memory:")),
        )
        if job:
            with bot.Session() as session:
                session.add(job)
                session.commit()
        watcher = s.StuckWatcher(bot)
        for _ in range(ticks):
            await watcher.tick()
        return [c.args[1] for c in bot.notify.call_args_list]
    return _run


async def test_imports_it_and_tells_the_owner(run):
    sonarr = Sonarr()
    sent = await run(sonarr, ticks=2)
    (command,) = sonarr.commands
    (sent_file,) = command["files"]
    assert (sent_file["path"], sent_file["episodeIds"], sent_file["downloadId"]) == ("/dl/Show-S01.mkv", [101], "D")
    assert len(sent) == 1 and "Show S01E01" in sent[0] and "51 minutes" in sent[0] and "⚠️" not in sent[0]


async def test_needs_renaming_to_be_on(run):
    sonarr = Sonarr(renames=False)
    assert await run(sonarr) == [] and not sonarr.commands


async def test_failed_import_is_tried_once(run):
    sonarr = Sonarr(works=False)
    assert await run(sonarr, ticks=3) == [] and len(sonarr.commands) == 1


@pytest.mark.parametrize("command", ["started", None])  # still running, or Sonarr stops answering
async def test_tells_the_owner_about_an_import_it_cannot_confirm(run, command):
    sonarr = Sonarr(works=False, command=command)
    sent = await run(sonarr, ticks=2)
    assert len(sonarr.commands) == 1
    assert len(sent) == 1 and "Show S01E01" in sent[0] and "couldn't confirm" in sent[0]


async def test_leaves_replacements_to_the_replacer(run):
    sonarr = Sonarr()
    job = Replacement(
        user_id=1, service="sonarr", item_id=194, title="Show", release_title="r", release_guid="g", targets=[101],
        old_releases=[], download_id="D", last_history_id=0, created_at=s.now(),
    )
    assert await run(sonarr, job=job) == [] and not sonarr.commands
