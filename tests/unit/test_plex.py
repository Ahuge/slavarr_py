"""Tests for the Plex library checks, using the XML that Plex really sends."""
import httpx
import pytest

from discord_app.services.plex import PlexClient

MOVIES = """<MediaContainer size="2">
<Video ratingKey="1" type="movie" title="Moonfall" year="2022"><Guid id="imdb://tt5834426"/><Guid id="tmdb://406759"/></Video>
<Video ratingKey="2" type="movie" title="No Extras"/>
</MediaContainer>"""
SHOWS = """<MediaContainer size="1">
<Directory ratingKey="3" type="show" title="1923" year="2022"><Guid id="tvdb://1"/><Guid id="tmdb://2"/></Directory>
</MediaContainer>"""


@pytest.fixture
async def make():
    clients = []

    def _make(**sections):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, text=SHOWS if request.url.params.get("type") == "2" else MOVIES)

        client = PlexClient("http://plex/", "token", **sections)
        clients.append(client._client)
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        clients.append(client)
        return client, requests

    yield _make
    for c in clients:
        await (c.close() if isinstance(c, PlexClient) else c.aclose())


@pytest.mark.parametrize(
    "query,found",
    [
        ({"tmdb_id": 406759, "title": "Another title"}, True),
        ({"imdb_id": "tt5834426"}, True),
        ({"title": "moonfall", "year": 2022}, True),
        ({"title": "Moonfall", "year": 1999}, False),
        ({"title": "Moonfall"}, False),
        ({"tmdb_id": 40675}, False),
        ({}, False),
    ],
)
async def test_movie_exists(make, query, found):
    client, _ = make(movies_section_id=1)
    assert await client.movie_exists(**query) is found


@pytest.mark.parametrize(
    "query,found",
    [({"tvdb_id": 1}, True), ({"tmdb_id": 2}, True), ({"title": "1923", "year": 2022}, True), ({"tvdb_id": 9}, False)],
)
async def test_series_exists(make, query, found):
    client, _ = make(shows_section_id=2)
    assert await client.series_exists(**query) is found


async def test_sections(make):
    client, requests = make(movies_section_id=1, shows_section_id=2)
    await client.search_series("x")
    await client.search_series("x", series_section_id=6)
    await client.search_movies("x")
    assert [r.url.path for r in requests] == [f"/library/sections/{n}/all" for n in (2, 6, 1)]
    assert all(r.url.params["includeGuids"] == "1" for r in requests)


async def test_searches_everywhere_without_sections(make):
    client, requests = make()
    assert await client.movie_exists(title="Moonfall", year=2022)
    await client.search_series("1923")
    assert [(r.url.path, r.url.params["query"]) for r in requests] == [("/search", "Moonfall"), ("/search", "1923")]


async def test_library_is_fetched_once_per_search(make, monkeypatch):
    client, requests = make(movies_section_id=1)
    now = [0.0]
    monkeypatch.setattr("discord_app.services.plex.time.monotonic", lambda: now[0])
    for n in range(10):
        await client.movie_exists(tmdb_id=n)
    assert len(requests) == 1
    now[0] = 61
    await client.movie_exists(tmdb_id=1)
    assert len(requests) == 2
