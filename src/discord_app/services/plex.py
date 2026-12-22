import time
import xml.etree.ElementTree as ET
from typing import List, Optional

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
        self._client = httpx.AsyncClient(timeout=30.0)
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
    def _matches(items: List[dict], ids: set[str], title: Optional[str], year: Optional[int]) -> bool:
        for item in items:
            if ids & {g.lower() for g in item["guids"]}:
                return True
            same_title = title and item["title"] and item["title"].lower() == title.lower()
            if same_title and year and item["year"] == year:
                return True
        return False

    async def movie_exists(
        self,
        *,
        tmdb_id: Optional[int] = None,
        imdb_id: Optional[str] = None,
        title: Optional[str] = None,
        year: Optional[int] = None,
    ) -> bool:
        ids = {f"tmdb://{tmdb_id}"} if tmdb_id else set()
        if imdb_id:
            ids.add(f"imdb://{imdb_id}".lower())
        query = title or str(tmdb_id or imdb_id or "")
        return bool(query) and self._matches(await self.search_movies(query), ids, title, year)

    async def series_exists(
        self,
        *,
        tvdb_id: Optional[int] = None,
        tmdb_id: Optional[int] = None,
        title: Optional[str] = None,
        year: Optional[int] = None,
        series_section_id: Optional[int] = None,
    ) -> bool:
        ids = {f"tmdb://{tmdb_id}"} if tmdb_id else set()
        if tvdb_id:
            ids.add(f"tvdb://{tvdb_id}")
        query = title or str(tmdb_id or tvdb_id or "")
        return bool(query) and self._matches(await self.search_series(query, series_section_id), ids, title, year)

    async def close(self):
        await self._client.aclose()
