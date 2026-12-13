"""Environment configuration loader for the Veronica Discord bot."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Mapping

from dotenv import load_dotenv

DEFAULT_GROQ_BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-20b"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


def parse_id_set(raw: str) -> frozenset[int]:
    """Parse a comma-separated string of numeric Discord IDs into a frozenset."""
    ids: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            ids.add(int(cleaned))
    return frozenset(ids)


def parse_bool(raw: str | None, default: bool = False) -> bool:
    """Parse an environment boolean flag."""
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def parse_int(raw: str | None, default: int, minimum: int = 0) -> int:
    """Parse an integer env value with a lower bound and fallback default."""
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, value)


def parse_float(raw: str | None, default: float, minimum: float = 0.0) -> float:
    """Parse a float env value with a lower bound and fallback default."""
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    return max(minimum, value)


def parse_channel_mapping(raw: str) -> tuple[frozenset[int], dict[int, int]]:
    """Parse `channel_id` and `guild_id:channel_id` comma-separated entries."""
    channel_ids: set[int] = set()
    guild_map: dict[int, int] = {}
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        if ":" in cleaned:
            guild_raw, channel_raw = cleaned.split(":", 1)
            if guild_raw.strip().isdigit() and channel_raw.strip().isdigit():
                guild_map[int(guild_raw.strip())] = int(channel_raw.strip())
        elif cleaned.isdigit():
            channel_ids.add(int(cleaned))
    return frozenset(channel_ids), guild_map


# Backward-compatible alias
parse_mod_log_channels = parse_channel_mapping


@dataclass(frozen=True)
class BotConfig:
    """Immutable runtime configuration for the bot."""

    discord_token: str
    admin_user_ids: frozenset[int]
    allowed_guild_ids: frozenset[int]
    auto_leave_unallowed_guilds: bool
    mod_log_channel_ids: frozenset[int]
    mod_log_guild_map: dict[int, int] = field(default_factory=dict)
    welcome_channel_ids: frozenset[int] = field(default_factory=frozenset)
    welcome_guild_map: dict[int, int] = field(default_factory=dict)
    leave_log_channel_ids: frozenset[int] = field(default_factory=frozenset)
    leave_log_guild_map: dict[int, int] = field(default_factory=dict)
    delete_log_channel_ids: frozenset[int] = field(default_factory=frozenset)
    delete_log_guild_map: dict[int, int] = field(default_factory=dict)
    edit_log_channel_ids: frozenset[int] = field(default_factory=frozenset)
    edit_log_guild_map: dict[int, int] = field(default_factory=dict)
    db_path: str = "veronica.db"

    # AI settings
    groq_api_key: str = ""
    groq_base_url: str = DEFAULT_GROQ_BASE_URL
    groq_model: str = DEFAULT_GROQ_MODEL
    gemini_api_key: str = ""
    gemini_base_url: str = DEFAULT_GEMINI_BASE_URL
    gemini_model: str = DEFAULT_GEMINI_MODEL
    ai_reply_to_everyone: bool = True
    ai_history_messages: int = 12
    ai_allowed_channel_ids: frozenset[int] = field(default_factory=frozenset)
    ai_user_cooldown_seconds: float = 8.0
    ai_max_output_tokens: int = 300
    ai_timeout_seconds: float = 20.0
    ai_global_rpm: int = 20
    ai_provider_cooldown_seconds: float = 300.0
    ai_max_input_chars: int = 4000
    ai_persona_file: str = "persona.md"

    # Social media link settings
    ig_cookies_file: str = ""
    reddit_cookies_file: str = ""
    max_upload_mb: float = 20.0
    ig_use_embed_fixer: bool = True
    ig_embed_fixer_domain: str = "www.ddinstagram.com"
    ig_cooldown_seconds: float = 15.0
    ig_download_timeout: float = 75.0

    # Web dashboard settings (for Render or local management)
    dashboard_enabled: bool = True
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8080
    dashboard_password: str = ""
    admin_dashboard_password: str = ""
    dashboard_session_secret: str = ""
    discord_client_id: str = ""
    discord_client_secret: str = ""
    discord_redirect_uri: str = ""

    @property
    def max_upload_bytes(self) -> int:
        return int(self.max_upload_mb * 1024 * 1024)

    def _default_cookie_path(self, filename: str) -> str:
        if self.db_path and self.db_path != ":memory:":
            parent = os.path.dirname(self.db_path)
            if parent:
                return os.path.join(parent, filename)
        return filename

    @property
    def effective_ig_cookies_file(self) -> str:
        return self.ig_cookies_file or self._default_cookie_path("cookies_ig.txt")

    @property
    def effective_reddit_cookies_file(self) -> str:
        return self.reddit_cookies_file or self._default_cookie_path("cookies_reddit.txt")

    def env_log_channels(self, log_type: str) -> tuple[frozenset[int], dict[int, int]]:
        """Return `(channel_ids, guild_map)` configured via env for `log_type`."""
        mapping = {
            "admin": (self.mod_log_channel_ids, self.mod_log_guild_map),
            "welcome": (self.welcome_channel_ids, self.welcome_guild_map),
            "leave": (self.leave_log_channel_ids, self.leave_log_guild_map),
            "deleted": (self.delete_log_channel_ids, self.delete_log_guild_map),
            "edited": (self.edit_log_channel_ids, self.edit_log_guild_map),
        }
        return mapping.get(log_type, (frozenset(), {}))


def load_config(
    env: Mapping[str, str] | None = None,
    *,
    require_token: bool = True,
    load_dotenv_file: bool = True,
) -> BotConfig:
    """Load configuration from `.env` and environment variables."""
    if env is None:
        if load_dotenv_file:
            load_dotenv()
        source: Mapping[str, str] = os.environ
    else:
        source = env

    token = source.get("DISCORD_TOKEN", "").strip()
    if require_token and not token:
        raise SystemExit(
            "Missing DISCORD_TOKEN. Copy .env.example to .env and set DISCORD_TOKEN before running."
        )

    mod_log_channels, mod_log_guild_map = parse_channel_mapping(
        source.get("MOD_LOG_CHANNEL_IDS", "")
    )
    welcome_channels, welcome_guild_map = parse_channel_mapping(
        source.get("WELCOME_CHANNEL_IDS", "")
    )
    leave_channels, leave_guild_map = parse_channel_mapping(
        source.get("LEAVE_LOG_CHANNEL_IDS", "")
    )
    delete_channels, delete_guild_map = parse_channel_mapping(
        source.get("DELETE_LOG_CHANNEL_IDS", "")
    )
    edit_channels, edit_guild_map = parse_channel_mapping(
        source.get("EDIT_LOG_CHANNEL_IDS", "")
    )

    return BotConfig(
        discord_token=token,
        admin_user_ids=parse_id_set(source.get("ADMIN_USER_IDS", "")),
        allowed_guild_ids=parse_id_set(source.get("ALLOWED_GUILD_IDS", "")),
        auto_leave_unallowed_guilds=parse_bool(
            source.get("AUTO_LEAVE_UNALLOWED_GUILDS"), default=False
        ),
        mod_log_channel_ids=mod_log_channels,
        mod_log_guild_map=mod_log_guild_map,
        welcome_channel_ids=welcome_channels,
        welcome_guild_map=welcome_guild_map,
        leave_log_channel_ids=leave_channels,
        leave_log_guild_map=leave_guild_map,
        delete_log_channel_ids=delete_channels,
        delete_log_guild_map=delete_guild_map,
        edit_log_channel_ids=edit_channels,
        edit_log_guild_map=edit_guild_map,
        db_path=source.get("DB_PATH", "veronica.db").strip() or "veronica.db",
        groq_api_key=source.get("GROQ_API_KEY", "").strip(),
        groq_base_url=(source.get("GROQ_BASE_URL", "").strip() or DEFAULT_GROQ_BASE_URL),
        groq_model=(source.get("GROQ_MODEL", "").strip() or DEFAULT_GROQ_MODEL),
        gemini_api_key=source.get("GEMINI_API_KEY", "").strip(),
        gemini_base_url=(source.get("GEMINI_BASE_URL", "").strip() or DEFAULT_GEMINI_BASE_URL),
        gemini_model=(source.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL),
        ai_reply_to_everyone=parse_bool(source.get("AI_REPLY_TO_EVERYONE"), default=True),
        ai_history_messages=parse_int(source.get("AI_HISTORY_MESSAGES"), default=12, minimum=1),
        ai_allowed_channel_ids=parse_id_set(source.get("AI_ALLOWED_CHANNEL_IDS", "")),
        ai_user_cooldown_seconds=parse_float(
            source.get("AI_USER_COOLDOWN_SECONDS"), default=8.0, minimum=0.0
        ),
        ai_max_output_tokens=parse_int(
            source.get("AI_MAX_OUTPUT_TOKENS"), default=300, minimum=16
        ),
        ai_timeout_seconds=parse_float(
            source.get("AI_TIMEOUT_SECONDS"), default=20.0, minimum=1.0
        ),
        ai_global_rpm=parse_int(source.get("AI_GLOBAL_RPM"), default=20, minimum=1),
        ai_provider_cooldown_seconds=parse_float(
            source.get("AI_PROVIDER_COOLDOWN_SECONDS"), default=300.0, minimum=1.0
        ),
        ai_max_input_chars=parse_int(
            source.get("AI_MAX_INPUT_CHARS"), default=4000, minimum=200
        ),
        ai_persona_file=source.get("AI_PERSONA_FILE", "persona.md").strip() or "persona.md",
        ig_cookies_file=source.get("IG_COOKIES_FILE", "").strip(),
        reddit_cookies_file=source.get("REDDIT_COOKIES_FILE", "").strip(),
        max_upload_mb=parse_float(source.get("MAX_UPLOAD_MB"), default=20.0, minimum=0.5),
        ig_use_embed_fixer=parse_bool(source.get("IG_USE_EMBED_FIXER"), default=True),
        ig_embed_fixer_domain=(
            source.get("IG_EMBED_FIXER_DOMAIN", "www.ddinstagram.com").strip()
            or "www.ddinstagram.com"
        ),
        ig_cooldown_seconds=parse_float(
            source.get("IG_COOLDOWN_SECONDS"), default=15.0, minimum=0.0
        ),
        ig_download_timeout=parse_float(
            source.get("IG_DOWNLOAD_TIMEOUT"), default=75.0, minimum=5.0
        ),
        dashboard_enabled=parse_bool(source.get("DASHBOARD_ENABLED"), default=True),
        dashboard_host=(
            source.get("DASHBOARD_HOST", "").strip()
            or ("0.0.0.0" if source.get("PORT", "").strip() else "127.0.0.1")
        ),
        dashboard_port=parse_int(
            source.get("PORT") or source.get("DASHBOARD_PORT"),
            default=8080,
            minimum=1,
        ),
        dashboard_password=source.get("DASHBOARD_PASSWORD", "").strip(),
        admin_dashboard_password=source.get("ADMIN_DASHBOARD_PASSWORD", "").strip(),
        dashboard_session_secret=source.get("DASHBOARD_SESSION_SECRET", "").strip(),
        discord_client_id=source.get("DISCORD_CLIENT_ID", "").strip(),
        discord_client_secret=source.get("DISCORD_CLIENT_SECRET", "").strip(),
        discord_redirect_uri=source.get("DISCORD_REDIRECT_URI", "").strip(),
    )


def apply_admin_overrides(config: BotConfig, overrides: Mapping[str, str]) -> None:
    """Apply persisted SQLite admin overrides onto a live BotConfig instance."""
    if not overrides:
        return
    if "max_upload_mb" in overrides:
        val = parse_float(overrides["max_upload_mb"], default=config.max_upload_mb, minimum=0.5)
        object.__setattr__(config, "max_upload_mb", val)
    if "ig_cooldown_seconds" in overrides:
        val_cd = parse_float(
            overrides["ig_cooldown_seconds"], default=config.ig_cooldown_seconds, minimum=0.0
        )
        object.__setattr__(config, "ig_cooldown_seconds", val_cd)
    if "ai_user_cooldown_seconds" in overrides:
        val_ai_cd = parse_float(
            overrides["ai_user_cooldown_seconds"],
            default=config.ai_user_cooldown_seconds,
            minimum=0.0,
        )
        object.__setattr__(config, "ai_user_cooldown_seconds", val_ai_cd)
    if "ig_use_embed_fixer" in overrides:
        val_b = parse_bool(overrides["ig_use_embed_fixer"], default=config.ig_use_embed_fixer)
        object.__setattr__(config, "ig_use_embed_fixer", val_b)
    if "ig_embed_fixer_domain" in overrides:
        dom = overrides["ig_embed_fixer_domain"].strip()
        if dom:
            object.__setattr__(config, "ig_embed_fixer_domain", dom)
    for field_name in ("groq_api_key", "gemini_api_key", "groq_model", "gemini_model"):
        if field_name in overrides:
            object.__setattr__(config, field_name, overrides[field_name].strip())
