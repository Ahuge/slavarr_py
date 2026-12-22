"""Tests for /help, the welcome and release messages."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import discord_app.about as a
import discord_app.discord_bot as b


def refused():
    return discord.Forbidden(MagicMock(status=403, reason="no"), "no")


@pytest.fixture
def bot(sample_settings):
    bot = b.SlavarrBot(sample_settings.model_copy(update={"updates_channel_id": 77}))
    bot.channel = SimpleNamespace(send=AsyncMock())
    bot.get_channel = lambda i: bot.channel if i == 77 else None
    return bot


@pytest.fixture
def member():
    m = MagicMock(bot=False, mention="<@5>")
    m.guild.name = "Server"
    m.send = AsyncMock()
    m.guild.system_channel.send = AsyncMock()
    return m


def text(embed):
    return " ".join([embed.title, embed.description, *(f.value for f in embed.fields)])


class TestHelp:
    def test_lists_exactly_the_real_commands(self, bot):
        listed = [name for _, commands in a.HELP for name, _ in commands]
        assert sorted(listed) == sorted(c.name for c in b.ContentCommands(bot).get_app_commands())

    async def test_command(self, bot):
        i = MagicMock()
        i.response.send_message = AsyncMock()
        await b.ContentCommands.help.callback(b.ContentCommands(bot), i)
        kwargs = i.response.send_message.call_args.kwargs
        assert kwargs["ephemeral"] and "/movie_add" in text(kwargs["embed"])

    def test_fits_discord_limits(self):
        assert all(len(f.value) <= 1024 for f in a.help_embed().fields)
        for release_id, title, body in a.RELEASES:
            assert release_id and len(title) <= 256 and len(body) <= 4096
        assert len({r[0] for r in a.RELEASES}) == len(a.RELEASES)


class TestWelcome:
    def test_bot_is_told_about_new_members(self, bot):
        assert bot.intents.members

    async def test_private_message(self, bot, member):
        await bot.on_member_join(member)
        assert "Welcome to Server" in text(member.send.call_args.kwargs["embed"])
        member.guild.system_channel.send.assert_not_called()

    async def test_falls_back_to_the_server(self, bot, member):
        member.send.side_effect = refused()
        await bot.on_member_join(member)
        assert "<@5>" in member.guild.system_channel.send.call_args.args[0]

    async def test_no_way_to_reach_them(self, bot, member):
        member.send.side_effect = member.guild.system_channel.send.side_effect = refused()
        await bot.on_member_join(member)
        member.guild.system_channel = None
        await bot.on_member_join(member)

    async def test_bots_are_ignored(self, bot, member):
        member.bot = True
        await bot.on_member_join(member)
        member.send.assert_not_called()


class TestReleaseMessage:
    async def test_posted_once(self, bot):
        await bot.on_ready()
        await bot.on_ready()
        bot.channel.send.assert_awaited_once()
        call = bot.channel.send.call_args
        assert "/movie_versions" in text(call.kwargs["embed"])
        assert call.args[0] == "@everyone" and call.kwargs["allowed_mentions"].everyone

    async def test_next_release_is_posted(self, bot):
        await bot.on_ready()
        with patch.object(a, "RELEASES", [("next", "New", "More")] + a.RELEASES):
            await bot.on_ready()
        assert bot.channel.send.await_count == 2

    async def test_failure_is_tried_again(self, bot):
        bot.channel.send.side_effect = refused()
        await bot.on_ready()
        assert bot.discord_connected
        bot.channel.send.side_effect = None
        await bot.on_ready()
        assert bot.channel.send.await_count == 2

    async def test_off_without_a_channel(self, bot):
        bot.settings.updates_channel_id = None
        await bot.on_ready()
        bot.channel.send.assert_not_called()
