"""Entry point for the Veronica Discord bot."""

from __future__ import annotations

import logging
import time
from collections import deque

import discord
from discord import app_commands

from ai import AIClient
from config import BotConfig, apply_admin_overrides, load_config
from dashboard import DashboardServer
from db import BotDatabase
from moderation import ModerationCog
from permissions import is_allowed_guild, is_trusted_admin
from social import SocialHandler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("veronica.bot")


class MemoryLogHandler(logging.Handler):
    """Stores recent sanitized `veronica.*` log lines in memory for dashboard troubleshooting."""

    def __init__(self, maxlen: int = 150) -> None:
        super().__init__()
        self.lines: deque[str] = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
        except Exception:
            pass


_memory_log_handler = MemoryLogHandler()
_memory_log_handler.setFormatter(
    logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
)
logging.getLogger("veronica").addHandler(_memory_log_handler)


def create_intents() -> discord.Intents:
    """Create required Discord intents (Server Members + Message Content must be enabled in Portal)."""
    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True
    return intents


class VeronicaBot(discord.Client):
    """Main Discord client coordinating moderation, Veronica AI chat, and social links."""

    def __init__(self, config: BotConfig) -> None:
        super().__init__(intents=create_intents())
        self.config = config
        self.env_allowed_guild_ids = config.allowed_guild_ids
        self.started_at = time.monotonic()
        self.log_buffer = _memory_log_handler.lines
        self.db = BotDatabase(config.db_path)
        self.env_admin_defaults: dict[str, object] = {
            "max_upload_mb": config.max_upload_mb,
            "ig_cooldown_seconds": config.ig_cooldown_seconds,
            "ai_user_cooldown_seconds": config.ai_user_cooldown_seconds,
            "ig_use_embed_fixer": config.ig_use_embed_fixer,
            "ig_embed_fixer_domain": config.ig_embed_fixer_domain,
            "groq_api_key": config.groq_api_key,
            "gemini_api_key": config.gemini_api_key,
            "groq_model": config.groq_model,
            "gemini_model": config.gemini_model,
        }
        override_guilds = self.db.get_allowed_guilds_override_sync()
        if override_guilds is not None:
            object.__setattr__(self.config, "allowed_guild_ids", override_guilds)
        apply_admin_overrides(self.config, self.db.get_admin_overrides_sync())
        self.ai_client = AIClient(config, db=self.db)
        self.social_handler = SocialHandler(config)
        self.tree = app_commands.CommandTree(self)
        self.moderation = ModerationCog(self, config, self.db)
        self.dashboard = DashboardServer(self, config, self.db, self.moderation)

    async def setup_hook(self) -> None:
        self.moderation.register(self.tree)
        self.tree.on_error = self.on_app_command_error
        if self.config.dashboard_enabled:
            await self.dashboard.start()
        await self.tree.sync()

    async def close(self) -> None:
        await self.dashboard.stop()
        await self.ai_client.close()
        self.db.close()
        await super().close()

    async def on_ready(self) -> None:
        try:
            logger.info("Logged in as %s (id: %s)", self.user, self.user.id if self.user else "?")
            logger.info("Allowed guild IDs: %s", sorted(self.config.allowed_guild_ids))
            if not self.config.allowed_guild_ids:
                logger.warning("ALLOWED_GUILD_IDS is empty; bot will ignore all servers.")
            for guild in list(self.guilds):
                if is_allowed_guild(guild.id, self.config.allowed_guild_ids):
                    logger.info("Active in allowed guild: %s (%s)", guild.name, guild.id)
                else:
                    if self.config.auto_leave_unallowed_guilds:
                        logger.info("Leaving unallowed guild %s (%s)", guild.name, guild.id)
                        try:
                            await guild.leave()
                        except discord.HTTPException as exc:
                            logger.warning("Could not leave guild %s: %s", guild.id, exc)
                    else:
                        logger.warning(
                            "Connected to unallowed guild %s (%s); ignoring all events there.",
                            guild.name,
                            guild.id,
                        )
        except Exception:
            logger.exception("Unhandled error in on_ready")

    async def on_guild_join(self, guild: discord.Guild) -> None:
        try:
            if is_allowed_guild(guild.id, self.config.allowed_guild_ids):
                logger.info("Joined allowed guild %s (%s).", guild.name, guild.id)
                return
            if self.config.auto_leave_unallowed_guilds:
                logger.info("Joined unallowed guild %s (%s); leaving.", guild.name, guild.id)
                try:
                    await guild.leave()
                except discord.HTTPException as exc:
                    logger.warning("Failed to leave unallowed guild %s: %s", guild.id, exc)
            else:
                logger.warning("Joined unallowed guild %s (%s); ignoring.", guild.name, guild.id)
        except Exception:
            logger.exception("Unhandled error in on_guild_join")

    async def on_member_join(self, member: discord.Member) -> None:
        try:
            await self.moderation.handle_member_join(member)
        except Exception:
            logger.exception("Unhandled error in on_member_join")

    async def on_member_remove(self, member: discord.Member) -> None:
        try:
            await self.moderation.handle_member_remove(member)
        except Exception:
            logger.exception("Unhandled error in on_member_remove")

    async def on_member_ban(self, guild: discord.Guild, user: discord.User) -> None:
        try:
            await self.moderation.handle_member_ban(guild, user)
        except Exception:
            logger.exception("Unhandled error in on_member_ban")

    async def on_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        try:
            await self.moderation.handle_member_unban(guild, user)
        except Exception:
            logger.exception("Unhandled error in on_member_unban")

    async def on_message_delete(self, message: discord.Message) -> None:
        try:
            await self.moderation.handle_message_delete(message)
        except Exception:
            logger.exception("Unhandled error in on_message_delete")

    async def on_bulk_message_delete(self, messages: list[discord.Message]) -> None:
        try:
            await self.moderation.handle_bulk_message_delete(messages)
        except Exception:
            logger.exception("Unhandled error in on_bulk_message_delete")

    async def on_message_edit(
        self, before: discord.Message, after: discord.Message
    ) -> None:
        try:
            await self.moderation.handle_message_edit(before, after)
        except Exception:
            logger.exception("Unhandled error in on_message_edit")

    async def on_message(self, message: discord.Message) -> None:
        try:
            if message.author.bot or self.user is None:
                return

            if message.guild is None:
                if not is_trusted_admin(message.author.id, self.config.admin_user_ids):
                    return  # Silent ignore for non-admin DMs
                await self.ai_client.handle_message(message, self.user)
                return

            if not is_allowed_guild(message.guild.id, self.config.allowed_guild_ids):
                return

            await self.social_handler.handle_message(message)
            await self.ai_client.handle_message(message, self.user)
        except Exception:
            logger.exception("Unhandled error in on_message")

    async def on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        try:
            if isinstance(
                error, (app_commands.MissingPermissions, app_commands.BotMissingPermissions)
            ):
                msg = f"Missing permission: {', '.join(error.missing_permissions)}"
            elif isinstance(error, app_commands.CheckFailure):
                msg = "You are not configured as an administrator for this bot."
            else:
                msg = "Something went wrong running that command."
                logger.exception("Slash command error: %s", type(error).__name__, exc_info=error)

            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                try:
                    await interaction.response.send_message(msg, ephemeral=True)
                except discord.NotFound:
                    logger.warning("Interaction expired before error message could be sent.")
        except Exception:
            logger.exception("Unhandled error inside on_app_command_error")


def main() -> None:
    """Load configuration and start the Discord bot."""
    config = load_config(require_token=True)
    bot = VeronicaBot(config)
    bot.run(config.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
