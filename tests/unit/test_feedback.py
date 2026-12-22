"""Tests for the feedback form, against a fake GitHub."""
import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from PIL import Image

import discord_app.discord_bot as b
import discord_app.feedback as f
from discord_app.services.github import GitHubClient


def picture(kind="JPEG", size=(40, 20)):
    image, out = Image.new("RGB", size, "red"), io.BytesIO()
    exif = Image.Exif()
    exif[0x010E] = "SECRET PLACE"
    exif[0x0112] = 6  # a photo taken sideways
    image.save(out, kind, **({"exif": exif} if kind != "GIF" else {}))
    return out.getvalue()


def attachment(data, size=None):
    return SimpleNamespace(size=size or len(data), read=AsyncMock(return_value=data))


class FakeGitHub:
    def __init__(self):
        self.issues, self.files, self.branch, self.down, self.images_ok = [], {}, False, False, True

    def handle(self, request):
        if self.down:
            return httpx.Response(401)
        assert request.headers["Authorization"] == "Bearer secret"
        path = request.url.path.removeprefix("/repos/me/bot")
        body = json.loads(request.content) if request.content else {}
        if path == "/git/ref/heads/feedback-images":
            return httpx.Response(200 if self.branch else 404, json={})
        if path == "/git/refs":
            self.branch = True
        elif path == "/git/commits":
            assert body["parents"] == []  # no shared history with the code
        elif path.startswith("/contents/"):
            if not self.images_ok:
                return httpx.Response(403)
            assert self.branch and body["branch"] == "feedback-images"
            self.files[path.removeprefix("/contents/")] = base64.b64decode(body["content"])
        elif path == "/issues":
            self.issues.append(body)
            return httpx.Response(201, json={"number": 9, "html_url": "https://github.com/me/bot/issues/9"})
        return httpx.Response(201, json={"sha": "abc"})


@pytest.fixture
def server():
    return FakeGitHub()


@pytest.fixture
def sender(server):
    client = GitHubClient("secret", "me/bot")
    client._client = httpx.AsyncClient(
        base_url="https://api.github.com/repos/me/bot", headers=client._client.headers,
        transport=httpx.MockTransport(server.handle),
    )
    return f.FeedbackSender(client)


@pytest.fixture
def interaction():
    i = MagicMock()
    i.user.id = 5
    i.user.__str__ = lambda _: "some_person"
    i.response = AsyncMock()
    i.followup = AsyncMock()
    return i


async def submit(sender, interaction, text, *files):
    modal = f.FeedbackModal(sender)
    with patch.object(type(modal.message.component), "value", text), patch.object(
        type(modal.images.component), "values", list(files)
    ):
        await modal.on_submit(interaction)
    return interaction.followup.send.call_args


class TestImages:
    @pytest.mark.parametrize("kind,extension", [("JPEG", "jpg"), ("PNG", "png"), ("WEBP", "png"), ("GIF", "png")])
    def test_hidden_data_is_removed(self, kind, extension):
        source = picture(kind)
        data, result = f.clean_image(source)
        assert result == extension
        assert b"SECRET" not in data and not Image.open(io.BytesIO(data)).getexif()
        if kind != "GIF":
            assert b"SECRET" in source
            assert Image.open(io.BytesIO(data)).size == (20, 40)  # turned upright

    def test_large_images_are_scaled_down(self):
        data, _ = f.clean_image(picture(size=(4000, 1000)))
        assert max(Image.open(io.BytesIO(data)).size) == f.MAX_SIDE

    def test_other_files_are_refused(self):
        with pytest.raises(Exception):
            f.clean_image(b"<svg onload=alert(1)>")


class TestSending:
    async def test_text_only(self, server, sender, interaction):
        call = await submit(sender, interaction, "The search is slow\nReally slow")
        issue = server.issues[0]
        assert issue["title"] == "Feedback: The search is slow" and issue["labels"] == ["feedback"]
        assert "Really slow" in issue["body"] and not server.branch
        assert "issues/9" in call.args[0] and call.kwargs["ephemeral"]

    async def test_nothing_identifies_the_sender(self, server, sender, interaction):
        await submit(sender, interaction, "Hello", attachment(picture()))
        assert "some_person" not in json.dumps(server.issues) and "SECRET" not in str(server.files)

    async def test_images(self, server, sender, interaction):
        await submit(sender, interaction, "Look", attachment(picture()), attachment(picture("PNG")))
        assert len(server.files) == 2
        for name in server.files:
            assert f"(https://github.com/me/bot/blob/feedback-images/{name}?raw=true)" in server.issues[0]["body"]

    async def test_bad_images_do_not_stop_the_text(self, server, sender, interaction):
        call = await submit(
            sender, interaction, "Look", attachment(b"not an image"), attachment(picture(), size=99_000_000), attachment(picture())
        )
        assert len(server.files) == 1 and "2 image(s)" in server.issues[0]["body"] and "2 image(s)" in call.args[0]

    async def test_image_storage_refused(self, server, sender, interaction):
        server.images_ok = False
        await submit(sender, interaction, "Look", attachment(picture()))
        assert "1 image(s)" in server.issues[0]["body"]

    async def test_nobody_is_mentioned(self, server, sender, interaction):
        await submit(sender, interaction, "@octocat look\n@octocat")
        assert "@octocat" not in server.issues[0]["body"] + server.issues[0]["title"]

    async def test_failure_returns_the_text(self, server, sender, interaction):
        server.down = True
        call = await submit(sender, interaction, "My long story")
        assert "didn't accept" in call.args[0]
        assert call.kwargs["file"].fp.read() == b"My long story"

    async def test_blank_text(self, server, sender, interaction):
        await submit(sender, interaction, "  \n ")
        assert not server.issues
        interaction.response.send_message.assert_awaited_once()

    def test_long_title(self):
        assert len(f.issue_title("word " * 100)) <= 90


class TestCommand:
    async def run(self, sender, interaction):
        cog = b.ContentCommands(SimpleNamespace(feedback=sender))
        await cog.feedback.callback(cog, interaction)

    async def test_opens_the_form(self, sender, interaction):
        await self.run(sender, interaction)
        modal = interaction.response.send_modal.call_args.args[0]
        parts = modal.to_dict()["components"]
        assert "publicly" in parts[0]["content"]
        assert parts[2]["component"]["required"] is False and parts[2]["component"]["max_values"] == 5
        assert all(len(p["label"]) <= 45 for p in parts[1:])  # Discord's limit

    async def test_not_configured(self, interaction):
        await self.run(None, interaction)
        assert "not set up" in interaction.response.send_message.call_args.args[0]

    async def test_limit_per_person(self, sender, interaction):
        for _ in range(f.LIMIT):
            assert sender.allowed(5)
            await submit(sender, interaction, "Hi")
        await self.run(sender, interaction)
        interaction.response.send_modal.assert_not_called()
        assert sender.allowed(6)
        with patch.object(f.time, "monotonic", return_value=f.time.monotonic() + f.PERIOD + 1):
            assert sender.allowed(5)
