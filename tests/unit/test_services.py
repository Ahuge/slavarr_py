"""Tests for the requests sent to Radarr, Sonarr and Transmission."""
import json

import httpx
import pytest

from discord_app.services.radarr import RadarrClient
from discord_app.services.sonarr import SonarrClient
from discord_app.services.transmission import TransmissionClient


async def serve(client, handler):
    """Send a client's requests to `handler`; returns the requests it received."""
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    await client.close()
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(record))
    return seen


def reply(data, status=200):
    return lambda request: httpx.Response(status, json=data)


def body(request):
    return json.loads(request.content)


@pytest.fixture
def radarr():
    return RadarrClient("http://radarr/", "key")


@pytest.fixture
def sonarr():
    return SonarrClient("http://sonarr/", "key")


class TestRadarr:
    async def test_add_movie(self, radarr):
        seen = await serve(radarr, reply({"id": 1}))
        assert await radarr.add_movie(9, 4, "/kidsmovies", True) == {"id": 1}
        assert seen[0].headers["X-Api-Key"] == "key"
        assert body(seen[0]) == {
            "tmdbId": 9, "qualityProfileId": 4, "rootFolderPath": "/kidsmovies",
            "monitored": True, "addOptions": {"searchForMovie": True},
        }

    async def test_grab_and_search(self, radarr):
        seen = await serve(radarr, reply({}))
        await radarr.post_release("guid", 3)
        await radarr.trigger_movie_search(7)
        assert [body(r) for r in seen] == [{"guid": "guid", "indexerId": 3}, {"name": "MoviesSearch", "movieIds": [7]}]

    async def test_lookups(self, radarr):
        await serve(radarr, reply([{"id": 1}]))
        assert await radarr.get_existing_by_tmdb(9) == {"id": 1}
        assert await radarr.get_releases(1) == [{"id": 1}]
        assert await radarr.get_history_for_movie(1) == [{"id": 1}]
        await serve(radarr, reply([]))
        assert await radarr.get_existing_by_tmdb(9) is None

    async def test_missing_movie(self, radarr):
        await serve(radarr, reply({}, 404))
        assert await radarr.get_movie_by_id(1) is None
        assert await radarr.current_files(1) == {}
        assert await radarr.get_command(1) is None


class TestSonarr:
    async def test_add_series(self, sonarr):
        show = {"tvdbId": 5, "title": "Show", "titleSlug": "show", "seasons": [{"seasonNumber": 1}]}
        seen = await serve(sonarr, lambda r: httpx.Response(200, json=[show] if r.method == "GET" else {"id": 8}))
        seasons = [{"seasonNumber": 1, "monitored": True}]
        assert await sonarr.add_series(5, None, 4, "/kidstv", seasons_override=seasons) == {"id": 8}
        assert seen[0].url.params["term"] == "tvdb:5"
        sent = body(seen[1])
        assert (sent["rootFolderPath"], sent["seasons"], sent["qualityProfileId"]) == ("/kidstv", seasons, 4)

    async def test_add_unknown_series(self, sonarr):
        await serve(sonarr, reply([]))
        with pytest.raises(RuntimeError, match="not found"):
            await sonarr.add_series(None, 6, 4, "/tv")

    async def test_commands(self, sonarr):
        seen = await serve(sonarr, reply({}))
        await sonarr.season_search(8, 2)
        await sonarr.trigger_series_search(8)
        await sonarr.post_release("guid", 3)
        assert [body(r) for r in seen] == [
            {"name": "SeasonSearch", "seriesId": 8, "seasonNumber": 2},
            {"name": "SeriesSearch", "seriesId": 8},
            {"guid": "guid", "indexerId": 3},
        ]

    async def test_lookup_and_updates(self, sonarr):
        seen = await serve(sonarr, reply([{"id": 8}]))
        assert await sonarr.series_lookup(5, None) == {"id": 8}
        assert await sonarr.series_lookup(None, 6) == {"id": 8}
        assert await sonarr.series_lookup(None, None) is None
        assert await sonarr.get_existing_by_ids(5, None) == {"id": 8}
        assert [r.url.params.get("term") for r in seen[:2]] == ["tvdb:5", "tmdb:6"]
        seen = await serve(sonarr, reply({"id": 8, "qualityProfileId": 1}))
        await sonarr.set_quality_profile(8, 4)
        assert (seen[1].method, body(seen[1])["qualityProfileId"]) == ("PUT", 4)

    async def test_only_an_unambiguous_match_is_used(self, sonarr):
        await serve(sonarr, reply([{"id": 8, "title": "A", "tvdbId": 5}]))
        assert (await sonarr.get_series_by_tvdb_or_tmdb(5, None))["id"] == 8
        await serve(sonarr, reply([{"id": 8, "title": "A"}, {"id": 9, "title": "B"}]))
        assert await sonarr.get_series_by_tvdb_or_tmdb(None, 6) is None

    async def test_season_counts_and_files(self, sonarr):
        await serve(sonarr, reply([
            {"id": 80, "seasonNumber": 1, "hasFile": True, "episodeFileId": 500},
            {"id": 81, "seasonNumber": 1, "hasFile": False, "episodeFileId": 0},
        ]))
        assert (await sonarr.season_file_counts(8))[1] == {"total": 2, "have": 1}
        assert await sonarr.current_files(8) == {80: 500}


class TestTransmission:
    async def test_renews_its_session(self):
        def handler(request):
            if request.headers.get("X-Transmission-Session-Id") != "abc":
                return httpx.Response(409, headers={"X-Transmission-Session-Id": "abc"})
            return httpx.Response(200, json={"arguments": {"torrents": [{"id": 1}]}})

        client = TransmissionClient("http://t/rpc")
        seen = await serve(client, handler)
        assert await client.get_by_hash("HASH") == {"id": 1}
        await client.get_by_hash("HASH")
        assert len(seen) == 3  # only the first call had to renew
        assert body(seen[-1])["arguments"]["ids"] == ["HASH"]

    async def test_unknown_torrent(self):
        client = TransmissionClient("http://t/rpc")
        await serve(client, reply({"arguments": {"torrents": []}}))
        assert await client.get_by_hash("HASH") is None
