"""Tests for telling the owner about stuck downloads."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import discord_app.stuck as s
from discord_app.db import Replacement, init_engine, make_session_factory

OWNER = 42
GB = 1024**3


def rec(did, title="Movie", size=GB, state="importBlocked", reason="No files found", added=None):
    return {
        "downloadId": did, "title": title, "size": size, "trackedDownloadState": state,
        "statusMessages": [{"title": title, "messages": [reason]}], "added": added,
    }


class Harness:
    def __init__(self):
        self.bot = SimpleNamespace(
            radarr=AsyncMock(), sonarr=AsyncMock(), notify=AsyncMock(return_value=True),
            settings=SimpleNamespace(owner_discord_id=OWNER),
            Session=make_session_factory(init_engine(":memory:")),
        )
        self.bot.radarr.get_queue.return_value = []
        self.bot.sonarr.get_queue.return_value = []
        self.watcher = s.StuckWatcher(self.bot)
        self.clock = s.now()

    async def tick(self, minutes=30):
        self.clock += timedelta(minutes=minutes)
        await self.watcher.tick()

    @property
    def sent(self):
        return [c.args[1] for c in self.bot.notify.call_args_list]


@pytest.fixture
def h(monkeypatch):
    h = Harness()
    monkeypatch.setattr(s, "now", lambda: h.clock)
    return h


async def first_summary(h):
    """Get past the first-run summary."""
    h.bot.radarr.get_queue.return_value = [rec("old")]
    await h.tick()
    await h.tick(150)
    h.bot.notify.reset_mock()


async def test_off_without_owner(h):
    h.bot.settings.owner_discord_id = None
    h.bot.radarr.get_queue.return_value = [rec("a")]
    await h.tick(300)
    h.bot.radarr.get_queue.assert_not_called()
    assert not h.sent


async def test_waits_two_hours(h):
    await first_summary(h)
    h.bot.radarr.get_queue.return_value = [rec("old"), rec("a", "Stuck Movie", 2 * GB, reason="Archive")]
    await h.tick()
    await h.tick(90)
    assert not h.sent
    await h.tick(31)
    assert len(h.sent) == 1
    assert "Stuck Movie" in h.sent[0] and "2.0 GB" in h.sent[0] and "Archive" in h.sent[0]
    await h.tick()
    assert len(h.sent) == 1  # not twice


async def test_ignores_other_states(h):
    await first_summary(h)
    h.bot.radarr.get_queue.return_value = [rec("a", state="downloading"), rec("b", state="importPending")]
    await h.tick()
    await h.tick(150)
    assert len(h.sent) == 1
    assert h.sent[0].count("\n- ") == 1


async def test_first_run_is_one_summary(h):
    h.bot.radarr.get_queue.return_value = [rec(str(i), f"Movie {i}") for i in range(3)]
    h.bot.sonarr.get_queue.return_value = [rec("s", "Show", 3 * GB)]
    await h.tick()
    await h.tick(150)
    assert len(h.sent) == 1
    assert "4 finished downloads" in h.sent[0] and "6.0 GB" in h.sent[0] and "Movie 0" not in h.sent[0]


async def test_season_pack_is_one_download(h):
    await first_summary(h)
    # Sonarr puts the size of the whole download on every episode
    h.bot.sonarr.get_queue.return_value = [rec("pack", "Show S01", GB, "importPending", f"Episode {i}") for i in range(10)]
    await h.tick()
    await h.tick(150)
    assert len(h.sent) == 1
    assert h.sent[0].count("\n- ") == 1 and "(1.0 GB," in h.sent[0]


async def test_restart_does_not_repeat(h):
    await first_summary(h)
    # Sonarr puts the size of the whole download on every episode
    h.bot.radarr.get_queue.return_value = [rec("old"), rec("a")]
    await h.tick()
    await h.tick(150)
    assert len(h.sent) == 1
    again = s.StuckWatcher(h.bot)  # same database, new process
    await again.tick()
    assert len(h.sent) == 1


async def test_restart_remembers_first_seen(h):
    await first_summary(h)
    # Sonarr puts the size of the whole download on every episode
    h.bot.radarr.get_queue.return_value = [rec("old"), rec("a")]
    await h.tick()
    h.clock += timedelta(minutes=150)
    await s.StuckWatcher(h.bot).tick()
    assert len(h.sent) == 1


async def test_radarr_outage_still_reports_sonarr(h):
    await first_summary(h)
    # Sonarr puts the size of the whole download on every episode
    h.bot.radarr.get_queue.side_effect = httpx.ConnectError("down")
    h.bot.sonarr.get_queue.return_value = [rec("a", "Show")]
    await h.tick()
    await h.tick(150)
    assert len(h.sent) == 1 and "Show" in h.sent[0]


async def test_outage_keeps_the_clock(h):
    await first_summary(h)
    # Sonarr puts the size of the whole download on every episode
    h.bot.radarr.get_queue.return_value = [rec("old"), rec("a")]
    await h.tick()
    h.bot.radarr.get_queue.side_effect = httpx.ConnectError("down")
    await h.tick(150)
    assert not h.sent
    h.bot.radarr.get_queue.side_effect = None
    await h.tick()
    assert len(h.sent) == 1


async def test_both_down_does_nothing(h):
    h.bot.radarr.get_queue.side_effect = httpx.ConnectError("down")
    h.bot.sonarr.get_queue.side_effect = httpx.ConnectError("down")
    await h.tick()
    assert not h.sent


async def test_skips_active_replacement(h):
    await first_summary(h)
    # Sonarr puts the size of the whole download on every episode
    with h.bot.Session() as session:
        session.add(Replacement(
            user_id=1, service="radarr", item_id=1, title="M", release_title="r", release_guid="g",
            targets=[1], old_releases=[], last_history_id=0, created_at=h.clock, download_id="a",
        ))
        session.commit()
    h.bot.radarr.get_queue.return_value = [rec("old"), rec("a")]
    await h.tick()
    await h.tick(150)
    assert not h.sent


async def test_many_split_under_limit(h):
    await first_summary(h)
    # Sonarr puts the size of the whole download on every episode
    h.bot.radarr.get_queue.return_value = [
        rec(str(i), "N" * 140, reason="R" * 400) for i in range(30)
    ]
    await h.tick()
    await h.tick(150)
    assert len(h.sent) > 1 and all(len(m) < 2000 for m in h.sent)
    assert sum(m.count("\n- ") for m in h.sent) == 30


async def test_failed_message_is_retried(h):
    await first_summary(h)
    # Sonarr puts the size of the whole download on every episode
    h.bot.notify.return_value = False
    h.bot.radarr.get_queue.return_value = [rec("old"), rec("a")]
    await h.tick()
    await h.tick(150)
    h.bot.notify.return_value = True
    await h.tick()
    assert len(h.sent) == 2
