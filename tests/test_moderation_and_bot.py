"""Integration-style unit tests for moderation command registration and DM/guild guards."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from config import load_config

HAS_DISCORD = importlib.util.find_spec("discord") is not None


@unittest.skipUnless(HAS_DISCORD, "discord.py is not installed in this environment")
class ModerationAndBotTests(unittest.IsolatedAsyncioTestCase):
    def _make_config(self, db_path: str):
        return load_config(
            env={
                "DISCORD_TOKEN": "dummy",
                "ADMIN_USER_IDS": "1,2,3",
                "ALLOWED_GUILD_IDS": "10,20",
                "DB_PATH": db_path,
            },
            require_token=True,
            load_dotenv_file=False,
        )

    async def test_command_registration_and_dm_non_admin_refusal(self) -> None:
        from bot import VeronicaBot
        from moderation import DM_REFUSAL_MESSAGE

        with tempfile.TemporaryDirectory() as tmp:
            bot = VeronicaBot(self._make_config(str(Path(tmp) / "test.db")))
            try:
                bot.moderation.register(bot.tree)
                command_names = {cmd.name for cmd in bot.tree.get_commands()}
                expected = {
                    "kick",
                    "ban",
                    "unban",
                    "timeout",
                    "warn",
                    "warnings",
                    "clearwarnings",
                    "clear",
                    "slowmode",
                    "lock",
                    "unlock",
                    "addrole",
                    "removerole",
                    "dm",
                    "setlog",
                    "setmodlog",
                    "logsettings",
                    "serverinfo",
                    "help",
                }
                self.assertEqual(command_names, expected)

                # Non-admin using /help in DM is refused ephemerally with "not available".
                non_admin_interaction = SimpleNamespace(
                    guild=None,
                    user=SimpleNamespace(id=999),
                    response=SimpleNamespace(send_message=AsyncMock()),
                )
                help_cmd = bot.tree.get_command("help")
                self.assertIsNotNone(help_cmd)
                await help_cmd.callback(non_admin_interaction)
                non_admin_interaction.response.send_message.assert_awaited_once_with(
                    DM_REFUSAL_MESSAGE, ephemeral=True
                )

                # Non-admin using /ban in DM is also refused ephemerally with "not available".
                ban_interaction = SimpleNamespace(
                    guild=None,
                    user=SimpleNamespace(id=999),
                    response=SimpleNamespace(
                        is_done=lambda: False,
                        send_message=AsyncMock(),
                        defer=AsyncMock(),
                    ),
                    followup=SimpleNamespace(send=AsyncMock()),
                )
                ban_cmd = bot.tree.get_command("ban")
                await ban_cmd.callback(ban_interaction, member="123")
                ban_interaction.response.send_message.assert_awaited_once_with(
                    content=DM_REFUSAL_MESSAGE, ephemeral=True
                )
            finally:
                await bot.close()

    async def test_ban_command_defers_before_network_calls(self) -> None:
        from bot import VeronicaBot

        with tempfile.TemporaryDirectory() as tmp:
            bot = VeronicaBot(self._make_config(str(Path(tmp) / "test.db")))
            try:
                bot.moderation.register(bot.tree)
                call_order: list[str] = []

                async def fake_defer(*, ephemeral: bool = False):
                    call_order.append("defer")
                    ban_interaction.response.is_done = lambda: True

                async def fake_ban(**_kwargs):
                    call_order.append("ban")

                target = SimpleNamespace(
                    id=55,
                    mention="<@55>",
                    top_role=1,
                    send=AsyncMock(side_effect=lambda *_a, **_kw: call_order.append("dm")),
                    ban=AsyncMock(side_effect=fake_ban),
                    __str__=lambda self: "TargetUser",
                )
                guild = SimpleNamespace(
                    id=10,
                    name="Private",
                    owner_id=999,
                    me=SimpleNamespace(
                        id=888,
                        top_role=10,
                        guild_permissions=SimpleNamespace(ban_members=True),
                    ),
                    get_member=lambda uid: target if uid == 55 else None,
                    get_channel_or_thread=lambda _cid: None,
                    fetch_channel=AsyncMock(return_value=None),
                    system_channel=None,
                )
                bot._connection._guilds = {10: guild}

                ban_interaction = SimpleNamespace(
                    guild=guild,
                    user=SimpleNamespace(id=1, __str__=lambda self: "Admin"),
                    response=SimpleNamespace(
                        is_done=lambda: False,
                        send_message=AsyncMock(),
                        defer=AsyncMock(side_effect=fake_defer),
                    ),
                    followup=SimpleNamespace(
                        send=AsyncMock(side_effect=lambda *_a, **_kw: call_order.append("followup"))
                    ),
                )
                ban_cmd = bot.tree.get_command("ban")
                await ban_cmd.callback(ban_interaction, member="55", reason="test")
                self.assertEqual(call_order, ["defer", "dm", "ban", "followup"])
            finally:
                await bot.close()

    async def test_non_admin_dm_message_is_silently_ignored(self) -> None:
        from bot import VeronicaBot

        with tempfile.TemporaryDirectory() as tmp:
            bot = VeronicaBot(self._make_config(str(Path(tmp) / "test.db")))
            try:
                bot._connection.user = SimpleNamespace(id=888)
                bot.ai_client.handle_message = AsyncMock()
                bot.social_handler.handle_message = AsyncMock()

                dm_msg = SimpleNamespace(
                    author=SimpleNamespace(id=999, bot=False),
                    guild=None,
                    content="hello?",
                    channel=SimpleNamespace(send=AsyncMock()),
                )
                await bot.on_message(dm_msg)
                bot.ai_client.handle_message.assert_not_awaited()
                bot.social_handler.handle_message.assert_not_awaited()
                dm_msg.channel.send.assert_not_awaited()

                # Unallowed guild message is ignored silently.
                unallowed_msg = SimpleNamespace(
                    author=SimpleNamespace(id=1, bot=False),
                    guild=SimpleNamespace(id=99999),
                    content="https://instagram.com/reel/abc/",
                    channel=SimpleNamespace(send=AsyncMock()),
                )
                await bot.on_message(unallowed_msg)
                bot.ai_client.handle_message.assert_not_awaited()
                bot.social_handler.handle_message.assert_not_awaited()
            finally:
                await bot.close()

    async def test_auto_leave_unallowed_guild(self) -> None:
        from bot import VeronicaBot

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                env={
                    "DISCORD_TOKEN": "dummy",
                    "ADMIN_USER_IDS": "1",
                    "ALLOWED_GUILD_IDS": "10",
                    "AUTO_LEAVE_UNALLOWED_GUILDS": "true",
                    "DB_PATH": str(Path(tmp) / "test.db"),
                },
                require_token=True,
                load_dotenv_file=False,
            )
            bot = VeronicaBot(cfg)
            try:
                allowed_guild = SimpleNamespace(id=10, name="Allowed", leave=AsyncMock())
                unallowed_guild = SimpleNamespace(id=99, name="Foreign", leave=AsyncMock())
                await bot.on_guild_join(allowed_guild)
                await bot.on_guild_join(unallowed_guild)
                allowed_guild.leave.assert_not_awaited()
                unallowed_guild.leave.assert_awaited_once()
            finally:
                await bot.close()

    async def test_setup_hook_and_server_autocomplete(self) -> None:
        from bot import VeronicaBot

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                env={
                    "DISCORD_TOKEN": "dummy",
                    "ADMIN_USER_IDS": "1,2,3",
                    "ALLOWED_GUILD_IDS": "10,20",
                    "DASHBOARD_ENABLED": "false",
                    "DB_PATH": str(Path(tmp) / "test.db"),
                },
                require_token=True,
                load_dotenv_file=False,
            )
            bot = VeronicaBot(cfg)
            try:
                bot.tree.sync = AsyncMock()
                await bot.setup_hook()
                bot.tree.sync.assert_awaited_once()

                bot._connection._guilds = {
                    10: SimpleNamespace(id=10, name="Private One"),
                    99: SimpleNamespace(id=99, name="Foreign"),
                }
                admin_interaction = SimpleNamespace(user=SimpleNamespace(id=1))
                non_admin_interaction = SimpleNamespace(user=SimpleNamespace(id=999))

                admin_choices = await bot.moderation._ac_server(admin_interaction, "")
                self.assertEqual([c.value for c in admin_choices], ["10"])
                self.assertEqual(
                    await bot.moderation._ac_server(non_admin_interaction, ""), []
                )
            finally:
                await bot.close()

    async def test_custom_embed_template_rendering_and_safe_placeholders(self) -> None:
        from db import EmbedTemplate
        from moderation import build_embed_from_template

        tpl = EmbedTemplate(
            template_key="welcome",
            color_hex="#FF3366",
            author_template="Joined • {user}",
            title_template="Welcome {mention}!",
            description_template="Enjoy {server} {unknown_placeholder}",
            footer_template="Member #{member_count}",
            show_author_avatar=True,
            show_thumbnail=True,
            show_timestamp=False,
            inline_fields=False,
        )
        embed = build_embed_from_template(
            tpl,
            {"user": "alice", "mention": "@alice", "server": "Friends", "member_count": "12"},
            fields=[("Target", "@alice", True)],
        )
        self.assertEqual(embed.color.value, 0xFF3366)
        self.assertEqual(embed.title, "Welcome @alice!")
        self.assertEqual(embed.description, "Enjoy Friends {unknown_placeholder}")
        self.assertEqual(embed.footer.text, "Member #12")
        self.assertFalse(embed.fields[0].inline)

        # Format-spec / attribute-access strings must NOT be evaluated (prevents memory exhaustion)
        from moderation import format_template_text

        safe_out = format_template_text(
            "Hi {mention:<999999999} {user.__class__} {mention}",
            {"user": "alice", "mention": "@alice"},
            limit=200,
        )
        self.assertEqual(safe_out, "Hi {mention:<999999999} {user.__class__} @alice")

    async def test_deleted_message_includes_media_and_edited_excludes_media(self) -> None:
        import discord
        from bot import VeronicaBot

        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                env={
                    "DISCORD_TOKEN": "dummy",
                    "ADMIN_USER_IDS": "1",
                    "ALLOWED_GUILD_IDS": "10",
                    "WELCOME_CHANNEL_IDS": "10:101",
                    "DELETE_LOG_CHANNEL_IDS": "10:103",
                    "EDIT_LOG_CHANNEL_IDS": "10:104",
                    "DB_PATH": str(Path(tmp) / "test.db"),
                },
                require_token=True,
                load_dotenv_file=False,
            )
            bot = VeronicaBot(cfg)
            try:
                welcome_ch = SimpleNamespace(id=101, send=AsyncMock())
                delete_ch = SimpleNamespace(id=103, send=AsyncMock())
                edit_ch = SimpleNamespace(id=104, send=AsyncMock())
                channels = {101: welcome_ch, 103: delete_ch, 104: edit_ch}

                class FakeGuild:
                    id = 10
                    name = "Private"
                    system_channel = None

                    def get_channel_or_thread(self, cid: int):
                        return channels.get(cid)

                guild = FakeGuild()
                # Make TextChannel isinstance check pass by monkeypatching _find_guild_channel
                async def fake_find(g, cid):
                    return channels.get(cid) if g.id == 10 else None

                bot.moderation._find_guild_channel = fake_find

                # Deleted message with image/video attachment -> files included
                fake_att = SimpleNamespace(
                    filename="clip.mp4",
                    content_type="video/mp4",
                    size=12,
                    read=AsyncMock(return_value=b"video-bytes!"),
                )
                deleted_msg = SimpleNamespace(
                    id=5001,
                    guild=guild,
                    channel=SimpleNamespace(id=200),
                    author=SimpleNamespace(id=55, bot=False, mention="<@55>"),
                    content="watch this",
                    attachments=[fake_att],
                )
                await bot.moderation.handle_message_delete(deleted_msg)
                delete_ch.send.assert_awaited_once()
                del_kwargs = delete_ch.send.call_args.kwargs
                self.assertEqual(len(del_kwargs["files"]), 1)
                self.assertIsInstance(del_kwargs["files"][0], discord.File)
                self.assertEqual(del_kwargs["files"][0].filename, "clip.mp4")

                # Edited message with unchanged content (e.g. embed unfurl) -> ignored
                same_msg = SimpleNamespace(
                    guild=guild,
                    channel=SimpleNamespace(id=200),
                    author=SimpleNamespace(id=55, bot=False, mention="<@55>"),
                    content="https://example.com",
                    jump_url="https://discord.com/channels/10/200/5002",
                )
                await bot.moderation.handle_message_edit(same_msg, same_msg)
                edit_ch.send.assert_not_awaited()

                # Edited message with changed text -> logged WITHOUT files
                before_msg = SimpleNamespace(
                    guild=guild,
                    channel=SimpleNamespace(id=200),
                    author=SimpleNamespace(id=55, bot=False, mention="<@55>"),
                    content="old text",
                    attachments=[fake_att],
                )
                after_msg = SimpleNamespace(
                    id=5003,
                    guild=guild,
                    channel=SimpleNamespace(id=200),
                    author=SimpleNamespace(id=55, bot=False, mention="<@55>"),
                    content="new text",
                    attachments=[fake_att],
                    jump_url="https://discord.com/channels/10/200/5003",
                )
                await bot.moderation.handle_message_edit(before_msg, after_msg)
                edit_ch.send.assert_awaited_once()
                edit_kwargs = edit_ch.send.call_args.kwargs
                self.assertNotIn("files", edit_kwargs)
            finally:
                await bot.close()


if __name__ == "__main__":
    unittest.main()
