"""Tests for settings, logging, the webhook server and queue requests."""
import logging
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from discord_app import webhook
from discord_app.config import load_settings
from discord_app.logger import setup_logging
from discord_app.services.radarr import RadarrClient
from discord_app.services.sonarr import SonarrClient

ENV = {
    "DISCORD_TOKEN": "t",
    "DISCORD_CLIENT_ID": "1",
    "RADARR_URL": "http://radarr/",
    "RADARR_API_KEY": "rk",
    "SONARR_URL": "http://sonarr/",
    "SONARR_API_KEY": "sk",
}


@pytest.fixture
def env():
    with patch("dotenv.load_dotenv"), patch.dict("os.environ", ENV, clear=True) as environ:
        yield environ


class TestSettings:
    def test_loads_with_defaults(self, env):
        s = load_settings()
        assert s.radarr_url == "http://radarr"
        assert (s.radarr_root_folder_family, s.sonarr_root_folder_family) == ("/kidsmovies", "/kidstv")

    @pytest.mark.parametrize("name", [n for n in ENV if n != "SONARR_URL"])
    def test_names_missing_settings(self, env, name):
        del env[name]
        with pytest.raises(RuntimeError, match=name):
            load_settings()

    def test_sonarr_is_optional(self, env):
        del env["SONARR_URL"], env["SONARR_API_KEY"]
        assert load_settings().sonarr_url is None


def test_request_urls_are_not_logged():
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    try:
        setup_logging()
        assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)


class TestWebhook:
    @pytest.fixture
    def client(self, env):
        with patch.object(webhook, "VALID_API_KEYS", set()), TestClient(webhook.app) as client:
            yield client

    @pytest.mark.parametrize("connected,status", [(True, 200), (False, 503)])
    def test_health_reflects_discord(self, client, connected, status):
        with patch.object(webhook.app.state, "discord_connected", lambda: connected, create=True):
            r = client.get("/healthz")
        assert r.status_code == status
        assert r.json()["ok"] is connected

    @pytest.mark.parametrize("headers", [{}, {"X-Api-Key": "wrong"}])
    def test_rejects_bad_keys(self, client, headers):
        assert client.post("/", json={}, headers=headers).status_code == 401

    def test_rejects_bad_json(self, client):
        assert client.post("/", content="nope", headers={"X-Api-Key": "rk"}).status_code == 400

    @pytest.mark.parametrize(
        "key,payload,expected",
        [
            ("rk", {"eventType": "Grab", "movie": {"title": "Dune"}}, "Radarr: Dune - Grab"),
            ("sk", {"eventType": "Download", "series": {"title": "Bluey"}}, "Sonarr: Bluey - Download"),
        ],
    )
    def test_logs_events(self, client, caplog, key, payload, expected):
        with caplog.at_level(logging.INFO):
            r = client.post("/", json=payload, headers={"X-Api-Key": key})
        assert r.json() == {"received": True, "event": payload["eventType"]}
        assert expected in caplog.text


@pytest.mark.parametrize("cls", [RadarrClient, SonarrClient])
async def test_queue_is_not_limited_to_the_first_page(cls):
    def handler(request):
        size = int(request.url.params.get("pageSize", 10))
        return httpx.Response(200, json={"records": [{"id": n} for n in range(228)][:size]})

    client = cls("http://host", "key")
    await client.close()
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert len(await client.get_queue()) == 228
    await client.close()
