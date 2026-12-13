"""SQLite persistence for moderation warnings and per-guild log channel settings."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

LOG_TYPES = ("welcome", "leave", "admin", "deleted", "edited")
EMBED_TEMPLATE_KEYS = ("welcome", "leave", "kick", "admin", "deleted", "edited", "serverinfo")


@dataclass(frozen=True)
class EmbedTemplate:
    """Customizable Discord embed template stored per guild."""

    template_key: str
    color_hex: str = "#8B5CF6"
    author_template: str = ""
    title_template: str = ""
    description_template: str = ""
    footer_template: str = ""
    show_author_avatar: bool = True
    show_thumbnail: bool = True
    show_timestamp: bool = True
    inline_fields: bool = True


@dataclass(frozen=True)
class WarningRecord:
    """Single moderation warning entry."""

    id: int
    guild_id: int
    user_id: int
    moderator_id: int
    reason: str
    created_at: str


@dataclass(frozen=True)
class GuildAISettings:
    """Per-guild AI overrides stored in SQLite (None = use .env default)."""

    reply_to_everyone: bool | None = None
    allowed_channel_ids: frozenset[int] | None = None


class BotDatabase:
    """SQLite database wrapper for warnings and guild settings."""

    def __init__(self, db_path: str = "veronica.db") -> None:
        self.db_path = db_path
        self._memory_conn: sqlite3.Connection | None = None
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_sync()

    def _connect(self) -> sqlite3.Connection:
        if self.db_path == ":memory:":
            if self._memory_conn is None:
                self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
                self._memory_conn.row_factory = sqlite3.Row
            return self._memory_conn
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _close_if_file(self, conn: sqlite3.Connection) -> None:
        if self.db_path != ":memory:":
            conn.close()

    def _init_sync(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS warnings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    moderator_id INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_warnings_guild_user
                ON warnings (guild_id, user_id)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS guild_settings (
                    guild_id INTEGER PRIMARY KEY,
                    mod_log_channel_id INTEGER
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS log_channels (
                    guild_id INTEGER NOT NULL,
                    log_type TEXT NOT NULL,
                    channel_id INTEGER,
                    PRIMARY KEY (guild_id, log_type)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ai_settings (
                    guild_id INTEGER PRIMARY KEY,
                    reply_to_everyone INTEGER,
                    allowed_channel_ids TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS embed_templates (
                    guild_id INTEGER NOT NULL,
                    template_key TEXT NOT NULL,
                    color_hex TEXT NOT NULL,
                    author_template TEXT NOT NULL,
                    title_template TEXT NOT NULL,
                    description_template TEXT NOT NULL,
                    footer_template TEXT NOT NULL,
                    show_author_avatar INTEGER NOT NULL,
                    show_thumbnail INTEGER NOT NULL,
                    show_timestamp INTEGER NOT NULL,
                    inline_fields INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, template_key)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS admin_kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            self._close_if_file(conn)

    def add_warning_sync(
        self, guild_id: int, user_id: int, moderator_id: int, reason: str
    ) -> WarningRecord:
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        conn = self._connect()
        try:
            cursor = conn.execute(
                """
                INSERT INTO warnings (guild_id, user_id, moderator_id, reason, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (guild_id, user_id, moderator_id, reason, created_at),
            )
            conn.commit()
            warning_id = int(cursor.lastrowid)
        finally:
            self._close_if_file(conn)
        return WarningRecord(
            id=warning_id,
            guild_id=guild_id,
            user_id=user_id,
            moderator_id=moderator_id,
            reason=reason,
            created_at=created_at,
        )

    def get_warnings_sync(self, guild_id: int, user_id: int) -> list[WarningRecord]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT id, guild_id, user_id, moderator_id, reason, created_at
                FROM warnings
                WHERE guild_id = ? AND user_id = ?
                ORDER BY id ASC
                """,
                (guild_id, user_id),
            ).fetchall()
        finally:
            self._close_if_file(conn)
        return [
            WarningRecord(
                id=row["id"],
                guild_id=row["guild_id"],
                user_id=row["user_id"],
                moderator_id=row["moderator_id"],
                reason=row["reason"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def clear_warnings_sync(self, guild_id: int, user_id: int) -> int:
        conn = self._connect()
        try:
            cursor = conn.execute(
                "DELETE FROM warnings WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            conn.commit()
            return int(cursor.rowcount)
        finally:
            self._close_if_file(conn)

    def set_log_channel_sync(
        self, guild_id: int, log_type: str, channel_id: int | None
    ) -> None:
        if log_type not in LOG_TYPES:
            raise ValueError(f"Unsupported log_type: {log_type}")
        conn = self._connect()
        try:
            if channel_id is None:
                conn.execute(
                    "DELETE FROM log_channels WHERE guild_id = ? AND log_type = ?",
                    (guild_id, log_type),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO log_channels (guild_id, log_type, channel_id)
                    VALUES (?, ?, ?)
                    ON CONFLICT(guild_id, log_type) DO UPDATE SET channel_id = excluded.channel_id
                    """,
                    (guild_id, log_type, channel_id),
                )
            if log_type == "admin":
                conn.execute(
                    """
                    INSERT INTO guild_settings (guild_id, mod_log_channel_id)
                    VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET mod_log_channel_id = excluded.mod_log_channel_id
                    """,
                    (guild_id, channel_id),
                )
            conn.commit()
        finally:
            self._close_if_file(conn)

    def get_log_channel_sync(self, guild_id: int, log_type: str) -> int | None:
        if log_type not in LOG_TYPES:
            raise ValueError(f"Unsupported log_type: {log_type}")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT channel_id FROM log_channels WHERE guild_id = ? AND log_type = ?",
                (guild_id, log_type),
            ).fetchone()
            if row is not None and row["channel_id"] is not None:
                return int(row["channel_id"])
            if log_type == "admin":
                legacy = conn.execute(
                    "SELECT mod_log_channel_id FROM guild_settings WHERE guild_id = ?",
                    (guild_id,),
                ).fetchone()
                if legacy is not None and legacy["mod_log_channel_id"] is not None:
                    return int(legacy["mod_log_channel_id"])
        finally:
            self._close_if_file(conn)
        return None

    def get_all_log_channels_sync(self, guild_id: int) -> dict[str, int]:
        result: dict[str, int] = {}
        for log_type in LOG_TYPES:
            cid = self.get_log_channel_sync(guild_id, log_type)
            if cid is not None:
                result[log_type] = cid
        return result

    def set_mod_log_channel_sync(self, guild_id: int, channel_id: int | None) -> None:
        self.set_log_channel_sync(guild_id, "admin", channel_id)

    def get_mod_log_channel_sync(self, guild_id: int) -> int | None:
        return self.get_log_channel_sync(guild_id, "admin")

    async def add_warning(
        self, guild_id: int, user_id: int, moderator_id: int, reason: str
    ) -> WarningRecord:
        return await asyncio.to_thread(
            self.add_warning_sync, guild_id, user_id, moderator_id, reason
        )

    async def get_warnings(self, guild_id: int, user_id: int) -> list[WarningRecord]:
        return await asyncio.to_thread(self.get_warnings_sync, guild_id, user_id)

    async def clear_warnings(self, guild_id: int, user_id: int) -> int:
        return await asyncio.to_thread(self.clear_warnings_sync, guild_id, user_id)

    async def set_log_channel(
        self, guild_id: int, log_type: str, channel_id: int | None
    ) -> None:
        await asyncio.to_thread(self.set_log_channel_sync, guild_id, log_type, channel_id)

    async def get_log_channel(self, guild_id: int, log_type: str) -> int | None:
        return await asyncio.to_thread(self.get_log_channel_sync, guild_id, log_type)

    async def get_all_log_channels(self, guild_id: int) -> dict[str, int]:
        return await asyncio.to_thread(self.get_all_log_channels_sync, guild_id)

    async def set_mod_log_channel(self, guild_id: int, channel_id: int | None) -> None:
        await asyncio.to_thread(self.set_mod_log_channel_sync, guild_id, channel_id)

    async def get_mod_log_channel(self, guild_id: int) -> int | None:
        return await asyncio.to_thread(self.get_mod_log_channel_sync, guild_id)

    def get_guild_warnings_sync(self, guild_id: int, limit: int = 50) -> list[WarningRecord]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT id, guild_id, user_id, moderator_id, reason, created_at
                FROM warnings
                WHERE guild_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (guild_id, limit),
            ).fetchall()
        finally:
            self._close_if_file(conn)
        return [
            WarningRecord(
                id=row["id"],
                guild_id=row["guild_id"],
                user_id=row["user_id"],
                moderator_id=row["moderator_id"],
                reason=row["reason"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    async def get_guild_warnings(self, guild_id: int, limit: int = 50) -> list[WarningRecord]:
        return await asyncio.to_thread(self.get_guild_warnings_sync, guild_id, limit)

    def set_ai_settings_sync(
        self,
        guild_id: int,
        reply_to_everyone: bool | None,
        allowed_channel_ids: frozenset[int] | None,
    ) -> None:
        reply_val = None if reply_to_everyone is None else (1 if reply_to_everyone else 0)
        channels_val = (
            None
            if allowed_channel_ids is None
            else ",".join(str(cid) for cid in sorted(allowed_channel_ids))
        )
        conn = self._connect()
        try:
            if reply_val is None and channels_val is None:
                conn.execute("DELETE FROM ai_settings WHERE guild_id = ?", (guild_id,))
            else:
                conn.execute(
                    """
                    INSERT INTO ai_settings (guild_id, reply_to_everyone, allowed_channel_ids)
                    VALUES (?, ?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET
                        reply_to_everyone = excluded.reply_to_everyone,
                        allowed_channel_ids = excluded.allowed_channel_ids
                    """,
                    (guild_id, reply_val, channels_val),
                )
            conn.commit()
        finally:
            self._close_if_file(conn)

    def get_ai_settings_sync(self, guild_id: int) -> GuildAISettings:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT reply_to_everyone, allowed_channel_ids FROM ai_settings WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
        finally:
            self._close_if_file(conn)
        if row is None:
            return GuildAISettings()
        reply_to_everyone = (
            None if row["reply_to_everyone"] is None else bool(row["reply_to_everyone"])
        )
        raw_channels = row["allowed_channel_ids"]
        if raw_channels is None:
            allowed_channels = None
        else:
            allowed_channels = frozenset(
                int(part) for part in raw_channels.split(",") if part.strip().isdigit()
            )
        return GuildAISettings(
            reply_to_everyone=reply_to_everyone,
            allowed_channel_ids=allowed_channels,
        )

    async def set_ai_settings(
        self,
        guild_id: int,
        reply_to_everyone: bool | None,
        allowed_channel_ids: frozenset[int] | None,
    ) -> None:
        await asyncio.to_thread(
            self.set_ai_settings_sync, guild_id, reply_to_everyone, allowed_channel_ids
        )

    async def get_ai_settings(self, guild_id: int) -> GuildAISettings:
        return await asyncio.to_thread(self.get_ai_settings_sync, guild_id)

    def set_embed_template_sync(self, guild_id: int, tpl: EmbedTemplate) -> None:
        if tpl.template_key not in EMBED_TEMPLATE_KEYS:
            raise ValueError(f"Unsupported template_key: {tpl.template_key}")
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO embed_templates (
                    guild_id, template_key, color_hex, author_template, title_template,
                    description_template, footer_template, show_author_avatar,
                    show_thumbnail, show_timestamp, inline_fields
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, template_key) DO UPDATE SET
                    color_hex = excluded.color_hex,
                    author_template = excluded.author_template,
                    title_template = excluded.title_template,
                    description_template = excluded.description_template,
                    footer_template = excluded.footer_template,
                    show_author_avatar = excluded.show_author_avatar,
                    show_thumbnail = excluded.show_thumbnail,
                    show_timestamp = excluded.show_timestamp,
                    inline_fields = excluded.inline_fields
                """,
                (
                    guild_id,
                    tpl.template_key,
                    tpl.color_hex,
                    tpl.author_template,
                    tpl.title_template,
                    tpl.description_template,
                    tpl.footer_template,
                    1 if tpl.show_author_avatar else 0,
                    1 if tpl.show_thumbnail else 0,
                    1 if tpl.show_timestamp else 0,
                    1 if tpl.inline_fields else 0,
                ),
            )
            conn.commit()
        finally:
            self._close_if_file(conn)

    def _row_to_template(self, row: sqlite3.Row) -> EmbedTemplate:
        return EmbedTemplate(
            template_key=row["template_key"],
            color_hex=row["color_hex"],
            author_template=row["author_template"],
            title_template=row["title_template"],
            description_template=row["description_template"],
            footer_template=row["footer_template"],
            show_author_avatar=bool(row["show_author_avatar"]),
            show_thumbnail=bool(row["show_thumbnail"]),
            show_timestamp=bool(row["show_timestamp"]),
            inline_fields=bool(row["inline_fields"]),
        )

    def get_embed_template_sync(self, guild_id: int, template_key: str) -> EmbedTemplate | None:
        if template_key not in EMBED_TEMPLATE_KEYS:
            raise ValueError(f"Unsupported template_key: {template_key}")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM embed_templates WHERE guild_id = ? AND template_key = ?",
                (guild_id, template_key),
            ).fetchone()
        finally:
            self._close_if_file(conn)
        return self._row_to_template(row) if row is not None else None

    def get_all_embed_templates_sync(self, guild_id: int) -> dict[str, EmbedTemplate]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM embed_templates WHERE guild_id = ?",
                (guild_id,),
            ).fetchall()
        finally:
            self._close_if_file(conn)
        return {row["template_key"]: self._row_to_template(row) for row in rows}

    def delete_embed_template_sync(self, guild_id: int, template_key: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "DELETE FROM embed_templates WHERE guild_id = ? AND template_key = ?",
                (guild_id, template_key),
            )
            conn.commit()
        finally:
            self._close_if_file(conn)

    async def set_embed_template(self, guild_id: int, tpl: EmbedTemplate) -> None:
        await asyncio.to_thread(self.set_embed_template_sync, guild_id, tpl)

    async def get_embed_template(self, guild_id: int, template_key: str) -> EmbedTemplate | None:
        return await asyncio.to_thread(self.get_embed_template_sync, guild_id, template_key)

    async def get_all_embed_templates(self, guild_id: int) -> dict[str, EmbedTemplate]:
        return await asyncio.to_thread(self.get_all_embed_templates_sync, guild_id)

    async def delete_embed_template(self, guild_id: int, template_key: str) -> None:
        await asyncio.to_thread(self.delete_embed_template_sync, guild_id, template_key)

    def get_allowed_guilds_override_sync(self) -> frozenset[int] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT value FROM admin_kv WHERE key = 'allowed_guild_ids'"
            ).fetchone()
        finally:
            self._close_if_file(conn)
        if row is None:
            return None
        return frozenset(
            int(p) for p in str(row["value"]).split(",") if p.strip().isdigit()
        )

    def set_allowed_guilds_override_sync(self, guild_ids: Iterable[int] | None) -> None:
        conn = self._connect()
        try:
            if guild_ids is None:
                conn.execute("DELETE FROM admin_kv WHERE key = 'allowed_guild_ids'")
            else:
                csv = ",".join(str(gid) for gid in sorted(set(guild_ids)))
                conn.execute(
                    """
                    INSERT INTO admin_kv (key, value)
                    VALUES ('allowed_guild_ids', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (csv,),
                )
            conn.commit()
        finally:
            self._close_if_file(conn)

    async def get_allowed_guilds_override(self) -> frozenset[int] | None:
        return await asyncio.to_thread(self.get_allowed_guilds_override_sync)

    async def set_allowed_guilds_override(self, guild_ids: Iterable[int] | None) -> None:
        await asyncio.to_thread(self.set_allowed_guilds_override_sync, guild_ids)

    def get_admin_overrides_sync(self) -> dict[str, str]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT key, value FROM admin_kv WHERE key != 'allowed_guild_ids'"
            ).fetchall()
            return {str(r["key"]): str(r["value"]) for r in rows}
        finally:
            self._close_if_file(conn)

    def set_admin_override_sync(self, key: str, value: str | None) -> None:
        conn = self._connect()
        try:
            if value is None:
                conn.execute("DELETE FROM admin_kv WHERE key = ?", (key,))
            else:
                conn.execute(
                    """
                    INSERT INTO admin_kv (key, value)
                    VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, value),
                )
            conn.commit()
        finally:
            self._close_if_file(conn)

    async def get_admin_overrides(self) -> dict[str, str]:
        return await asyncio.to_thread(self.get_admin_overrides_sync)

    async def set_admin_override(self, key: str, value: str | None) -> None:
        await asyncio.to_thread(self.set_admin_override_sync, key, value)

    def close(self) -> None:
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None
