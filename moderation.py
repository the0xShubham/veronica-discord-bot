"""Slash-command moderation, role management, warnings, and mod-log recording."""

from __future__ import annotations

import io
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands

from config import BotConfig
from db import EMBED_TEMPLATE_KEYS, LOG_TYPES, BotDatabase, EmbedTemplate
from permissions import (
    can_act_on,
    can_manage_role,
    is_allowed_guild,
    is_trusted_admin,
    resolve_guild_from_list,
)

logger = logging.getLogger("veronica.moderation")

DM_REFUSAL_MESSAGE = "This command is not available."
ADMIN_REQUIRED_MESSAGE = "You are not configured as an administrator for this bot."

EMBED_COLORS = {
    "plum": 0x8B5CF6,
    "crimson": 0xE11D48,
    "amber": 0xF59E0B,
    "emerald": 0x10B981,
    "indigo": 0x6366F1,
    "slate": 0x64748B,
}


def _avatar_url(entity: object) -> str | None:
    avatar = getattr(entity, "display_avatar", None) or getattr(entity, "icon", None)
    return getattr(avatar, "url", None) if avatar is not None else None


def _color_for_action(action: str) -> int:
    lower = action.lower()
    if any(k in lower for k in ("ban", "kick", "delete")):
        if "unban" in lower:
            return EMBED_COLORS["emerald"]
        return EMBED_COLORS["crimson"]
    if any(k in lower for k in ("warn", "timeout", "lock", "slowmode")):
        if "unlock" in lower:
            return EMBED_COLORS["emerald"]
        return EMBED_COLORS["amber"]
    if any(k in lower for k in ("unban", "unlock", "clear warn")):
        return EMBED_COLORS["emerald"]
    if "edit" in lower:
        return EMBED_COLORS["indigo"]
    if "left" in lower:
        return EMBED_COLORS["slate"]
    return EMBED_COLORS["plum"]


DEFAULT_EMBED_TEMPLATES: dict[str, EmbedTemplate] = {
    "welcome": EmbedTemplate(
        template_key="welcome",
        color_hex="#8B5CF6",
        author_template="",
        title_template="Welcome to {server}!",
        description_template="Hey {mention}, glad you made it — settle in and say hi.",
        footer_template="Member #{member_count}",
        show_author_avatar=False,
        show_thumbnail=True,
        show_timestamp=True,
        inline_fields=True,
    ),
    "leave": EmbedTemplate(
        template_key="leave",
        color_hex="#64748B",
        author_template="Member Left • {user}",
        title_template="",
        description_template="**{mention}** left the server.",
        footer_template="User ID: {user_id}",
        show_author_avatar=True,
        show_thumbnail=False,
        show_timestamp=True,
        inline_fields=True,
    ),
    "kick": EmbedTemplate(
        template_key="kick",
        color_hex="#E11D48",
        author_template="Member Kicked • {moderator}",
        title_template="",
        description_template="**{mention}** was kicked from the server.",
        footer_template="User ID: {user_id} • Mod ID: {mod_id}",
        show_author_avatar=True,
        show_thumbnail=True,
        show_timestamp=True,
        inline_fields=True,
    ),
    "admin": EmbedTemplate(
        template_key="admin",
        color_hex="#8B5CF6",
        author_template="{action} • {moderator}",
        title_template="",
        description_template="",
        footer_template="Mod ID: {mod_id}",
        show_author_avatar=True,
        show_thumbnail=False,
        show_timestamp=True,
        inline_fields=True,
    ),
    "deleted": EmbedTemplate(
        template_key="deleted",
        color_hex="#E11D48",
        author_template="Message Deleted • {user}",
        title_template="",
        description_template="{content}",
        footer_template="User ID: {user_id} • Msg ID: {msg_id}",
        show_author_avatar=True,
        show_thumbnail=False,
        show_timestamp=True,
        inline_fields=True,
    ),
    "edited": EmbedTemplate(
        template_key="edited",
        color_hex="#6366F1",
        author_template="Message Edited • {user}",
        title_template="",
        description_template="",
        footer_template="User ID: {user_id} • Msg ID: {msg_id}",
        show_author_avatar=True,
        show_thumbnail=False,
        show_timestamp=True,
        inline_fields=True,
    ),
    "serverinfo": EmbedTemplate(
        template_key="serverinfo",
        color_hex="#8B5CF6",
        author_template="",
        title_template="{server}",
        description_template="",
        footer_template="Server ID: {server_id}",
        show_author_avatar=False,
        show_thumbnail=True,
        show_timestamp=True,
        inline_fields=True,
    ),
}


def parse_hex_color(raw: str, fallback: int = EMBED_COLORS["plum"]) -> int:
    cleaned = raw.strip().lstrip("#")
    if re.fullmatch(r"[0-9a-fA-F]{6}", cleaned):
        return int(cleaned, 16)
    return fallback


def format_template_text(template_str: str, context: dict[str, object], limit: int) -> str:
    if not template_str.strip():
        return ""
    rendered = template_str
    for key, val in context.items():
        rendered = rendered.replace("{" + str(key) + "}", str(val))
    return rendered.strip()[:limit]


def build_embed_from_template(
    tpl: EmbedTemplate,
    context: dict[str, object],
    *,
    color_override: int | None = None,
    author_icon_url: str | None = None,
    thumbnail_url: str | None = None,
    fields: list[tuple[str, str, bool]] | None = None,
) -> discord.Embed:
    """Build a `discord.Embed` from an `EmbedTemplate` and safe placeholder context."""
    color = (
        color_override
        if color_override is not None
        else parse_hex_color(tpl.color_hex)
    )
    title = format_template_text(tpl.title_template, context, 256)
    description = format_template_text(tpl.description_template, context, 4000)
    embed = discord.Embed(
        title=title or None,
        description=description or None,
        color=color,
        timestamp=discord.utils.utcnow() if tpl.show_timestamp else None,
    )
    author_name = format_template_text(tpl.author_template, context, 256)
    if author_name:
        embed.set_author(
            name=author_name,
            icon_url=author_icon_url if tpl.show_author_avatar else None,
        )
    if tpl.show_thumbnail and thumbnail_url:
        embed.set_thumbnail(url=thumbnail_url)
    for fname, fval, force_inline in fields or []:
        use_inline = force_inline and tpl.inline_fields
        embed.add_field(name=fname[:256], value=(fval or "—")[:1024], inline=use_inline)
    footer_text = format_template_text(tpl.footer_template, context, 2048)
    if footer_text:
        embed.set_footer(text=footer_text)
    return embed


def _extract_id(raw: str) -> int | None:
    cleaned = raw.strip()
    match = re.fullmatch(r"(?:<[@#][!&]?)?(\d+)>?", cleaned)
    return int(match.group(1)) if match else None


async def try_dm(user: discord.abc.User, text: str) -> bool:
    """DM a user. Return False if their DMs are closed or they blocked the bot."""
    try:
        await user.send(text)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


class ModerationCog:
    """Registers and implements all moderation, utility, and info slash commands."""

    def __init__(self, client: discord.Client, config: BotConfig, db: BotDatabase) -> None:
        self.client = client
        self.config = config
        self.db = db
        self._recent_bot_kicks: dict[tuple[int, int], float] = {}
        self._recent_bot_bans: dict[tuple[int, int], float] = {}
        self._recent_bot_unbans: dict[tuple[int, int], float] = {}
        self._warned_missing_log: set[tuple[int, str]] = set()

    def _allowed_guilds(self) -> list[discord.Guild]:
        return [
            g
            for g in self.client.guilds
            if is_allowed_guild(g.id, self.config.allowed_guild_ids)
        ]

    def _check_admin_access(self, interaction: discord.Interaction) -> str | None:
        """Enforce DM non-admin refusal and allowed-guild rules."""
        if interaction.guild is None:
            if not is_trusted_admin(interaction.user.id, self.config.admin_user_ids):
                return DM_REFUSAL_MESSAGE
            return None
        if not is_allowed_guild(interaction.guild.id, self.config.allowed_guild_ids):
            return "This server is not authorized to use this bot."
        if not is_trusted_admin(interaction.user.id, self.config.admin_user_ids):
            return ADMIN_REQUIRED_MESSAGE
        return None

    async def _resolve_guild(
        self, interaction: discord.Interaction, server: str | None
    ) -> tuple[discord.Guild | None, str | None]:
        if err := self._check_admin_access(interaction):
            return None, err
        return resolve_guild_from_list(
            self._allowed_guilds(),
            self.config.allowed_guild_ids,
            interaction.guild,
            server,
        )

    async def _defer(self, interaction: discord.Interaction, *, ephemeral: bool) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=ephemeral)

    async def _reply(
        self,
        interaction: discord.Interaction,
        content: str | None = None,
        *,
        embed: discord.Embed | None = None,
        ephemeral: bool = False,
    ) -> None:
        kwargs: dict[str, object] = {"ephemeral": ephemeral}
        if content is not None:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if interaction.response.is_done():
            await interaction.followup.send(**kwargs)  # type: ignore[arg-type]
        else:
            await interaction.response.send_message(**kwargs)  # type: ignore[arg-type]

    def _guild_for_autocomplete(
        self, interaction: discord.Interaction
    ) -> discord.Guild | None:
        allowed = self._allowed_guilds()
        server_val = getattr(interaction.namespace, "server", None)
        if isinstance(server_val, str) and server_val.strip():
            guild, _ = resolve_guild_from_list(
                allowed, self.config.allowed_guild_ids, interaction.guild, server_val
            )
            return guild
        if interaction.guild is not None and is_allowed_guild(
            interaction.guild.id, self.config.allowed_guild_ids
        ):
            return interaction.guild
        if len(allowed) == 1:
            return allowed[0]
        return None

    async def _resolve_member(
        self, guild: discord.Guild, raw: str
    ) -> discord.Member | None:
        uid = _extract_id(raw)
        if uid is not None:
            member = guild.get_member(uid)
            if member is not None:
                return member
            try:
                return await guild.fetch_member(uid)
            except discord.HTTPException:
                return None

        needle = raw.strip().lstrip("@").lower()
        for member in guild.members:
            if (
                member.name.lower() == needle
                or member.display_name.lower() == needle
                or (member.global_name and member.global_name.lower() == needle)
            ):
                return member
        return None

    def _resolve_role(self, guild: discord.Guild, raw: str) -> discord.Role | None:
        rid = _extract_id(raw)
        if rid is not None:
            return guild.get_role(rid)
        needle = raw.strip().lstrip("@").lower()
        for role in guild.roles:
            if role.name.lower() == needle:
                return role
        return None

    def _resolve_channel(
        self,
        guild: discord.Guild,
        interaction: discord.Interaction,
        raw: str | None,
    ) -> tuple[discord.TextChannel | None, str | None]:
        if raw and raw.strip():
            cid = _extract_id(raw)
            if cid is not None:
                ch = guild.get_channel(cid)
                if isinstance(ch, discord.TextChannel):
                    return ch, None
                return None, "Channel not found or not a text channel."
            needle = raw.strip().lstrip("#").lower()
            for ch in guild.text_channels:
                if ch.name.lower() == needle:
                    return ch, None
            return None, "Text channel not found in that server."

        if (
            interaction.guild is not None
            and interaction.guild.id == guild.id
            and isinstance(interaction.channel, discord.TextChannel)
        ):
            return interaction.channel, None

        return None, "Please specify a `channel` when running this command from a DM."

    async def _find_guild_channel(
        self, guild: discord.Guild, channel_id: int
    ) -> discord.abc.Messageable | None:
        ch = guild.get_channel_or_thread(channel_id)
        if ch is None:
            try:
                ch = await guild.fetch_channel(channel_id)
            except discord.HTTPException:
                return None
        if getattr(ch, "guild", None) != guild:
            return None
        if isinstance(ch, (discord.TextChannel, discord.Thread)):
            return ch
        return None

    async def _resolve_log_channel(
        self, guild: discord.Guild, log_type: str
    ) -> tuple[discord.abc.Messageable | None, str]:
        """Resolve `(channel, source)` for `log_type` in `guild`."""
        db_cid = await self.db.get_log_channel(guild.id, log_type)
        if db_cid is not None:
            ch = await self._find_guild_channel(guild, db_cid)
            if ch is not None:
                return ch, "database (/setlog)"

        env_ids, env_map = self.config.env_log_channels(log_type)
        mapped_cid = env_map.get(guild.id)
        if mapped_cid is not None:
            ch = await self._find_guild_channel(guild, mapped_cid)
            if ch is not None:
                return ch, ".env (guild:channel)"

        for cid in env_ids:
            ch = await self._find_guild_channel(guild, cid)
            if ch is not None:
                return ch, ".env"

        if log_type == "welcome" and guild.system_channel is not None:
            return guild.system_channel, "server system channel"

        return None, "not configured"

    def _missing_channel_perms_note(
        self, guild: discord.Guild, channel: discord.abc.GuildChannel, log_type: str
    ) -> str | None:
        perms = channel.permissions_for(guild.me)
        missing: list[str] = []
        if not perms.view_channel:
            missing.append("View Channel")
        if not perms.send_messages:
            missing.append("Send Messages")
        if log_type != "welcome" and not perms.embed_links:
            missing.append("Embed Links")
        if log_type == "deleted" and not perms.attach_files:
            missing.append("Attach Files")
        if not missing:
            return None
        return f"Warning: I am missing {', '.join(missing)} in #{channel.name}."

    def _mark_recent(self, store: dict[tuple[int, int], float], guild_id: int, user_id: int) -> None:
        now = time.monotonic()
        stale = [k for k, ts in store.items() if (now - ts) > 30.0]
        for k in stale:
            store.pop(k, None)
        store[(guild_id, user_id)] = now

    def _consume_recent(
        self, store: dict[tuple[int, int], float], guild_id: int, user_id: int, max_age: float = 15.0
    ) -> bool:
        ts = store.pop((guild_id, user_id), None)
        return ts is not None and (time.monotonic() - ts) <= max_age

    async def _send_log_embed(
        self,
        guild: discord.Guild,
        log_type: str,
        embed: discord.Embed,
        *,
        files: list[discord.File] | None = None,
    ) -> None:
        channel, _ = await self._resolve_log_channel(guild, log_type)
        if channel is None:
            key = (guild.id, log_type)
            if key not in self._warned_missing_log:
                self._warned_missing_log.add(key)
                logger.info(
                    "No %s log channel configured for guild %s (%s); use /setlog or .env.",
                    log_type,
                    guild.name,
                    guild.id,
                )
            return
        try:
            if files:
                await channel.send(
                    embed=embed,
                    files=files,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            logger.warning(
                "Failed to write %s log in guild %s: %s", log_type, guild.id, exc
            )
            if files:
                # Retry without attachments if Discord rejected oversized/unsupported media.
                try:
                    embed.add_field(
                        name="Media Upload Note",
                        value="Could not re-upload one or more attachments.",
                        inline=False,
                    )
                    await channel.send(
                        embed=embed, allowed_mentions=discord.AllowedMentions.none()
                    )
                except discord.HTTPException:
                    pass

    async def _resolve_embed_template(
        self, guild_id: int, template_key: str
    ) -> tuple[EmbedTemplate, bool]:
        custom = await self.db.get_embed_template(guild_id, template_key)
        if custom is not None:
            return custom, True
        return DEFAULT_EMBED_TEMPLATES[template_key], False

    async def _build_kick_embed(
        self,
        guild: discord.Guild,
        member: discord.abc.User,
        moderator: discord.abc.User | None,
        reason: str,
    ) -> discord.Embed:
        tpl, _ = await self._resolve_embed_template(guild.id, "kick")
        mod_name = str(moderator) if moderator else "Unknown"
        mod_id = str(moderator.id) if moderator else "unknown"
        ctx = {
            "server": guild.name,
            "mention": member.mention,
            "user": str(member),
            "user_id": str(member.id),
            "moderator": mod_name,
            "mod_mention": moderator.mention if moderator else mod_name,
            "mod_id": mod_id,
            "reason": reason or "No reason given",
        }
        return build_embed_from_template(
            tpl,
            ctx,
            author_icon_url=_avatar_url(moderator),
            thumbnail_url=_avatar_url(member),
            fields=[
                ("Member", str(member), True),
                ("Reason", (reason or "No reason given")[:1024], True),
            ],
        )

    async def log_mod_action(
        self,
        guild: discord.Guild,
        *,
        action: str,
        moderator: discord.abc.User,
        target: str,
        reason: str,
        details: str | None = None,
    ) -> None:
        tpl, is_custom = await self._resolve_embed_template(guild.id, "admin")
        ctx = {
            "server": guild.name,
            "action": action,
            "moderator": str(moderator),
            "mod_mention": getattr(moderator, "mention", str(moderator)),
            "mod_id": str(moderator.id),
            "target": target,
            "reason": reason or "No reason given",
            "details": details or "",
        }
        fields: list[tuple[str, str, bool]] = [
            ("Target", target[:1024], True),
            ("Reason", (reason or "No reason given")[:1024], True),
        ]
        if details:
            fields.append(("Details", details[:1024], False))
        embed = build_embed_from_template(
            tpl,
            ctx,
            color_override=None if is_custom else _color_for_action(action),
            author_icon_url=_avatar_url(moderator),
            fields=fields,
        )
        await self._send_log_embed(guild, "admin", embed)

    async def handle_member_join(self, member: discord.Member) -> None:
        if not is_allowed_guild(member.guild.id, self.config.allowed_guild_ids):
            return
        channel, _ = await self._resolve_log_channel(member.guild, "welcome")
        if channel is not None:
            tpl, _ = await self._resolve_embed_template(member.guild.id, "welcome")
            member_count = getattr(member.guild, "member_count", None) or "?"
            ctx = {
                "server": member.guild.name,
                "mention": member.mention,
                "user": str(member),
                "user_id": str(member.id),
                "member_count": str(member_count),
            }
            embed = build_embed_from_template(
                tpl,
                ctx,
                author_icon_url=_avatar_url(member),
                thumbnail_url=_avatar_url(member),
            )
            try:
                await channel.send(
                    content=member.mention,
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions(users=[member]),
                )
            except discord.HTTPException as exc:
                logger.warning("Could not send welcome in guild %s: %s", member.guild.id, exc)
        await try_dm(
            member,
            f"Welcome to **{member.guild.name}**! Read the rules and say hi.",
        )

    async def _find_recent_audit_entry(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: int,
        max_age_seconds: float = 15.0,
    ) -> discord.AuditLogEntry | None:
        if not guild.me.guild_permissions.view_audit_log:
            return None
        now = datetime.now(timezone.utc)
        try:
            async for entry in guild.audit_logs(limit=5, action=action):
                if getattr(entry.target, "id", None) == target_id:
                    age = (now - entry.created_at).total_seconds()
                    if age <= max_age_seconds:
                        return entry
        except discord.HTTPException:
            return None
        return None

    async def handle_member_remove(self, member: discord.Member) -> None:
        guild = member.guild
        if not is_allowed_guild(guild.id, self.config.allowed_guild_ids):
            return

        # Skip leave log if this removal came from a recent ban (bans go to admin log).
        if (guild.id, member.id) in self._recent_bot_bans:
            return

        # If kicked via /kick, log_kick already posted.
        if self._consume_recent(self._recent_bot_kicks, guild.id, member.id):
            return

        ban_entry = await self._find_recent_audit_entry(
            guild, discord.AuditLogAction.ban, member.id
        )
        if ban_entry is not None:
            return

        kick_entry = await self._find_recent_audit_entry(
            guild, discord.AuditLogAction.kick, member.id
        )
        if kick_entry is not None:
            embed = await self._build_kick_embed(
                guild,
                member,
                kick_entry.user,
                kick_entry.reason or "No reason given",
            )
            await self._send_log_embed(guild, "leave", embed)
            return

        leave_tpl, _ = await self._resolve_embed_template(guild.id, "leave")
        leave_ctx = {
            "server": guild.name,
            "mention": member.mention,
            "user": str(member),
            "user_id": str(member.id),
            "member_count": str(getattr(guild, "member_count", None) or "?"),
        }
        embed = build_embed_from_template(
            leave_tpl,
            leave_ctx,
            author_icon_url=_avatar_url(member),
            thumbnail_url=_avatar_url(member),
        )
        await self._send_log_embed(guild, "leave", embed)

    async def handle_member_ban(self, guild: discord.Guild, user: discord.User) -> None:
        if not is_allowed_guild(guild.id, self.config.allowed_guild_ids):
            return
        if self._consume_recent(self._recent_bot_bans, guild.id, user.id):
            return
        entry = await self._find_recent_audit_entry(guild, discord.AuditLogAction.ban, user.id)
        mod_obj = entry.user if entry and entry.user else None
        mod_label = str(mod_obj) if mod_obj else "Unknown (check View Audit Log)"
        reason = entry.reason if entry and entry.reason else "No reason given"
        tpl, is_custom = await self._resolve_embed_template(guild.id, "admin")
        ctx = {
            "server": guild.name,
            "action": "Ban (Discord UI)",
            "moderator": mod_label,
            "mod_mention": mod_obj.mention if mod_obj else mod_label,
            "mod_id": str(mod_obj.id) if mod_obj else "unknown",
            "target": f"{user.mention} ({user})",
            "reason": reason,
            "details": f"User ID: {user.id}",
        }
        embed = build_embed_from_template(
            tpl,
            ctx,
            color_override=None if is_custom else EMBED_COLORS["crimson"],
            author_icon_url=_avatar_url(mod_obj),
            thumbnail_url=_avatar_url(user),
            fields=[
                ("Target", f"{user.mention} ({user})", True),
                ("Reason", reason[:1024], True),
            ],
        )
        await self._send_log_embed(guild, "admin", embed)

    async def handle_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        if not is_allowed_guild(guild.id, self.config.allowed_guild_ids):
            return
        if self._consume_recent(self._recent_bot_unbans, guild.id, user.id):
            return
        entry = await self._find_recent_audit_entry(guild, discord.AuditLogAction.unban, user.id)
        mod_obj = entry.user if entry and entry.user else None
        mod_label = str(mod_obj) if mod_obj else "Unknown (check View Audit Log)"
        reason = entry.reason if entry and entry.reason else "No reason given"
        tpl, is_custom = await self._resolve_embed_template(guild.id, "admin")
        ctx = {
            "server": guild.name,
            "action": "Unban (Discord UI)",
            "moderator": mod_label,
            "mod_mention": mod_obj.mention if mod_obj else mod_label,
            "mod_id": str(mod_obj.id) if mod_obj else "unknown",
            "target": f"{user.mention} ({user})",
            "reason": reason,
            "details": f"User ID: {user.id}",
        }
        embed = build_embed_from_template(
            tpl,
            ctx,
            color_override=None if is_custom else EMBED_COLORS["emerald"],
            author_icon_url=_avatar_url(mod_obj),
            fields=[
                ("Target", f"{user.mention} ({user})", True),
                ("Reason", reason[:1024], True),
            ],
        )
        await self._send_log_embed(guild, "admin", embed)

    async def handle_message_delete(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return
        if not is_allowed_guild(message.guild.id, self.config.allowed_guild_ids):
            return

        delete_channel, _ = await self._resolve_log_channel(message.guild, "deleted")
        if delete_channel is None:
            return
        if getattr(delete_channel, "id", None) == message.channel.id:
            return  # Avoid logging deletions inside the delete-log channel itself.

        content_text = (message.content or "").strip() or "*(no text — media only)*"
        del_tpl, _ = await self._resolve_embed_template(message.guild.id, "deleted")
        del_ctx = {
            "server": message.guild.name,
            "mention": message.author.mention,
            "user": str(message.author),
            "user_id": str(message.author.id),
            "channel": f"<#{message.channel.id}>",
            "channel_id": str(message.channel.id),
            "content": content_text,
            "msg_id": str(message.id),
        }

        files: list[discord.File] = []
        attachment_notes: list[str] = []
        total_bytes = 0
        max_bytes = self.config.max_upload_bytes
        for att in (message.attachments or [])[:10]:
            size = getattr(att, "size", 0) or 0
            ctype = getattr(att, "content_type", None) or "file"
            attachment_notes.append(f"`{att.filename}` ({ctype}, {size} B)")
            if size <= max_bytes and (total_bytes + size) <= max_bytes:
                data: bytes | None = None
                try:
                    data = await att.read(use_cached=True)
                except discord.HTTPException:
                    try:
                        data = await att.read(use_cached=False)
                    except discord.HTTPException:
                        data = None
                if data is not None and len(data) <= max_bytes and (total_bytes + len(data)) <= max_bytes:
                    files.append(discord.File(io.BytesIO(data), filename=att.filename))
                    total_bytes += len(data)

        fields: list[tuple[str, str, bool]] = [
            ("Author", message.author.mention, True),
            ("Channel", f"<#{message.channel.id}>", True),
        ]
        if attachment_notes:
            fields.append(("Attachments", " • ".join(attachment_notes)[:1024], False))

        embed = build_embed_from_template(
            del_tpl,
            del_ctx,
            author_icon_url=_avatar_url(message.author),
            thumbnail_url=_avatar_url(message.author),
            fields=fields,
        )
        await self._send_log_embed(message.guild, "deleted", embed, files=files)

    async def handle_bulk_message_delete(self, messages: list[discord.Message]) -> None:
        if not messages:
            return
        sample = messages[0]
        guild = sample.guild
        if guild is None or not is_allowed_guild(guild.id, self.config.allowed_guild_ids):
            return
        delete_channel, _ = await self._resolve_log_channel(guild, "deleted")
        if delete_channel is None or getattr(delete_channel, "id", None) == sample.channel.id:
            return

        user_msgs = [m for m in messages if not m.author.bot]
        if not user_msgs:
            return

        snippets: list[str] = []
        for m in user_msgs[-10:]:
            text = (m.content or "").strip().replace("\n", " ")
            media_tag = f" [+{len(m.attachments)} media]" if m.attachments else ""
            snippets.append(f"**{m.author}**: {(text[:120] or '(no text)')}{media_tag}")

        embed = discord.Embed(
            description="\n".join(snippets)[:4000],
            color=EMBED_COLORS["crimson"],
            timestamp=discord.utils.utcnow(),
        )
        embed.set_author(name=f"Bulk Delete • {len(user_msgs)} message(s)")
        embed.add_field(name="Channel", value=f"<#{sample.channel.id}>", inline=True)
        embed.set_footer(text=f"Channel ID: {sample.channel.id}")
        await self._send_log_embed(guild, "deleted", embed)

    async def handle_message_edit(
        self, before: discord.Message, after: discord.Message
    ) -> None:
        if after.guild is None or after.author.bot:
            return
        if not is_allowed_guild(after.guild.id, self.config.allowed_guild_ids):
            return
        # Ignore embed-unfurl or pin events where text did not change.
        if before.content == after.content:
            return

        edit_channel, _ = await self._resolve_log_channel(after.guild, "edited")
        if edit_channel is None or getattr(edit_channel, "id", None) == after.channel.id:
            return

        edit_tpl, _ = await self._resolve_embed_template(after.guild.id, "edited")
        before_text = (before.content or "*(empty)*")[:1024]
        after_text = (after.content or "*(empty)*")[:1024]
        edit_ctx = {
            "server": after.guild.name,
            "mention": after.author.mention,
            "user": str(after.author),
            "user_id": str(after.author.id),
            "channel": f"<#{after.channel.id}>",
            "channel_id": str(after.channel.id),
            "before": before_text,
            "after": after_text,
            "jump_url": after.jump_url,
            "msg_id": str(after.id),
        }
        embed = build_embed_from_template(
            edit_tpl,
            edit_ctx,
            author_icon_url=_avatar_url(after.author),
            thumbnail_url=_avatar_url(after.author),
            fields=[
                ("Author", after.author.mention, True),
                ("Location", f"<#{after.channel.id}> • [Jump]({after.jump_url})", True),
                ("Before", before_text, False),
                ("After", after_text, False),
            ],
        )
        # Intentionally excludes attachments/media per user requirement.
        await self._send_log_embed(after.guild, "edited", embed)

    # ---------- Autocompletes ----------

    async def _ac_server(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not is_trusted_admin(interaction.user.id, self.config.admin_user_ids):
            return []
        needle = current.lower().strip()
        choices: list[app_commands.Choice[str]] = []
        for g in self._allowed_guilds():
            label = f"{g.name} ({g.id})"
            if not needle or needle in label.lower():
                choices.append(app_commands.Choice(name=label[:100], value=str(g.id)))
            if len(choices) >= 25:
                break
        return choices

    async def _ac_member(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not is_trusted_admin(interaction.user.id, self.config.admin_user_ids):
            return []
        guild = self._guild_for_autocomplete(interaction)
        if guild is None:
            return []
        needle = current.lower().strip()
        choices: list[app_commands.Choice[str]] = []
        for m in guild.members:
            label = f"{m.display_name} (@{m.name})"
            if not needle or needle in label.lower() or needle in str(m.id):
                choices.append(app_commands.Choice(name=label[:100], value=str(m.id)))
            if len(choices) >= 25:
                break
        return choices

    async def _ac_role(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not is_trusted_admin(interaction.user.id, self.config.admin_user_ids):
            return []
        guild = self._guild_for_autocomplete(interaction)
        if guild is None:
            return []
        needle = current.lower().strip()
        choices: list[app_commands.Choice[str]] = []
        for r in reversed(guild.roles):
            if r.is_default() or r.managed:
                continue
            if not needle or needle in r.name.lower() or needle in str(r.id):
                choices.append(app_commands.Choice(name=r.name[:100], value=str(r.id)))
            if len(choices) >= 25:
                break
        return choices

    async def _ac_channel(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not is_trusted_admin(interaction.user.id, self.config.admin_user_ids):
            return []
        guild = self._guild_for_autocomplete(interaction)
        if guild is None:
            return []
        needle = current.lower().strip().lstrip("#")
        choices: list[app_commands.Choice[str]] = []
        for ch in guild.text_channels:
            label = f"#{ch.name}"
            if not needle or needle in ch.name.lower() or needle in str(ch.id):
                choices.append(app_commands.Choice(name=label[:100], value=str(ch.id)))
            if len(choices) >= 25:
                break
        return choices

    async def _ac_banned_user(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not is_trusted_admin(interaction.user.id, self.config.admin_user_ids):
            return []
        guild = self._guild_for_autocomplete(interaction)
        if guild is None or not guild.me.guild_permissions.ban_members:
            return []
        needle = current.lower().strip()
        choices: list[app_commands.Choice[str]] = []
        try:
            async for entry in guild.bans(limit=25):
                label = f"{entry.user} ({entry.user.id})"
                if not needle or needle in label.lower():
                    choices.append(app_commands.Choice(name=label[:100], value=str(entry.user.id)))
        except discord.HTTPException:
            return []
        return choices

    def register(self, tree: app_commands.CommandTree) -> None:
        """Attach all slash commands to `tree`."""
        _ac_server = self._ac_server
        _ac_member = self._ac_member
        _ac_role = self._ac_role
        _ac_channel = self._ac_channel
        _ac_banned_user = self._ac_banned_user

        @tree.command(name="kick", description="Kick a member")
        @app_commands.describe(member="Member to kick", reason="Reason", server="Server (required in DMs)")
        @app_commands.autocomplete(member=_ac_member, server=_ac_server)
        async def kick_cmd(
            interaction: discord.Interaction,
            member: str,
            reason: str = "No reason given",
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            is_dm = interaction.guild is None
            await self._defer(interaction, ephemeral=is_dm)
            if not guild.me.guild_permissions.kick_members:
                return await self._reply(interaction, "I am missing the Kick Members permission.", ephemeral=True)

            target = await self._resolve_member(guild, member)
            if target is None:
                return await self._reply(interaction, "Member not found in that server.", ephemeral=True)
            if act_err := can_act_on(guild, interaction.user.id, target, self.config.admin_user_ids):
                return await self._reply(interaction, act_err, ephemeral=True)

            dm_ok = await try_dm(target, f"You were kicked from **{guild.name}**. Reason: {reason}")
            self._mark_recent(self._recent_bot_kicks, guild.id, target.id)
            await target.kick(reason=f"{interaction.user}: {reason}")
            await self.log_mod_action(
                guild,
                action="Kick",
                moderator=interaction.user,
                target=f"{target.mention} ({target})",
                reason=reason,
                details=f"DM sent: {'yes' if dm_ok else 'no (closed)'}",
            )
            leave_embed = await self._build_kick_embed(guild, target, interaction.user, reason)
            await self._send_log_embed(guild, "leave", leave_embed)
            await self._reply(
                interaction,
                f"Kicked {target} from **{guild.name}** ({reason})."
                + ("" if dm_ok else " (Could not DM user.)"),
                ephemeral=is_dm,
            )

        @tree.command(name="ban", description="Ban a member")
        @app_commands.describe(member="Member to ban", reason="Reason", server="Server (required in DMs)")
        @app_commands.autocomplete(member=_ac_member, server=_ac_server)
        async def ban_cmd(
            interaction: discord.Interaction,
            member: str,
            reason: str = "No reason given",
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            is_dm = interaction.guild is None
            await self._defer(interaction, ephemeral=is_dm)
            if not guild.me.guild_permissions.ban_members:
                return await self._reply(interaction, "I am missing the Ban Members permission.", ephemeral=True)

            target = await self._resolve_member(guild, member)
            if target is None:
                return await self._reply(interaction, "Member not found in that server.", ephemeral=True)
            if act_err := can_act_on(guild, interaction.user.id, target, self.config.admin_user_ids):
                return await self._reply(interaction, act_err, ephemeral=True)

            dm_ok = await try_dm(target, f"You were banned from **{guild.name}**. Reason: {reason}")
            self._mark_recent(self._recent_bot_bans, guild.id, target.id)
            await target.ban(reason=f"{interaction.user}: {reason}")
            await self.log_mod_action(
                guild,
                action="Ban",
                moderator=interaction.user,
                target=f"{target.mention} ({target})",
                reason=reason,
                details=f"DM sent: {'yes' if dm_ok else 'no (closed)'}",
            )
            await self._reply(
                interaction,
                f"Banned {target} from **{guild.name}** ({reason})."
                + ("" if dm_ok else " (Could not DM user.)"),
                ephemeral=is_dm,
            )

        @tree.command(name="unban", description="Unban a user by ID or ban list")
        @app_commands.describe(user="Banned user ID or username", reason="Reason", server="Server (required in DMs)")
        @app_commands.autocomplete(user=_ac_banned_user, server=_ac_server)
        async def unban_cmd(
            interaction: discord.Interaction,
            user: str,
            reason: str = "No reason given",
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            is_dm = interaction.guild is None
            await self._defer(interaction, ephemeral=is_dm)
            if not guild.me.guild_permissions.ban_members:
                return await self._reply(interaction, "I am missing the Ban Members permission.", ephemeral=True)

            uid = _extract_id(user)
            target_user: discord.abc.Snowflake | None = None
            target_label = user
            if uid is not None:
                try:
                    ban_entry = await guild.fetch_ban(discord.Object(id=uid))
                    target_user = ban_entry.user
                    target_label = f"{ban_entry.user} (`{ban_entry.user.id}`)"
                except discord.NotFound:
                    return await self._reply(interaction, "That user is not banned.", ephemeral=True)
            else:
                needle = user.strip().lower()
                async for entry in guild.bans(limit=200):
                    if entry.user.name.lower() == needle or str(entry.user).lower() == needle:
                        target_user = entry.user
                        target_label = f"{entry.user} (`{entry.user.id}`)"
                        break
                if target_user is None:
                    return await self._reply(interaction, "Banned user not found.", ephemeral=True)

            self._mark_recent(self._recent_bot_unbans, guild.id, target_user.id)
            await guild.unban(target_user, reason=f"{interaction.user}: {reason}")
            await self.log_mod_action(
                guild,
                action="Unban",
                moderator=interaction.user,
                target=target_label,
                reason=reason,
            )
            await self._reply(
                interaction,
                f"Unbanned {target_label} in **{guild.name}** ({reason}).",
                ephemeral=is_dm,
            )

        @tree.command(name="timeout", description="Temporarily mute a member")
        @app_commands.describe(
            member="Member to time out",
            minutes="Duration in minutes (1 to 40320)",
            reason="Reason",
            server="Server (required in DMs)",
        )
        @app_commands.autocomplete(member=_ac_member, server=_ac_server)
        async def timeout_cmd(
            interaction: discord.Interaction,
            member: str,
            minutes: app_commands.Range[int, 1, 40320],
            reason: str = "No reason given",
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            is_dm = interaction.guild is None
            await self._defer(interaction, ephemeral=is_dm)
            if not guild.me.guild_permissions.moderate_members:
                return await self._reply(interaction, "I am missing the Moderate Members permission.", ephemeral=True)

            target = await self._resolve_member(guild, member)
            if target is None:
                return await self._reply(interaction, "Member not found in that server.", ephemeral=True)
            if act_err := can_act_on(guild, interaction.user.id, target, self.config.admin_user_ids):
                return await self._reply(interaction, act_err, ephemeral=True)

            await target.timeout(timedelta(minutes=minutes), reason=f"{interaction.user}: {reason}")
            dm_ok = await try_dm(
                target,
                f"You were timed out in **{guild.name}** for {minutes} min. Reason: {reason}",
            )
            await self.log_mod_action(
                guild,
                action="Timeout",
                moderator=interaction.user,
                target=f"{target.mention} ({target})",
                reason=reason,
                details=f"Duration: {minutes} min | DM sent: {'yes' if dm_ok else 'no'}",
            )
            await self._reply(
                interaction,
                f"Timed out {target} in **{guild.name}** for {minutes} min ({reason}).",
                ephemeral=is_dm,
            )

        @tree.command(name="warn", description="Issue and store a warning for a member")
        @app_commands.describe(member="Member to warn", reason="Reason", server="Server (required in DMs)")
        @app_commands.autocomplete(member=_ac_member, server=_ac_server)
        async def warn_cmd(
            interaction: discord.Interaction,
            member: str,
            reason: app_commands.Range[str, 1, 500],
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            is_dm = interaction.guild is None
            await self._defer(interaction, ephemeral=is_dm)

            target = await self._resolve_member(guild, member)
            if target is None:
                return await self._reply(interaction, "Member not found in that server.", ephemeral=True)
            if act_err := can_act_on(guild, interaction.user.id, target, self.config.admin_user_ids):
                return await self._reply(interaction, act_err, ephemeral=True)

            record = await self.db.add_warning(guild.id, target.id, interaction.user.id, reason)
            all_warnings = await self.db.get_warnings(guild.id, target.id)
            dm_ok = await try_dm(
                target,
                f"You received a warning in **{guild.name}**. Reason: {reason}",
            )
            await self.log_mod_action(
                guild,
                action="Warn",
                moderator=interaction.user,
                target=f"{target.mention} ({target})",
                reason=reason,
                details=f"Warning #{record.id} (total: {len(all_warnings)}) | DM sent: {'yes' if dm_ok else 'no'}",
            )
            await self._reply(
                interaction,
                f"Warned {target} in **{guild.name}** (total warnings: {len(all_warnings)}).",
                ephemeral=is_dm,
            )

        @tree.command(name="warnings", description="List stored warnings for a member")
        @app_commands.describe(member="Member to inspect", server="Server (required in DMs)")
        @app_commands.autocomplete(member=_ac_member, server=_ac_server)
        async def warnings_cmd(
            interaction: discord.Interaction,
            member: str,
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            await self._defer(interaction, ephemeral=True)

            target = await self._resolve_member(guild, member)
            if target is None:
                return await self._reply(interaction, "Member not found in that server.", ephemeral=True)

            items = await self.db.get_warnings(guild.id, target.id)
            if not items:
                return await self._reply(
                    interaction,
                    f"{target} has no warnings in **{guild.name}**.",
                    ephemeral=True,
                )

            lines = [
                f"`#{w.id}` • {w.reason} — <@{w.moderator_id}>"
                for w in items[-15:]
            ]
            embed = discord.Embed(
                description="\n".join(lines)[:4000],
                color=EMBED_COLORS["amber"],
                timestamp=discord.utils.utcnow(),
            )
            embed.set_author(
                name=f"Warnings • {target} ({len(items)} total)",
                icon_url=_avatar_url(target),
            )
            embed.set_footer(text=f"User ID: {target.id}")
            await self._reply(interaction, embed=embed, ephemeral=True)

        @tree.command(name="clearwarnings", description="Clear all stored warnings for a member")
        @app_commands.describe(member="Member to clear", reason="Reason", server="Server (required in DMs)")
        @app_commands.autocomplete(member=_ac_member, server=_ac_server)
        async def clearwarnings_cmd(
            interaction: discord.Interaction,
            member: str,
            reason: str = "Cleared by moderator",
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            await self._defer(interaction, ephemeral=True)

            target = await self._resolve_member(guild, member)
            if target is None:
                return await self._reply(interaction, "Member not found in that server.", ephemeral=True)

            deleted = await self.db.clear_warnings(guild.id, target.id)
            await self.log_mod_action(
                guild,
                action="Clear Warnings",
                moderator=interaction.user,
                target=f"{target.mention} ({target})",
                reason=reason,
                details=f"Cleared {deleted} warning(s)",
            )
            await self._reply(
                interaction,
                f"Cleared {deleted} warning(s) for {target} in **{guild.name}**.",
                ephemeral=True,
            )

        @tree.command(name="clear", description="Delete recent messages in a channel")
        @app_commands.describe(
            amount="Number of messages (1 to 100)",
            channel="Target channel (defaults to current channel)",
            reason="Reason",
            server="Server (required in DMs)",
        )
        @app_commands.autocomplete(channel=_ac_channel, server=_ac_server)
        async def clear_cmd(
            interaction: discord.Interaction,
            amount: app_commands.Range[int, 1, 100],
            channel: str | None = None,
            reason: str = "No reason given",
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await interaction.response.send_message(err or "Unavailable.", ephemeral=True)

            target_channel, ch_err = self._resolve_channel(guild, interaction, channel)
            if ch_err or target_channel is None:
                return await interaction.response.send_message(ch_err or "Channel error.", ephemeral=True)

            perms = target_channel.permissions_for(guild.me)
            if not (perms.manage_messages and perms.read_message_history):
                return await interaction.response.send_message(
                    "I need Manage Messages and Read Message History in that channel.",
                    ephemeral=True,
                )

            await interaction.response.defer(ephemeral=True)
            deleted = await target_channel.purge(limit=amount)
            await self.log_mod_action(
                guild,
                action="Clear Messages",
                moderator=interaction.user,
                target=f"<#{target_channel.id}>",
                reason=reason,
                details=f"Deleted {len(deleted)} message(s)",
            )
            await interaction.followup.send(
                f"Deleted {len(deleted)} message(s) in #{target_channel.name}.",
                ephemeral=True,
            )

        @tree.command(name="slowmode", description="Set slowmode delay on a text channel")
        @app_commands.describe(
            seconds="Slowmode delay in seconds (0 to disable, max 21600)",
            channel="Target channel (defaults to current channel)",
            reason="Reason",
            server="Server (required in DMs)",
        )
        @app_commands.autocomplete(channel=_ac_channel, server=_ac_server)
        async def slowmode_cmd(
            interaction: discord.Interaction,
            seconds: app_commands.Range[int, 0, 21600],
            channel: str | None = None,
            reason: str = "No reason given",
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            is_dm = interaction.guild is None
            await self._defer(interaction, ephemeral=is_dm)

            target_channel, ch_err = self._resolve_channel(guild, interaction, channel)
            if ch_err or target_channel is None:
                return await self._reply(interaction, ch_err or "Channel error.", ephemeral=True)
            if not target_channel.permissions_for(guild.me).manage_channels:
                return await self._reply(
                    interaction,
                    "I am missing Manage Channels permission in that channel.",
                    ephemeral=True,
                )

            await target_channel.edit(
                slowmode_delay=seconds, reason=f"{interaction.user}: {reason}"
            )
            await self.log_mod_action(
                guild,
                action="Slowmode",
                moderator=interaction.user,
                target=f"<#{target_channel.id}>",
                reason=reason,
                details=f"Delay set to {seconds}s",
            )
            await self._reply(
                interaction,
                f"Set slowmode in #{target_channel.name} to {seconds}s.",
                ephemeral=is_dm,
            )

        @tree.command(name="lock", description="Lock a text channel for @everyone")
        @app_commands.describe(
            channel="Target channel (defaults to current channel)",
            reason="Reason",
            server="Server (required in DMs)",
        )
        @app_commands.autocomplete(channel=_ac_channel, server=_ac_server)
        async def lock_cmd(
            interaction: discord.Interaction,
            channel: str | None = None,
            reason: str = "Channel locked",
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            is_dm = interaction.guild is None
            await self._defer(interaction, ephemeral=is_dm)

            target_channel, ch_err = self._resolve_channel(guild, interaction, channel)
            if ch_err or target_channel is None:
                return await self._reply(interaction, ch_err or "Channel error.", ephemeral=True)
            if not target_channel.permissions_for(guild.me).manage_channels:
                return await self._reply(
                    interaction,
                    "I am missing Manage Channels permission in that channel.",
                    ephemeral=True,
                )

            overwrite = target_channel.overwrites_for(guild.default_role)
            overwrite.send_messages = False
            await target_channel.set_permissions(
                guild.default_role,
                overwrite=overwrite,
                reason=f"{interaction.user}: {reason}",
            )
            await self.log_mod_action(
                guild,
                action="Lock Channel",
                moderator=interaction.user,
                target=f"<#{target_channel.id}>",
                reason=reason,
            )
            await self._reply(
                interaction,
                f"Locked #{target_channel.name} ({reason}).",
                ephemeral=is_dm,
            )

        @tree.command(name="unlock", description="Unlock a text channel for @everyone")
        @app_commands.describe(
            channel="Target channel (defaults to current channel)",
            reason="Reason",
            server="Server (required in DMs)",
        )
        @app_commands.autocomplete(channel=_ac_channel, server=_ac_server)
        async def unlock_cmd(
            interaction: discord.Interaction,
            channel: str | None = None,
            reason: str = "Channel unlocked",
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            is_dm = interaction.guild is None
            await self._defer(interaction, ephemeral=is_dm)

            target_channel, ch_err = self._resolve_channel(guild, interaction, channel)
            if ch_err or target_channel is None:
                return await self._reply(interaction, ch_err or "Channel error.", ephemeral=True)
            if not target_channel.permissions_for(guild.me).manage_channels:
                return await self._reply(
                    interaction,
                    "I am missing Manage Channels permission in that channel.",
                    ephemeral=True,
                )

            overwrite = target_channel.overwrites_for(guild.default_role)
            overwrite.send_messages = None
            await target_channel.set_permissions(
                guild.default_role,
                overwrite=overwrite,
                reason=f"{interaction.user}: {reason}",
            )
            await self.log_mod_action(
                guild,
                action="Unlock Channel",
                moderator=interaction.user,
                target=f"<#{target_channel.id}>",
                reason=reason,
            )
            await self._reply(
                interaction,
                f"Unlocked #{target_channel.name} ({reason}).",
                ephemeral=is_dm,
            )

        @tree.command(name="addrole", description="Give a role to a member")
        @app_commands.describe(
            member="Target member",
            role="Role to assign",
            reason="Reason",
            server="Server (required in DMs)",
        )
        @app_commands.autocomplete(member=_ac_member, role=_ac_role, server=_ac_server)
        async def addrole_cmd(
            interaction: discord.Interaction,
            member: str,
            role: str,
            reason: str = "No reason given",
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            is_dm = interaction.guild is None
            await self._defer(interaction, ephemeral=is_dm)
            if not guild.me.guild_permissions.manage_roles:
                return await self._reply(interaction, "I am missing Manage Roles permission.", ephemeral=True)

            target = await self._resolve_member(guild, member)
            if target is None:
                return await self._reply(interaction, "Member not found in that server.", ephemeral=True)
            target_role = self._resolve_role(guild, role)
            if target_role is None:
                return await self._reply(interaction, "Role not found in that server.", ephemeral=True)
            if role_err := can_manage_role(guild, interaction.user.id, target_role, self.config.admin_user_ids):
                return await self._reply(interaction, role_err, ephemeral=True)

            await target.add_roles(target_role, reason=f"{interaction.user}: {reason}")
            await self.log_mod_action(
                guild,
                action="Add Role",
                moderator=interaction.user,
                target=f"{target.mention} ({target})",
                reason=reason,
                details=f"Role: {target_role.name} (`{target_role.id}`)",
            )
            await self._reply(
                interaction,
                f"Gave **{target_role.name}** to {target} in **{guild.name}**.",
                ephemeral=is_dm,
            )

        @tree.command(name="removerole", description="Remove a role from a member")
        @app_commands.describe(
            member="Target member",
            role="Role to remove",
            reason="Reason",
            server="Server (required in DMs)",
        )
        @app_commands.autocomplete(member=_ac_member, role=_ac_role, server=_ac_server)
        async def removerole_cmd(
            interaction: discord.Interaction,
            member: str,
            role: str,
            reason: str = "No reason given",
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            is_dm = interaction.guild is None
            await self._defer(interaction, ephemeral=is_dm)
            if not guild.me.guild_permissions.manage_roles:
                return await self._reply(interaction, "I am missing Manage Roles permission.", ephemeral=True)

            target = await self._resolve_member(guild, member)
            if target is None:
                return await self._reply(interaction, "Member not found in that server.", ephemeral=True)
            target_role = self._resolve_role(guild, role)
            if target_role is None:
                return await self._reply(interaction, "Role not found in that server.", ephemeral=True)
            if role_err := can_manage_role(guild, interaction.user.id, target_role, self.config.admin_user_ids):
                return await self._reply(interaction, role_err, ephemeral=True)

            await target.remove_roles(target_role, reason=f"{interaction.user}: {reason}")
            await self.log_mod_action(
                guild,
                action="Remove Role",
                moderator=interaction.user,
                target=f"{target.mention} ({target})",
                reason=reason,
                details=f"Role: {target_role.name} (`{target_role.id}`)",
            )
            await self._reply(
                interaction,
                f"Removed **{target_role.name}** from {target} in **{guild.name}**.",
                ephemeral=is_dm,
            )

        @tree.command(name="dm", description="Send a DM to a member through the bot")
        @app_commands.describe(
            member="Member to DM",
            message="Message text",
            server="Server (required in DMs)",
        )
        @app_commands.autocomplete(member=_ac_member, server=_ac_server)
        async def dm_cmd(
            interaction: discord.Interaction,
            member: str,
            message: app_commands.Range[str, 1, 1500],
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            await self._defer(interaction, ephemeral=True)

            target = await self._resolve_member(guild, member)
            if target is None:
                return await self._reply(interaction, "Member not found in that server.", ephemeral=True)
            if target.bot:
                return await self._reply(interaction, "Bots can't receive DMs from me.", ephemeral=True)

            ok = await try_dm(
                target,
                f"Message from **{guild.name}** staff ({interaction.user}):\n{message}",
            )
            await self.log_mod_action(
                guild,
                action="Staff DM",
                moderator=interaction.user,
                target=f"{target.mention} ({target})",
                reason="Staff DM",
                details=f"Delivered: {'yes' if ok else 'no (closed)'}",
            )
            await self._reply(
                interaction,
                "DM sent." if ok else "Couldn't DM them: their DMs are closed or they blocked the bot.",
                ephemeral=True,
            )

        @tree.command(name="setmodlog", description="Set or clear the admin moderation log channel for a server")
        @app_commands.describe(
            channel="Text channel for admin mod logs (leave empty to clear override)",
            server="Server (required in DMs)",
        )
        @app_commands.autocomplete(channel=_ac_channel, server=_ac_server)
        async def setmodlog_cmd(
            interaction: discord.Interaction,
            channel: str | None = None,
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            await self._defer(interaction, ephemeral=True)

            if channel is None or not channel.strip():
                await self.db.set_log_channel(guild.id, "admin", None)
                return await self._reply(
                    interaction,
                    f"Cleared per-server admin mod-log override for **{guild.name}**.",
                    ephemeral=True,
                )

            target_channel, ch_err = self._resolve_channel(guild, interaction, channel)
            if ch_err or target_channel is None:
                return await self._reply(interaction, ch_err or "Channel error.", ephemeral=True)

            await self.db.set_log_channel(guild.id, "admin", target_channel.id)
            self._warned_missing_log.discard((guild.id, "admin"))
            perm_warn = self._missing_channel_perms_note(guild, target_channel, "admin")
            msg = f"Admin mod-log channel for **{guild.name}** set to #{target_channel.name}."
            if perm_warn:
                msg += f"\n{perm_warn}"
            await self._reply(interaction, msg, ephemeral=True)

        @tree.command(name="setlog", description="Configure a log channel (welcome, leave/kick, admin, deleted, edited)")
        @app_commands.describe(
            log_type="Which log stream to configure",
            channel="Target text channel (leave empty to clear override)",
            server="Server (required in DMs)",
        )
        @app_commands.choices(
            log_type=[
                app_commands.Choice(name="Welcome messages", value="welcome"),
                app_commands.Choice(name="Kicks & member leaves", value="leave"),
                app_commands.Choice(name="Admin log (bans & mod actions)", value="admin"),
                app_commands.Choice(name="Deleted messages (+ media)", value="deleted"),
                app_commands.Choice(name="Edited messages (no media)", value="edited"),
            ]
        )
        @app_commands.autocomplete(channel=_ac_channel, server=_ac_server)
        async def setlog_cmd(
            interaction: discord.Interaction,
            log_type: str,
            channel: str | None = None,
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            await self._defer(interaction, ephemeral=True)

            if channel is None or not channel.strip():
                await self.db.set_log_channel(guild.id, log_type, None)
                return await self._reply(
                    interaction,
                    f"Cleared `{log_type}` log override for **{guild.name}**.",
                    ephemeral=True,
                )

            target_channel, ch_err = self._resolve_channel(guild, interaction, channel)
            if ch_err or target_channel is None:
                return await self._reply(interaction, ch_err or "Channel error.", ephemeral=True)

            await self.db.set_log_channel(guild.id, log_type, target_channel.id)
            self._warned_missing_log.discard((guild.id, log_type))
            perm_warn = self._missing_channel_perms_note(guild, target_channel, log_type)
            msg = f"`{log_type}` log channel for **{guild.name}** set to #{target_channel.name}."
            if perm_warn:
                msg += f"\n{perm_warn}"
            await self._reply(interaction, msg, ephemeral=True)

        @tree.command(name="logsettings", description="Show configured log channels for a server")
        @app_commands.describe(server="Server (required in DMs)")
        @app_commands.autocomplete(server=_ac_server)
        async def logsettings_cmd(
            interaction: discord.Interaction,
            server: str | None = None,
        ) -> None:
            guild, err = await self._resolve_guild(interaction, server)
            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)
            await self._defer(interaction, ephemeral=True)

            labels = {
                "welcome": "Welcome",
                "leave": "Kicks & Leaves",
                "admin": "Admin Log",
                "deleted": "Deleted (+ Media)",
                "edited": "Edited (No Media)",
            }
            embed = discord.Embed(
                color=EMBED_COLORS["indigo"],
                timestamp=discord.utils.utcnow(),
            )
            embed.set_author(name=f"Log Channels • {guild.name}", icon_url=_avatar_url(guild))
            for ltype in LOG_TYPES:
                ch, source = await self._resolve_log_channel(guild, ltype)
                val = f"<#{ch.id}> (`{source}`)" if ch is not None else "Not configured"
                embed.add_field(name=labels.get(ltype, ltype), value=val, inline=True)
            embed.set_footer(text=f"Server ID: {guild.id}")
            await self._reply(interaction, embed=embed, ephemeral=True)

        @tree.command(name="serverinfo", description="Show basic server stats")
        @app_commands.describe(server="Server (required in DMs)")
        @app_commands.autocomplete(server=_ac_server)
        async def serverinfo_cmd(
            interaction: discord.Interaction,
            server: str | None = None,
        ) -> None:
            if interaction.guild is None:
                if not is_trusted_admin(interaction.user.id, self.config.admin_user_ids):
                    return await self._reply(interaction, DM_REFUSAL_MESSAGE, ephemeral=True)
                guild, err = resolve_guild_from_list(
                    self._allowed_guilds(), self.config.allowed_guild_ids, None, server
                )
            else:
                if not is_allowed_guild(interaction.guild.id, self.config.allowed_guild_ids):
                    return await self._reply(
                        interaction,
                        "This server is not authorized to use this bot.",
                        ephemeral=True,
                    )
                guild, err = resolve_guild_from_list(
                    self._allowed_guilds(),
                    self.config.allowed_guild_ids,
                    interaction.guild,
                    server,
                )

            if err or guild is None:
                return await self._reply(interaction, err or "Unavailable.", ephemeral=True)

            tpl, _ = await self._resolve_embed_template(guild.id, "serverinfo")
            ctx = {
                "server": guild.name,
                "server_id": str(guild.id),
                "member_count": str(guild.member_count),
            }
            embed = build_embed_from_template(
                tpl,
                ctx,
                author_icon_url=_avatar_url(guild),
                thumbnail_url=_avatar_url(guild),
                fields=[
                    ("Members", str(guild.member_count), True),
                    ("Channels", str(len(guild.channels)), True),
                    ("Roles", str(len(guild.roles)), True),
                    ("Owner", str(guild.owner), True),
                    ("Created", discord.utils.format_dt(guild.created_at, "D"), True),
                ],
            )
            await self._reply(interaction, embed=embed, ephemeral=(interaction.guild is None))

        @tree.command(name="help", description="Show what Veronica can do")
        async def help_cmd(interaction: discord.Interaction) -> None:
            if interaction.guild is None:
                if not is_trusted_admin(interaction.user.id, self.config.admin_user_ids):
                    return await interaction.response.send_message(DM_REFUSAL_MESSAGE, ephemeral=True)
            elif not is_allowed_guild(interaction.guild.id, self.config.allowed_guild_ids):
                return await interaction.response.send_message(
                    "This server is not authorized to use this bot.", ephemeral=True
                )

            is_admin = is_trusted_admin(interaction.user.id, self.config.admin_user_ids)
            if is_admin:
                text = (
                    "**Veronica — Admin Commands** (work in allowed servers & DMs via `server`):\n"
                    "- Moderation: `/kick`, `/ban`, `/unban`, `/timeout`, `/warn`, `/warnings`, `/clearwarnings`, `/clear`, `/slowmode`, `/lock`, `/unlock`\n"
                    "- Roles & Staff: `/addrole`, `/removerole`, `/dm`, `/setlog`, `/setmodlog`, `/logsettings`, `/serverinfo`\n"
                    "- Chat: `@Veronica` or reply to her message (or DM her directly as an admin)."
                )
            else:
                text = (
                    "Mention `@Veronica` or reply to her messages to chat, or use `/serverinfo`. "
                    "Moderation commands are restricted to bot administrators."
                )
            await interaction.response.send_message(text, ephemeral=True)
