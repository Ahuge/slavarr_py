from discord_app.config import HTTP_TIMEOUT
import time
import xml.etree.ElementTree as ET
from typing import List, Optional
from urllib.parse import quote

import httpx

CACHE_SECONDS = 60


class PlexClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        movies_section_id: Optional[int] = None,
        shows_section_id: Optional[int] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.movies_section_id = movies_section_id
        self.shows_section_id = shows_section_id
        self._client = httpx.AsyncClient(timeout=HTTP_TIMEOUT)
        self._cache: dict[tuple, tuple[float, List[dict]]] = {}

    async def _get(self, path: str, **params) -> List[dict]:
        r = await self._client.get(
            f"{self.base_url}{path}",
            params={"X-Plex-Token": self.token, "includeGuids": "1", **params},
            headers={"Accept": "application/xml"},
        )
        r.raise_for_status()
        return self._parse_metadata_list(r.text)

    async def _library(self, section_id: int, item_type: str) -> List[dict]:
        """Everything in a library, cached briefly as one search checks many titles."""
        key = (section_id, item_type)
        cached = self._cache.get(key)
        if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
            return cached[1]
        items = await self._get(f"/library/sections/{section_id}/all", type=item_type)
        self._cache[key] = (time.monotonic(), items)
        return items

    async def search_movies(self, query: str) -> List[dict]:
        """The movie library if its section is known, otherwise a server-wide search."""
        if self.movies_section_id:
            return await self._library(self.movies_section_id, "1")
        return await self._get("/search", query=query)

    async def search_series(self, query: str, series_section_id: Optional[int] = None) -> List[dict]:
        section_id = series_section_id or self.shows_section_id
        if section_id:
            return await self._library(section_id, "2")
        return await self._get("/search", query=query)

    @staticmethod
    def _parse_metadata_list(xml_text: str) -> List[dict]:
        """Plex describes movies as <Video> and shows as <Directory>."""
        return [
            {
                "title": item.get("title"),
                "year": int(item.get("year")) if item.get("year") else None,
                "ratingKey": item.get("ratingKey"),
                "guids": [g.get("id") for g in item.findall("Guid") if g.get("id")],
            }
            for item in ET.fromstring(xml_text)
            if item.tag in ("Video", "Directory") and item.get("type") in ("movie", "show")
        ]

    @staticmethod
    def _match(items: List[dict], ids: set[str], title: Optional[str], year: Optional[int]) -> Optional[dict]:
        for item in items:
            if ids & {g.lower() for g in item["guids"]}:
                return item
            same_title = title and item["title"] and item["title"].lower() == title.lower()
            if same_title and year and item["year"] == year:
                return item
        return None

    async def movie_exists(self, **query) -> bool:
        return await self.find_movie(**query) is not None

    async def find_movie(
        self,
        *,
        tmdb_id: Optional[int] = None,
        imdb_id: Optional[str] = None,
        title: Optional[str] = None,
        year: Optional[int] = None,
    ) -> Optional[dict]:
        ids = {f"tmdb://{tmdb_id}"} if tmdb_id else set()
        if imdb_id:
            ids.add(f"imdb://{imdb_id}".lower())
        query = title or str(tmdb_id or imdb_id or "")
        return self._match(await self.search_movies(query), ids, title, year) if query else None

    async def series_exists(self, **query) -> bool:
        return await self.find_series(**query) is not None

    async def find_series(
        self,
        *,
        tvdb_id: Optional[int] = None,
        tmdb_id: Optional[int] = None,
        title: Optional[str] = None,
        year: Optional[int] = None,
        series_section_id: Optional[int] = None,
    ) -> Optional[dict]:
        ids = {f"tmdb://{tmdb_id}"} if tmdb_id else set()
        if tvdb_id:
            ids.add(f"tvdb://{tvdb_id}")
        query = title or str(tmdb_id or tvdb_id or "")
        return self._match(await self.search_series(query, series_section_id), ids, title, year) if query else None

    # --- Optimize

    async def _json(self, path: str, method: str = "GET", **params) -> dict:
        r = await self._client.request(
            method, f"{self.base_url}{path}", params={"X-Plex-Token": self.token, **params},
            headers={"Accept": "application/json"},
        )
        r.raise_for_status()
        return r.json().get("MediaContainer") or {} if r.content else {}

    async def get_video(self, rating_key: str) -> tuple[dict, str]:
        """A movie or episode with its files, and the id of its library."""
        data = await self._json(f"/library/metadata/{rating_key}")
        return data["Metadata"][0], data["librarySectionUUID"]

    async def find_episode(self, show_key: str, season: int, episode: int) -> Optional[dict]:
        data = await self._json(f"/library/metadata/{show_key}/allLeaves")
        return next(
            (e for e in data.get("Metadata") or [] if (e.get("parentIndex"), e.get("index")) == (season, episode)), None
        )

    async def _optimize_list(self) -> str:
        return (await self._json("/playlists", type=42))["Metadata"][0]["key"]

    async def optimize_jobs(self) -> List[dict]:
        """Every optimize job Plex knows of, including finished ones."""
        return (await self._json(await self._optimize_list())).get("Item") or []

    async def makes_x265_copies(self) -> bool:
        settings = (await self._json("/:/prefs")).get("Setting") or []
        return any(s.get("id") == "TranscoderHEVCOptimize" and s.get("value") for s in settings)

    async def start_optimize(self, rating_key: str, library_id: str, title: str, target, device: str):
        key = quote(f"/library/metadata/{rating_key}", safe="")
        await self._json(await self._optimize_list(), "PUT", **{
            "Item[type]": 42,
            "Item[title]": title,
            "Item[target]": target.plex_name,
            "Item[targetTagID]": "",  # not one of Plex's own presets
            "Item[Device][profile]": device,
            "Item[MediaSettings][videoQuality]": target.quality,
            "Item[MediaSettings][videoResolution]": target.frame,
            "Item[MediaSettings][maxVideoBitrate]": target.kbps,
            "Item[locationID]": -1,  # next to the original
            "Item[Location][uri]": f"library://{library_id}/item/{key}",
            "Item[Policy][scope]": "all",
            "Item[Policy][value]": "",
            "Item[Policy][unwatched]": 0,
        })

    async def close(self):
        await self._client.aclose()
