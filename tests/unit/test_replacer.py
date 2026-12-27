"""Tests for swapping a file, step by step, against fake Radarr and Sonarr servers."""
import json
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import httpx
import pytest

import discord_app.replacer as rp
from discord_app.discord_bot import SlavarrBot
from discord_app.db import init_engine, make_session_factory
from discord_app.services.radarr import RadarrClient
from discord_app.services.sonarr import SonarrClient

NOT_AN_UPGRADE = {"reason": "Not an upgrade for existing movie file. Existing quality: X. New Quality Y."}
NEW = {"guid": "new", "indexerId": 1, "title": "New.Release"}


class FakeServer:
    """Answers the Radarr/Sonarr requests the replacer makes."""

    def __init__(self, service, ids, old_file=70):
        self.service, self.ids = service, ids
        self.files = {i: old_file + n for n, i in enumerate(ids)}
        self.id_field = "movieId" if service == "radarr" else "episodeId"
        self.queue, self.preview, self.commands = [], [], []
        self.command_status, self.down, self.import_works, self.grab_ok = "completed", False, True, True
        self.history = []
        for i in ids:
            self.log("grabbed", i, "OLD", "Old.Release")
            self.log("downloadFolderImported", i, "OLD", "Old.Release", fileId=str(self.files[i]))

    def log(self, event, item, download, title, **data):
        self.history.append(
            {"id": len(self.history) + 1, "eventType": event, self.id_field: item, "downloadId": download,
             "sourceTitle": title, "data": data}
        )

    def import_file(self, item):
        self.files[item] += 1000
        self.log("downloadFolderImported", item, "NEW", "New.Release", fileId=str(self.files[item]))

    def state(self, value):
        self.queue = [{"downloadId": "NEW", "trackedDownloadState": value}]

    def file(self, *items, size=100, rejections=(NOT_AN_UPGRADE,), **extra):
        owner = {"movie": {"id": items[0]}} if self.service == "radarr" else {
            "series": {"id": 8}, "episodes": [{"id": i} for i in items]}
        return {"path": f"/dl/{items}-{size}", "size": size, "quality": {"q": 1}, "rejections": list(rejections), **owner, **extra}

    def handle(self, request):
        if self.down:
            raise httpx.ConnectError("down")
        path = request.url.path.removeprefix("/api/v3/")
        if request.method == "POST":
            body = json.loads(request.content)
            if path == "release":
                if not self.grab_ok:
                    return httpx.Response(500)
                for i in self.ids:
                    self.log("grabbed", i, "NEW", "New.Release", guid=body["guid"])
                self.state("downloading")
            elif path == "command":
                self.commands.append(body)
                if self.import_works:
                    for f in body["files"]:
                        for i in [f["movieId"]] if self.service == "radarr" else f["episodeIds"]:
                            self.import_file(i)
            return httpx.Response(200, json={"id": 5})
        data = {
            "queue": self.queue,
            "manualimport": self.preview,
            "command/5": {"status": self.command_status},
            "history/movie": self.history,
            "history/series": self.history,
            "movie/7": {"id": 7, "movieFile": {"id": self.files.get(7)} if self.files.get(7) else None},
            "episode": [{"id": i, "episodeFileId": f} for i, f in self.files.items()],
        }
        return httpx.Response(200, json=data[path])


class Harness:
    def __init__(self, service, ids):
        self.server = FakeServer(service, ids)
        self.user = SimpleNamespace(send=AsyncMock())
        client = (RadarrClient if service == "radarr" else SonarrClient)("http://host", "key")
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(self.server.handle))
        self.bot = SimpleNamespace(
            radarr=client, sonarr=client, Session=make_session_factory(init_engine(":memory:")),
            get_user=lambda _: self.user, fetch_user=AsyncMock(),
        )
        self.bot.notify = partial(SlavarrBot.notify, self.bot)
        self.replacer = rp.Replacer(self.bot)
        self.service = service
        self.clock = rp.now()

    async def start(self, release=NEW):
        await self.replacer.start(
            service=self.service, item_id=7 if self.service == "radarr" else 8, title="Title",
            files=dict(self.server.files), release=release, user_id=1,
            season=None if self.service == "radarr" else 1,
        )

    async def tick(self, minutes=1, times=1):
        for _ in range(times):
            self.clock += timedelta(minutes=minutes)
            await self.replacer.tick()

    @property
    def job(self):
        return self.replacer.recent(1)[0]

    @property
    def message(self):
        return self.user.send.call_args.args[0]


@pytest.fixture
def make(monkeypatch):
    def _make(service="radarr", ids=(7,)):
        h = Harness(service, ids)
        monkeypatch.setattr(rp, "now", lambda: h.clock)
        return h
    return _make


class TestMovie:
    async def test_full_replacement(self, make):
        h = make()
        await h.start()
        await h.tick(times=5)
        assert h.server.files == {7: 70} and not h.server.commands  # untouched while downloading
        h.server.state("importPending")
        h.server.preview = [h.server.file(7), h.server.file(7, size=1, rejections=[{"reason": "Sample"}])]
        await h.tick()
        assert not h.server.commands  # Radarr gets the first try
        await h.tick(times=5)
        assert len(h.server.commands) == 1
        assert [f["path"] for f in h.server.commands[0]["files"]] == ["/dl/(7,)-100"]
        assert h.server.commands[0]["files"][0]["downloadId"] == "NEW"
        assert h.job.state == "done"
        h.user.send.assert_awaited_once()
        assert "is now the version you picked" in h.message

    async def test_pick_wins_over_the_automatic_download(self, make):
        """Radarr grabbed a version by itself, and imports it before the picked one."""
        h = make()
        h.server.files[7] = 0  # just added
        await h.start()
        h.server.files[7] = 71
        h.server.log("downloadFolderImported", 7, "AUTO", "Auto.Release", fileId="71")
        await h.tick()
        assert h.job.state == "active"
        h.server.state("importPending")
        h.server.preview = [h.server.file(7)]
        await h.tick(times=6)
        assert h.job.state == "done" and h.server.files == {7: 1071}

    async def test_radarr_imports_it_itself(self, make):
        h = make()
        await h.start()
        h.server.import_file(7)
        await h.tick()
        assert h.job.state == "done" and not h.server.commands

    @pytest.mark.parametrize(
        "change",
        [
            {"rejections": [{"reason": "Episode 5x02 was not found in the grabbed release"}]},
            {"rejections": [NOT_AN_UPGRADE, {"reason": "Not enough free space"}]},
            {"movie": {"id": 999}},
            {"movie": None},
            {"quality": None},
        ],
    )
    async def test_never_imports_a_doubtful_file(self, make, change):
        h = make()
        await h.start()
        h.server.state("importBlocked")
        h.server.preview = [{**h.server.file(7), **change}]
        await h.tick(times=70)
        assert not h.server.commands and h.server.files == {7: 70}
        assert h.job.state == "failed"
        assert "current copy is still there" in h.message

    async def test_archives_are_explained(self, make):
        h = make()
        await h.start()
        h.server.state("importPending")
        await h.tick(times=70)
        assert "may need extracting" in h.message

    async def test_import_that_does_nothing_stops_after_two_tries(self, make):
        h = make()
        await h.start()
        h.server.import_works = False
        h.server.state("importPending")
        h.server.preview = [h.server.file(7)]
        await h.tick(times=20)
        assert len(h.server.commands) == 2 and h.job.state == "failed"

    async def test_waits_for_a_running_import(self, make):
        h = make()
        await h.start()
        h.server.import_works, h.server.command_status = False, "started"
        h.server.state("importPending")
        h.server.preview = [h.server.file(7)]
        await h.tick(times=30)
        assert len(h.server.commands) == 1 and h.job.state == "active"

    async def test_missing_copy_is_flagged(self, make):
        h = make()
        await h.start()
        await h.tick()
        h.server.files = {}
        h.server.state("failed")
        await h.tick()
        assert "no copy in the library" in h.message

    async def test_removed_download(self, make):
        h = make()
        await h.start()
        await h.tick()
        h.server.queue = []
        await h.tick(times=10)
        assert h.job.state == "active"
        await h.tick(times=10)
        assert "removed before it could be imported" in h.message

    async def test_never_started(self, make):
        h = make()
        await h.start()
        h.server.history = h.server.history[:2]
        await h.tick(times=20)
        assert "never started" in h.message

    async def test_too_slow(self, make):
        h = make()
        await h.start()
        await h.tick()
        await h.tick(minutes=60 * 24 * 8)
        assert "7 days" in h.message

    async def test_survives_an_outage(self, make):
        h = make()
        await h.start()
        h.server.down = True
        await h.tick(times=30)
        assert h.job.state == "active"
        h.server.down = False
        h.server.import_file(7)
        await h.tick()
        assert h.job.state == "done"

    async def test_long_outage_ends(self, make):
        h = make()
        await h.start()
        h.server.down = True
        await h.tick(minutes=60 * 24 * 8)
        assert h.job.state == "failed"


class TestStarting:
    async def test_one_replacement_at_a_time(self, make):
        h = make()
        await h.start()
        with pytest.raises(rp.ReplaceError):
            await h.start()

    async def test_failed_grab_leaves_nothing_behind(self, make):
        h = make()
        h.server.grab_ok = False
        with pytest.raises(httpx.HTTPStatusError):
            await h.start()
        assert h.replacer.recent(1) == []

    async def test_remembers_bad_versions(self, make):
        h = make()
        assert await h.replacer.releases_to_avoid("radarr", 7, None, {70}) == {
            "Old.Release": "This is the version you have now"
        }
        await h.start()
        h.server.import_file(7)
        await h.tick()
        assert await h.replacer.releases_to_avoid("radarr", 7, None, {1070}) == {
            "Old.Release": "Someone replaced this version before",
            "New.Release": "This is the version you have now",
        }

    async def test_blocked_direct_messages_are_tolerated(self, make):
        h = make()
        h.user.send.side_effect = discord.Forbidden(MagicMock(status=403, reason="no"), "no")
        await h.start()
        h.server.import_file(7)
        await h.tick()
        assert h.job.state == "done"


class TestShow:
    PACK = {**NEW, "fullSeason": True}

    async def test_season(self, make):
        h = make("sonarr", (80, 81))
        await h.start(self.PACK)
        h.server.state("importPending")
        h.server.preview = [h.server.file(80), h.server.file(81)]
        await h.tick(times=8)
        files = h.server.commands[0]["files"]
        assert [(f["seriesId"], f["episodeIds"]) for f in files] == [(8, [80]), (8, [81])]
        assert h.job.state == "done" and h.job.detail == ""

    async def test_only_the_leftovers_are_imported(self, make):
        h = make("sonarr", (80, 81))
        await h.start(self.PACK)
        h.server.import_file(80)
        h.server.state("importPending")
        h.server.preview = [h.server.file(80), h.server.file(81)]
        await h.tick(times=8)
        assert [f["episodeIds"] for f in h.server.commands[0]["files"]] == [[81]]
        assert h.job.state == "done"

    async def test_partial_result_is_reported(self, make):
        h = make("sonarr", (80, 81))
        await h.start(self.PACK)
        h.server.state("importPending")
        h.server.preview = [h.server.file(80), h.server.file(81, rejections=[{"reason": "Unknown episode"}])]
        await h.tick(times=70)
        assert "1 episode(s) were not replaced: Unknown episode" in h.message
        assert h.server.files[81] == 71

    async def test_different_episodes_can_run_together(self, make):
        h = make("sonarr", (80, 81))
        await h.start({**NEW, "mappedEpisodeInfo": [{"id": 80}]})
        await h.start({**NEW, "guid": "other", "mappedEpisodeInfo": [{"id": 81}]})
        with pytest.raises(rp.ReplaceError):
            await h.start(self.PACK)
