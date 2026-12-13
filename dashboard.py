"""Built-in aiohttp web dashboard for managing Veronica bot settings locally or on Render."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlencode

import aiohttp
from aiohttp import web
import discord

from config import BotConfig
from db import EMBED_TEMPLATE_KEYS, LOG_TYPES, BotDatabase, EmbedTemplate
from moderation import DEFAULT_EMBED_TEMPLATES, build_embed_from_template
from permissions import is_allowed_guild, is_trusted_admin

logger = logging.getLogger("veronica.dashboard")

SESSION_COOKIE = "veronica_session"
ADMIN_COOKIE = "veronica_admin_session"
OAUTH_STATE_COOKIE = "veronica_oauth_state"
SESSION_TTL_SECONDS = 86400
ADMIN_TTL_SECONDS = 3600

LOG_LABELS = {
    "welcome": ("Welcome Messages", "Member join greetings (falls back to System Channel if unset)."),
    "leave": ("Kicks & Leaves", "Member departures and kicks."),
    "admin": ("Admin Log", "Bans, unbans, timeouts, warnings, role/channel mod actions."),
    "deleted": ("Deleted Messages (+ Media)", "User-deleted messages including images, videos, and files."),
    "edited": ("Edited Messages (No Media)", "User-edited message text diffs (excludes media)."),
}

EMBED_DESIGNER_META: dict[str, tuple[str, list[str], str]] = {
    "welcome": (
        "Welcome",
        ["{server}", "{mention}", "{user}", "{user_id}", "{member_count}"],
        "welcome",
    ),
    "leave": (
        "Member Left",
        ["{server}", "{mention}", "{user}", "{user_id}", "{member_count}"],
        "leave",
    ),
    "kick": (
        "Member Kicked",
        ["{server}", "{mention}", "{user}", "{user_id}", "{moderator}", "{mod_id}", "{reason}"],
        "leave",
    ),
    "admin": (
        "Admin Log",
        ["{server}", "{action}", "{moderator}", "{mod_id}", "{target}", "{reason}", "{details}"],
        "admin",
    ),
    "deleted": (
        "Deleted (+ Media)",
        ["{server}", "{mention}", "{user}", "{user_id}", "{channel}", "{content}", "{msg_id}"],
        "deleted",
    ),
    "edited": (
        "Edited (No Media)",
        ["{server}", "{mention}", "{user}", "{user_id}", "{channel}", "{before}", "{after}", "{jump_url}", "{msg_id}"],
        "edited",
    ),
    "serverinfo": (
        "Server Info",
        ["{server}", "{server_id}", "{member_count}"],
        "admin",
    ),
}


class DashboardServer:
    """Async web dashboard running alongside the Discord bot."""

    def __init__(
        self,
        bot: Any,
        config: BotConfig,
        db: BotDatabase,
        moderation: Any | None = None,
    ) -> None:
        self.bot = bot
        self.config = config
        self.db = db
        self.moderation = moderation
        if config.dashboard_session_secret:
            self._secret = config.dashboard_session_secret.encode("utf-8")
        else:
            logger.warning(
                "DASHBOARD_SESSION_SECRET is not set; using an ephemeral per-process random signing key."
            )
            self._secret = secrets.token_bytes(32)
        self._auth_failures: dict[str, list[float]] = {}
        self._auth_locked_until: dict[str, float] = {}
        self._global_auth_failures: list[float] = []
        self._global_auth_locked_until: float = 0.0
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    @property
    def oauth_enabled(self) -> bool:
        return bool(
            self.config.discord_client_id
            and self.config.discord_client_secret
            and self.config.discord_redirect_uri
        )

    @property
    def auth_configured(self) -> bool:
        return bool(self.config.dashboard_password) or self.oauth_enabled

    def _sign(self, payload_b64: str) -> str:
        sig = hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")

    def _encode_session(self, subject: str) -> str:
        payload = {
            "sub": subject,
            "exp": int(time.time()) + SESSION_TTL_SECONDS,
            "csrf": secrets.token_urlsafe(18),
        }
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        return f"{b64}.{self._sign(b64)}"

    def _decode_session(self, token: str | None) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        b64, sig = token.split(".", 1)
        if not hmac.compare_digest(sig, self._sign(b64)):
            return None
        padded = b64 + "=" * (-len(b64) % 4)
        try:
            data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict) or data.get("exp", 0) < int(time.time()):
            return None
        return data

    def _is_https(self, request: web.Request) -> bool:
        proto = request.headers.get("X-Forwarded-Proto", "")
        return request.secure or proto.split(",")[0].strip().lower() == "https"

    def _set_session_cookie(self, response: web.StreamResponse, request: web.Request, subject: str) -> None:
        response.set_cookie(
            SESSION_COOKIE,
            self._encode_session(subject),
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="Lax",
            secure=self._is_https(request),
            path="/",
        )

    def _allowed_guilds(self) -> list[Any]:
        return [
            g
            for g in getattr(self.bot, "guilds", [])
            if is_allowed_guild(g.id, self.config.allowed_guild_ids)
        ]

    def _require_session(self, request: web.Request) -> dict[str, Any] | None:
        if not self.auth_configured:
            return None
        return self._decode_session(request.cookies.get(SESSION_COOKIE))

    def _is_admin_locked(self, request: web.Request) -> bool:
        if not self.config.admin_dashboard_password:
            return True
        payload = self._decode_session(request.cookies.get(ADMIN_COOKIE))
        return not (payload and payload.get("sub") == "admin-unlocked")

    def _client_ip(self, request: web.Request) -> str:
        peer = str(request.remote or "unknown")
        # Only trust X-Forwarded-For when the direct TCP peer is a local/private reverse proxy,
        # and take the rightmost hop appended by the proxy (not the spoofable leftmost value).
        is_trusted_proxy = peer in {"127.0.0.1", "::1"} or peer.startswith(("10.", "192.168.", "172."))
        if is_trusted_proxy:
            xff = request.headers.get("X-Forwarded-For", "").strip()
            if xff:
                return xff.split(",")[-1].strip() or peer
        return peer

    def _check_auth_rate_limit(self, request: web.Request) -> int | None:
        """Return remaining lockout seconds if IP or global limiter is active, else None."""
        ip = self._client_ip(request)
        now = time.monotonic()
        until = max(self._auth_locked_until.get(ip, 0.0), self._global_auth_locked_until)
        if until > now:
            return max(1, int(until - now))
        return None

    def _record_auth_failure(self, request: web.Request) -> None:
        ip = self._client_ip(request)
        now = time.monotonic()
        recent = [t for t in self._auth_failures.get(ip, []) if now - t < 60.0]
        recent.append(now)
        self._auth_failures[ip] = recent
        if len(recent) >= 5:
            self._auth_locked_until[ip] = now + 300.0
            self._auth_failures.pop(ip, None)

        self._global_auth_failures = [t for t in self._global_auth_failures if now - t < 60.0]
        self._global_auth_failures.append(now)
        if len(self._global_auth_failures) >= 15:
            self._global_auth_locked_until = now + 300.0
            self._global_auth_failures.clear()

    def _clear_auth_failures(self, request: web.Request) -> None:
        ip = self._client_ip(request)
        self._auth_failures.pop(ip, None)
        self._auth_locked_until.pop(ip, None)

    def _set_admin_cookie(self, response: web.StreamResponse, request: web.Request) -> None:
        response.set_cookie(
            ADMIN_COOKIE,
            self._encode_session("admin-unlocked"),
            max_age=ADMIN_TTL_SECONDS,
            httponly=True,
            samesite="Lax",
            secure=self._is_https(request),
            path="/",
        )

    def _require_admin_session(
        self, request: web.Request, *, redirect_on_fail: bool = False
    ) -> dict[str, Any]:
        session = self._require_session(request)
        if session is None:
            if redirect_on_fail:
                raise web.HTTPFound("/login")
            raise web.HTTPUnauthorized(text="Authentication required")
        if self._is_admin_locked(request):
            if redirect_on_fail:
                raise web.HTTPFound("/admin/unlock")
            raise web.HTTPUnauthorized(text="Admin password unlock required")
        return session

    def _verify_csrf(self, session: dict[str, Any], form_token: str | None) -> bool:
        expected = session.get("csrf", "")
        return bool(expected and form_token and hmac.compare_digest(expected, form_token))

    def create_app(self) -> web.Application:
        app = web.Application(client_max_size=1024 * 1024)
        app.router.add_get("/health", self.handle_health)
        app.router.add_get("/login", self.handle_login_get)
        app.router.add_post("/login", self.handle_login_post)
        app.router.add_post("/logout", self.handle_logout)
        app.router.add_get("/auth/discord", self.handle_oauth_start)
        app.router.add_get("/auth/callback", self.handle_oauth_callback)
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/admin", self.handle_admin)
        app.router.add_get("/admin/unlock", self.handle_admin_unlock_get)
        app.router.add_post("/admin/unlock", self.handle_admin_unlock_post)
        app.router.add_post("/admin/lock", self.handle_admin_lock)
        app.router.add_post("/admin/guilds", self.handle_admin_guilds)
        app.router.add_post("/admin/settings", self.handle_admin_settings)
        app.router.add_post("/admin/api-keys", self.handle_admin_api_keys)
        app.router.add_post("/admin/ai/reset-cooldowns", self.handle_admin_reset_cooldowns)
        app.router.add_post("/admin/ai/test", self.handle_admin_test_ai)
        app.router.add_post("/admin/sync-commands", self.handle_admin_sync_commands)
        app.router.add_post("/guild/{guild_id}/logs", self.handle_save_logs)
        app.router.add_post("/guild/{guild_id}/ai", self.handle_save_ai)
        app.router.add_post("/guild/{guild_id}/embeds/{template_key}", self.handle_save_embed)
        app.router.add_post("/guild/{guild_id}/embeds/{template_key}/test", self.handle_test_embed)
        app.router.add_post("/guild/{guild_id}/warnings/{user_id}/clear", self.handle_clear_warnings)
        app.router.add_post("/cookies/{platform}", self.handle_save_cookies)
        return app

    async def start(self) -> None:
        if not self.auth_configured:
            logger.warning(
                "Dashboard is enabled but neither DASHBOARD_PASSWORD nor Discord OAuth2 is set. "
                "Set DASHBOARD_PASSWORD in .env / Render env vars to unlock dashboard sign-in."
            )
        app = self.create_app()
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(
            self._runner, self.config.dashboard_host, self.config.dashboard_port
        )
        try:
            await self._site.start()
        except OSError as exc:
            logger.error(
                "Could not start dashboard on %s:%s (%s). "
                "Stop any other running instance or change DASHBOARD_PORT in .env.",
                self.config.dashboard_host,
                self.config.dashboard_port,
                exc,
            )
            await self.stop()
            return
        display_host = (
            "localhost" if self.config.dashboard_host == "0.0.0.0" else self.config.dashboard_host
        )
        logger.info(
            "Dashboard listening on http://%s:%s (bound to %s:%s)",
            display_host,
            self.config.dashboard_port,
            self.config.dashboard_host,
            self.config.dashboard_port,
        )

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def handle_health(self, _request: web.Request) -> web.Response:
        bot_user = getattr(self.bot, "user", None)
        return web.json_response(
            {
                "status": "ok",
                "bot_connected": bot_user is not None,
                "guilds": len(self._allowed_guilds()),
            }
        )

    async def handle_login_get(self, request: web.Request) -> web.Response:
        if self._require_session(request) is not None:
            raise web.HTTPFound("/")
        error = request.query.get("err", "")
        return web.Response(text=self._render_login(error), content_type="text/html")

    async def handle_login_post(self, request: web.Request) -> web.Response:
        if not self.config.dashboard_password:
            raise web.HTTPFound("/login?err=Set+DASHBOARD_PASSWORD+in+environment+first.")
        retry_after = self._check_auth_rate_limit(request)
        if retry_after is not None:
            raise web.HTTPTooManyRequests(
                text=f"Too many failed login attempts. Try again in {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )
        form = await request.post()
        password = str(form.get("password", ""))
        if not hmac.compare_digest(password, self.config.dashboard_password):
            self._record_auth_failure(request)
            raise web.HTTPFound("/login?err=Invalid+passphrase.")
        self._clear_auth_failures(request)
        resp = web.HTTPFound("/")
        self._set_session_cookie(resp, request, "passphrase-admin")
        raise resp

    async def handle_logout(self, _request: web.Request) -> web.Response:
        resp = web.HTTPFound("/login")
        resp.del_cookie(SESSION_COOKIE, path="/")
        resp.del_cookie(ADMIN_COOKIE, path="/")
        raise resp

    async def handle_oauth_start(self, request: web.Request) -> web.Response:
        if not self.oauth_enabled:
            raise web.HTTPFound("/login?err=Discord+OAuth2+is+not+configured.")
        state = secrets.token_urlsafe(24)
        params = urlencode(
            {
                "client_id": self.config.discord_client_id,
                "redirect_uri": self.config.discord_redirect_uri,
                "response_type": "code",
                "scope": "identify",
                "state": state,
            }
        )
        resp = web.HTTPFound(f"https://discord.com/api/oauth2/authorize?{params}")
        resp.set_cookie(
            OAUTH_STATE_COOKIE,
            state,
            max_age=300,
            httponly=True,
            samesite="Lax",
            secure=self._is_https(request),
            path="/",
        )
        raise resp

    async def handle_oauth_callback(self, request: web.Request) -> web.Response:
        if not self.oauth_enabled:
            raise web.HTTPFound("/login?err=Discord+OAuth2+is+not+configured.")
        state = request.query.get("state", "")
        expected_state = request.cookies.get(OAUTH_STATE_COOKIE, "")
        if not state or not expected_state or not hmac.compare_digest(state, expected_state):
            raise web.HTTPFound("/login?err=Invalid+OAuth+state.")
        code = request.query.get("code", "")
        if not code:
            raise web.HTTPFound("/login?err=Missing+OAuth+code.")

        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                "https://discord.com/api/oauth2/token",
                data={
                    "client_id": self.config.discord_client_id,
                    "client_secret": self.config.discord_client_secret,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.config.discord_redirect_uri,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ) as token_resp:
                if token_resp.status != 200:
                    raise web.HTTPFound("/login?err=Discord+OAuth+token+exchange+failed.")
                token_data = await token_resp.json()
                access_token = token_data.get("access_token", "")

            async with session.get(
                "https://discord.com/api/users/@me",
                headers={"Authorization": f"Bearer {access_token}"},
            ) as user_resp:
                if user_resp.status != 200:
                    raise web.HTTPFound("/login?err=Failed+to+read+Discord+user.")
                user_data = await user_resp.json()

        raw_uid = str(user_data.get("id", ""))
        if not raw_uid.isdigit() or not is_trusted_admin(int(raw_uid), self.config.admin_user_ids):
            raise web.HTTPFound("/login?err=Your+Discord+account+is+not+in+ADMIN_USER_IDS.")

        resp = web.HTTPFound("/")
        resp.del_cookie(OAUTH_STATE_COOKIE, path="/")
        self._set_session_cookie(resp, request, f"discord:{raw_uid}")
        raise resp

    async def handle_index(self, request: web.Request) -> web.Response:
        session = self._require_session(request)
        if session is None:
            raise web.HTTPFound("/login")

        guilds = self._allowed_guilds()
        selected_guild = None
        req_gid = request.query.get("guild_id", "")
        if req_gid.isdigit():
            for g in guilds:
                if g.id == int(req_gid):
                    selected_guild = g
                    break
        if selected_guild is None and guilds:
            selected_guild = guilds[0]

        notice = request.query.get("saved", "")
        error_notice = request.query.get("err", "")
        req_tpl = request.query.get("tpl", "welcome")
        selected_tpl = req_tpl if req_tpl in EMBED_TEMPLATE_KEYS else "welcome"
        body = await self._render_dashboard(
            session, guilds, selected_guild, notice, error_notice, selected_tpl
        )
        return web.Response(text=body, content_type="text/html")

    async def handle_save_logs(self, request: web.Request) -> web.Response:
        session = self._require_session(request)
        if session is None:
            raise web.HTTPUnauthorized(text="Authentication required")

        gid_raw = request.match_info["guild_id"]
        if not gid_raw.isdigit() or not is_allowed_guild(int(gid_raw), self.config.allowed_guild_ids):
            raise web.HTTPForbidden(text="Guild not allowed")
        guild_id = int(gid_raw)

        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")

        for ltype in LOG_TYPES:
            val = str(form.get(f"log_{ltype}", "")).strip()
            if not val:
                await self.db.set_log_channel(guild_id, ltype, None)
            elif val.isdigit():
                await self.db.set_log_channel(guild_id, ltype, int(val))
            if self.moderation is not None:
                self.moderation._warned_missing_log.discard((guild_id, ltype))

        raise web.HTTPFound(f"/?guild_id={guild_id}&saved=Log+channels+updated")

    async def handle_save_ai(self, request: web.Request) -> web.Response:
        session = self._require_session(request)
        if session is None:
            raise web.HTTPUnauthorized(text="Authentication required")

        gid_raw = request.match_info["guild_id"]
        if not gid_raw.isdigit() or not is_allowed_guild(int(gid_raw), self.config.allowed_guild_ids):
            raise web.HTTPForbidden(text="Guild not allowed")
        guild_id = int(gid_raw)

        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")

        reply_mode = str(form.get("reply_to_everyone", "default"))
        reply_override: bool | None = None
        if reply_mode == "everyone":
            reply_override = True
        elif reply_mode == "admins":
            reply_override = False

        channel_mode = str(form.get("channel_mode", "default"))
        if channel_mode == "default":
            channels_override: frozenset[int] | None = None
        elif channel_mode == "all":
            channels_override = frozenset()
        else:
            selected = form.getall("ai_channels", [])
            channels_override = frozenset(int(v) for v in selected if str(v).isdigit())

        await self.db.set_ai_settings(guild_id, reply_override, channels_override)
        raise web.HTTPFound(f"/?guild_id={guild_id}&saved=AI+settings+updated")

    async def handle_clear_warnings(self, request: web.Request) -> web.Response:
        session = self._require_session(request)
        if session is None:
            raise web.HTTPUnauthorized(text="Authentication required")

        gid_raw = request.match_info["guild_id"]
        uid_raw = request.match_info["user_id"]
        if not gid_raw.isdigit() or not uid_raw.isdigit():
            raise web.HTTPBadRequest(text="Invalid ID")
        guild_id = int(gid_raw)
        if not is_allowed_guild(guild_id, self.config.allowed_guild_ids):
            raise web.HTTPForbidden(text="Guild not allowed")

        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")

        await self.db.clear_warnings(guild_id, int(uid_raw))
        raise web.HTTPFound(f"/?guild_id={guild_id}&saved=Warnings+cleared")

    def _cookie_target_path(self, platform: str) -> Path:
        if platform == "instagram":
            return Path(self.config.effective_ig_cookies_file)
        return Path(self.config.effective_reddit_cookies_file)

    @staticmethod
    def _is_valid_netscape_cookies(text: str) -> bool:
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if len(stripped.split("\t")) >= 6:
                return True
        return False

    async def handle_save_cookies(self, request: web.Request) -> web.Response:
        session = self._require_admin_session(request)

        platform = request.match_info["platform"].lower()
        if platform not in {"instagram", "reddit"}:
            raise web.HTTPBadRequest(text="Unsupported cookie platform")

        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")

        guild_id_raw = str(form.get("guild_id", "")).strip()
        tpl_raw = str(form.get("tpl", "welcome")).strip()
        next_page = str(form.get("next", "")).strip()
        if next_page == "admin":
            redirect_base = "/admin?"
        elif guild_id_raw.isdigit():
            redirect_base = f"/?guild_id={guild_id_raw}&tpl={quote_plus(tpl_raw)}"
        else:
            redirect_base = "/?"
        sep = "&" if "?" in redirect_base and not redirect_base.endswith("?") else ""
        target_path = self._cookie_target_path(platform)

        if str(form.get("action", "save")) == "delete":
            target_path.unlink(missing_ok=True)
            logger.info("Deleted %s cookies file (%s)", platform, target_path.name)
            raise web.HTTPFound(f"{redirect_base}{sep}saved=Deleted+{platform}+cookies")

        raw_bytes = b""
        uploaded = form.get("cookie_file")
        if isinstance(uploaded, web.FileField) and uploaded.filename:
            raw_bytes = uploaded.file.read(512 * 1024 + 1)
        if not raw_bytes:
            pasted = str(form.get("cookie_text", ""))
            raw_bytes = pasted.encode("utf-8", errors="ignore")

        if not raw_bytes.strip():
            raise web.HTTPFound(
                f"{redirect_base}{sep}err=Upload+a+cookies.txt+file+or+paste+cookies+first."
            )
        if len(raw_bytes) > 512 * 1024:
            raise web.HTTPFound(f"{redirect_base}{sep}err=Cookie+file+exceeds+512+KB+limit.")

        try:
            decoded = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise web.HTTPFound(f"{redirect_base}{sep}err=Cookie+file+must+be+UTF-8+text.")

        if not self._is_valid_netscape_cookies(decoded):
            raise web.HTTPFound(
                f"{redirect_base}{sep}err=Invalid+Netscape+cookies.txt+format+(expected+tab-separated+rows)."
            )

        target_path.parent.mkdir(parents=True, exist_ok=True)
        # Never log cookie contents.
        target_path.write_text(decoded.replace("\r\n", "\n"), encoding="utf-8")
        logger.info("Updated %s cookies file (%s, %d bytes)", platform, target_path.name, len(raw_bytes))
        raise web.HTTPFound(f"{redirect_base}{sep}saved=Updated+{platform}+cookies")

    async def handle_admin(self, request: web.Request) -> web.Response:
        session = self._require_admin_session(request, redirect_on_fail=True)
        notice = request.query.get("saved", "")
        error_notice = request.query.get("err", "")
        body = await self._render_admin(session, notice, error_notice)
        return web.Response(text=body, content_type="text/html")

    async def handle_admin_unlock_get(self, request: web.Request) -> web.Response:
        session = self._require_session(request)
        if session is None:
            raise web.HTTPFound("/login")
        if not self._is_admin_locked(request):
            raise web.HTTPFound("/admin")
        csrf = html.escape(session["csrf"], quote=True)
        err = request.query.get("err", "")
        err_html = f'<div class="alert err">{html.escape(err)}</div>' if err else ""
        topbar = self._render_topbar("admin")
        if not self.config.admin_dashboard_password:
            body = (
                topbar
                + '<div class="card" style="max-width:520px;margin:28px auto">'
                + "<h2>Admin Section Disabled</h2>"
                + '<p class="muted"><code>ADMIN_DASHBOARD_PASSWORD</code> is not set. '
                + "Set a strong random passphrase (20+ chars) in <code>.env</code> / Render env vars "
                + "and restart the bot to enable Admin &amp; Troubleshooting.</p></div>"
            )
            return web.Response(
                text=self._page_shell("Veronica Admin Locked", body),
                content_type="text/html",
            )
        body = (
            topbar
            + err_html
            + '<div class="card" style="max-width:460px;margin:28px auto">'
            + "<h2>Admin &amp; Troubleshooting Unlock</h2>"
            + '<p class="muted">Enter the secondary admin passphrase (<code>ADMIN_DASHBOARD_PASSWORD</code>) '
            + "to manage approved servers, cookies, API keys, and upload limits.</p>"
            + '<form method="post" action="/admin/unlock">'
            + f'<input type="hidden" name="csrf_token" value="{csrf}">'
            + '<div class="row"><label>Admin Passphrase</label>'
            + '<input type="password" name="admin_password" required autofocus autocomplete="current-password"></div>'
            + '<button class="btn" type="submit">Unlock Admin Section</button>'
            + "</form></div>"
        )
        return web.Response(
            text=self._page_shell("Veronica Admin Unlock", body),
            content_type="text/html",
        )

    async def handle_admin_unlock_post(self, request: web.Request) -> web.Response:
        session = self._require_session(request)
        if session is None:
            raise web.HTTPUnauthorized(text="Authentication required")
        retry_after = self._check_auth_rate_limit(request)
        if retry_after is not None:
            raise web.HTTPTooManyRequests(
                text=f"Too many failed unlock attempts. Try again in {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )
        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")
        if not self.config.admin_dashboard_password:
            raise web.HTTPForbidden(text="ADMIN_DASHBOARD_PASSWORD is not configured")
        pw = str(form.get("admin_password", ""))
        if not hmac.compare_digest(pw, self.config.admin_dashboard_password):
            self._record_auth_failure(request)
            raise web.HTTPFound("/admin/unlock?err=Invalid+admin+passphrase.")
        self._clear_auth_failures(request)
        resp = web.HTTPFound("/admin")
        self._set_admin_cookie(resp, request)
        raise resp

    async def handle_admin_lock(self, request: web.Request) -> web.Response:
        session = self._require_session(request)
        if session is None:
            raise web.HTTPUnauthorized(text="Authentication required")
        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")
        resp = web.HTTPFound("/")
        resp.del_cookie(ADMIN_COOKIE, path="/")
        raise resp

    async def handle_admin_guilds(self, request: web.Request) -> web.Response:
        session = self._require_admin_session(request)
        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")

        action = str(form.get("action", "")).strip()
        current = set(self.config.allowed_guild_ids)

        if action == "reset":
            env_ids = getattr(self.bot, "env_allowed_guild_ids", self.config.allowed_guild_ids)
            await self.db.set_allowed_guilds_override(None)
            object.__setattr__(self.config, "allowed_guild_ids", frozenset(env_ids))
            logger.info("Reset approved servers to .env baseline: %s", sorted(env_ids))
            raise web.HTTPFound("/admin?saved=Reset+approved+servers+to+.env+defaults")

        raw_gid = str(form.get("guild_id", "")).strip()
        if not raw_gid.isdigit():
            raise web.HTTPFound("/admin?err=Enter+a+valid+numeric+Discord+Server+ID.")
        gid = int(raw_gid)

        if action == "add":
            current.add(gid)
            msg = f"Approved+server+{gid}"
        elif action == "remove":
            current.discard(gid)
            msg = f"Removed+server+{gid}"
        else:
            raise web.HTTPFound("/admin?err=Unknown+action.")

        new_set = frozenset(current)
        await self.db.set_allowed_guilds_override(new_set)
        object.__setattr__(self.config, "allowed_guild_ids", new_set)
        logger.info("Updated approved servers via dashboard: %s", sorted(new_set))
        raise web.HTTPFound(f"/admin?saved={msg}")

    async def handle_admin_settings(self, request: web.Request) -> web.Response:
        session = self._require_admin_session(request)
        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")

        action = str(form.get("action", "save")).strip()
        setting_keys = (
            "max_upload_mb",
            "ig_cooldown_seconds",
            "ai_user_cooldown_seconds",
            "ig_use_embed_fixer",
            "ig_embed_fixer_domain",
        )
        if action == "reset":
            for key in setting_keys:
                await self.db.set_admin_override(key, None)
            env_defaults = getattr(self.bot, "env_admin_defaults", None)
            if isinstance(env_defaults, dict):
                for key in setting_keys:
                    if key in env_defaults:
                        object.__setattr__(self.config, key, env_defaults[key])
            raise web.HTTPFound("/admin?saved=Reset+upload%2C+cooldown+%26+media+settings+to+.env+defaults")

        raw_mb = str(form.get("max_upload_mb", "")).strip()
        try:
            mb_val = float(raw_mb)
        except ValueError:
            raise web.HTTPFound("/admin?err=Upload+cap+must+be+a+number+(e.g.+20).")
        if mb_val < 0.5 or mb_val > 500.0:
            raise web.HTTPFound("/admin?err=Upload+cap+must+be+between+0.5+and+500+MB.")

        raw_social_cd = str(form.get("ig_cooldown_seconds", "")).strip()
        if raw_social_cd:
            try:
                social_cd = float(raw_social_cd)
            except ValueError:
                raise web.HTTPFound("/admin?err=Social+cooldown+must+be+a+number+(seconds).")
            if social_cd < 0.0 or social_cd > 3600.0:
                raise web.HTTPFound("/admin?err=Social+cooldown+must+be+between+0+and+3600+seconds.")
        else:
            social_cd = self.config.ig_cooldown_seconds

        raw_ai_cd = str(form.get("ai_user_cooldown_seconds", "")).strip()
        if raw_ai_cd:
            try:
                ai_cd = float(raw_ai_cd)
            except ValueError:
                raise web.HTTPFound("/admin?err=AI+cooldown+must+be+a+number+(seconds).")
            if ai_cd < 0.0 or ai_cd > 3600.0:
                raise web.HTTPFound("/admin?err=AI+cooldown+must+be+between+0+and+3600+seconds.")
        else:
            ai_cd = self.config.ai_user_cooldown_seconds

        use_fixer = form.get("ig_use_embed_fixer") in {"on", "1", "true", "yes"}
        domain = str(form.get("ig_embed_fixer_domain", "")).strip() or "www.ddinstagram.com"
        if any(ch in domain for ch in ("/", " ", "\n", "\r")):
            raise web.HTTPFound("/admin?err=Enter+a+hostname+only+for+IG+Embed+Fixer+(e.g.+www.ddinstagram.com).")

        await self.db.set_admin_override("max_upload_mb", str(mb_val))
        await self.db.set_admin_override("ig_cooldown_seconds", str(social_cd))
        await self.db.set_admin_override("ai_user_cooldown_seconds", str(ai_cd))
        await self.db.set_admin_override("ig_use_embed_fixer", "1" if use_fixer else "0")
        await self.db.set_admin_override("ig_embed_fixer_domain", domain)
        object.__setattr__(self.config, "max_upload_mb", mb_val)
        object.__setattr__(self.config, "ig_cooldown_seconds", social_cd)
        object.__setattr__(self.config, "ai_user_cooldown_seconds", ai_cd)
        object.__setattr__(self.config, "ig_use_embed_fixer", use_fixer)
        object.__setattr__(self.config, "ig_embed_fixer_domain", domain)
        logger.info(
            "Updated media/cooldown settings via dashboard: max_upload_mb=%.1f social_cd=%.1fs ai_cd=%.1fs fixer=%s",
            mb_val,
            social_cd,
            ai_cd,
            use_fixer,
        )
        raise web.HTTPFound("/admin?saved=Saved+upload%2C+cooldown+%26+media+settings")

    async def handle_admin_api_keys(self, request: web.Request) -> web.Response:
        session = self._require_admin_session(request)
        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")

        action = str(form.get("action", "save")).strip()
        if action == "reset":
            for key in ("groq_api_key", "gemini_api_key", "groq_model", "gemini_model"):
                await self.db.set_admin_override(key, None)
            env_defaults = getattr(self.bot, "env_admin_defaults", None)
            if isinstance(env_defaults, dict):
                for key in ("groq_api_key", "gemini_api_key", "groq_model", "gemini_model"):
                    if key in env_defaults:
                        object.__setattr__(self.config, key, env_defaults[key])
            raise web.HTTPFound("/admin?saved=Reset+API+keys+%26+models+to+.env+defaults")

        groq_key = str(form.get("groq_api_key", "")).strip()
        gemini_key = str(form.get("gemini_api_key", "")).strip()
        groq_model = str(form.get("groq_model", "")).strip()
        gemini_model = str(form.get("gemini_model", "")).strip()

        if groq_key:
            await self.db.set_admin_override("groq_api_key", groq_key)
            object.__setattr__(self.config, "groq_api_key", groq_key)
        if gemini_key:
            await self.db.set_admin_override("gemini_api_key", gemini_key)
            object.__setattr__(self.config, "gemini_api_key", gemini_key)
        if groq_model:
            await self.db.set_admin_override("groq_model", groq_model)
            object.__setattr__(self.config, "groq_model", groq_model)
        if gemini_model:
            await self.db.set_admin_override("gemini_model", gemini_model)
            object.__setattr__(self.config, "gemini_model", gemini_model)

        logger.info("Updated AI provider keys/models via dashboard (keys redacted)")
        raise web.HTTPFound("/admin?saved=Saved+AI+provider+keys+%26+models")

    async def handle_admin_reset_cooldowns(self, request: web.Request) -> web.Response:
        session = self._require_admin_session(request)
        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")

        ai_client = getattr(self.bot, "ai_client", None)
        if ai_client is not None:
            ai_client._provider_cooldown_until.clear()
            ai_client._global_request_times.clear()
            ai_client._user_last_reply.clear()
        raise web.HTTPFound("/admin?saved=Cleared+all+AI+provider+and+user+cooldowns")

    async def handle_admin_test_ai(self, request: web.Request) -> web.Response:
        session = self._require_admin_session(request)
        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")

        ai_client = getattr(self.bot, "ai_client", None)
        if ai_client is None:
            raise web.HTTPFound("/admin?err=AI+client+is+not+initialized.")

        providers = ai_client.providers()
        if not providers:
            raise web.HTTPFound("/admin?err=No+AI+API+keys+configured+in+.env.")

        sess = await ai_client._get_session()
        test_msgs = [{"role": "user", "content": "Reply with just: ok"}]
        reports: list[str] = []
        for prov in providers:
            t0 = time.monotonic()
            res = await ai_client._chat_caller(sess, prov, test_msgs, 16, 10.0)
            ms = int((time.monotonic() - t0) * 1000)
            if res.ok:
                reports.append(f"{prov.name} ({prov.model}): OK in {ms}ms")
            else:
                detail = f" - {res.error_detail}" if res.error_detail else ""
                reports.append(f"{prov.name} ({prov.model}): FAIL status={res.status_code} {res.reason}{detail}")
        summary = " | ".join(reports)
        raise web.HTTPFound(f"/admin?saved={quote_plus(summary)}")

    async def handle_admin_sync_commands(self, request: web.Request) -> web.Response:
        session = self._require_admin_session(request)
        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")

        tree = getattr(self.bot, "tree", None)
        if tree is None:
            raise web.HTTPFound("/admin?err=Command+tree+is+not+available.")
        try:
            synced = await tree.sync()
        except Exception as exc:
            raise web.HTTPFound(f"/admin?err={quote_plus(f'Slash sync failed: {exc}')}")
        raise web.HTTPFound(f"/admin?saved=Synced+{len(synced)}+slash+command(s)")

    async def handle_save_embed(self, request: web.Request) -> web.Response:
        session = self._require_session(request)
        if session is None:
            raise web.HTTPUnauthorized(text="Authentication required")

        gid_raw = request.match_info["guild_id"]
        tkey = request.match_info["template_key"]
        if not gid_raw.isdigit() or not is_allowed_guild(int(gid_raw), self.config.allowed_guild_ids):
            raise web.HTTPForbidden(text="Guild not allowed")
        if tkey not in EMBED_TEMPLATE_KEYS:
            raise web.HTTPBadRequest(text="Unknown embed template")
        guild_id = int(gid_raw)

        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")

        if str(form.get("action", "save")) == "reset":
            await self.db.delete_embed_template(guild_id, tkey)
            raise web.HTTPFound(
                f"/?guild_id={guild_id}&tpl={tkey}&saved=Reset+{quote_plus(tkey)}+embed+to+default"
            )

        raw_color = str(form.get("color_hex", "")).strip()
        if not re.fullmatch(r"#?[0-9a-fA-F]{6}", raw_color):
            raw_color = DEFAULT_EMBED_TEMPLATES[tkey].color_hex
        elif not raw_color.startswith("#"):
            raw_color = "#" + raw_color

        tpl = EmbedTemplate(
            template_key=tkey,
            color_hex=raw_color.upper(),
            author_template=str(form.get("author_template", ""))[:256],
            title_template=str(form.get("title_template", ""))[:256],
            description_template=str(form.get("description_template", ""))[:4000],
            footer_template=str(form.get("footer_template", ""))[:2048],
            show_author_avatar=("show_author_avatar" in form),
            show_thumbnail=("show_thumbnail" in form),
            show_timestamp=("show_timestamp" in form),
            inline_fields=("inline_fields" in form),
        )
        await self.db.set_embed_template(guild_id, tpl)
        raise web.HTTPFound(
            f"/?guild_id={guild_id}&tpl={tkey}&saved=Saved+{quote_plus(tkey)}+embed+design"
        )

    async def handle_test_embed(self, request: web.Request) -> web.Response:
        session = self._require_session(request)
        if session is None:
            raise web.HTTPUnauthorized(text="Authentication required")

        gid_raw = request.match_info["guild_id"]
        tkey = request.match_info["template_key"]
        if not gid_raw.isdigit() or not is_allowed_guild(int(gid_raw), self.config.allowed_guild_ids):
            raise web.HTTPForbidden(text="Guild not allowed")
        if tkey not in EMBED_TEMPLATE_KEYS:
            raise web.HTTPBadRequest(text="Unknown embed template")
        guild_id = int(gid_raw)

        form = await request.post()
        if not self._verify_csrf(session, str(form.get("csrf_token", ""))):
            raise web.HTTPForbidden(text="Invalid CSRF token")

        guild = next((g for g in self._allowed_guilds() if g.id == guild_id), None)
        if guild is None or self.moderation is None:
            raise web.HTTPFound(
                f"/?guild_id={guild_id}&tpl={tkey}&err=Bot+is+not+connected+to+that+server+yet."
            )

        _, _, log_type = EMBED_DESIGNER_META[tkey]
        channel, _ = await self.moderation._resolve_log_channel(guild, log_type)
        if channel is None:
            raise web.HTTPFound(
                f"/?guild_id={guild_id}&tpl={tkey}&err=No+{quote_plus(log_type)}+channel+configured+yet."
            )

        tpl = (await self.db.get_embed_template(guild_id, tkey)) or DEFAULT_EMBED_TEMPLATES[tkey]
        sample_ctx = {
            "server": guild.name,
            "server_id": str(guild.id),
            "mention": "@Friend",
            "user": "friend#0001",
            "user_id": "123456789012345678",
            "moderator": "admin#0001",
            "mod_mention": "@Admin",
            "mod_id": "987654321098765432",
            "target": "@Friend",
            "action": "Timeout",
            "reason": "Test preview from dashboard",
            "details": "Duration: 10 min",
            "channel": f"<#{channel.id}>",
            "channel_id": str(channel.id),
            "content": "Sample deleted message text",
            "before": "Sample before text",
            "after": "Sample after text",
            "jump_url": "https://discord.com",
            "msg_id": "111222333444555666",
            "member_count": str(getattr(guild, "member_count", 42) or 42),
        }
        bot_avatar = None
        bot_user = getattr(self.bot, "user", None)
        if bot_user is not None and getattr(bot_user, "display_avatar", None) is not None:
            bot_avatar = bot_user.display_avatar.url
        sample_fields = [
            ("Target", "@Friend", True),
            ("Reason", "Test preview from dashboard", True),
        ]
        embed = build_embed_from_template(
            tpl,
            sample_ctx,
            author_icon_url=bot_avatar,
            thumbnail_url=bot_avatar,
            fields=sample_fields if tkey in {"kick", "admin", "deleted", "edited", "serverinfo"} else None,
        )
        try:
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            raise web.HTTPFound(
                f"/?guild_id={guild_id}&tpl={tkey}&err={quote_plus(f'Discord error: {exc}')}"
            )
        raise web.HTTPFound(
            f"/?guild_id={guild_id}&tpl={tkey}&saved=Sent+test+{quote_plus(tkey)}+embed+to+%23{quote_plus(getattr(channel, 'name', 'channel'))}"
        )

    def _page_shell(self, title: str, content: str) -> str:
        return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{
    --bg: #18191c; --card: #24262b; --border: #363942;
    --text: #f2f3f5; --muted: #a1a7b3; --accent: #5865f2;
    --accent-hover: #4752c4; --ok: #23a55a; --warn: #f0b232; --bad: #da373c;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.5; }}
  .wrap {{ max-width: 960px; margin: 0 auto; padding: 24px 16px 48px; }}
  .topbar {{ display: flex; flex-wrap: wrap; gap: 12px; align-items: center;
    justify-content: space-between; margin-bottom: 20px; }}
  .card {{ background: var(--card); border: 1px solid var(--border);
    border-radius: 10px; padding: 18px 20px; margin-bottom: 18px; }}
  h1, h2, h3 {{ margin: 0 0 10px; }}
  h1 {{ font-size: 1.4rem; }}
  h2 {{ font-size: 1.1rem; }}
  .muted {{ color: var(--muted); font-size: 0.9rem; }}
  .tabs {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }}
  .tab {{ padding: 8px 14px; border-radius: 8px; text-decoration: none;
    color: var(--text); background: var(--card); border: 1px solid var(--border); }}
  .tab.active {{ background: var(--accent); border-color: var(--accent); font-weight: 600; }}
  label {{ display: block; font-weight: 600; margin-bottom: 4px; }}
  select, input[type=password], input[type=text], textarea {{
    width: 100%; padding: 9px 10px; border-radius: 7px; border: 1px solid var(--border);
    background: #141518; color: var(--text); font-size: 0.95rem; font-family: inherit;
  }}
  textarea {{ min-height: 76px; resize: vertical; }}
  .color-row {{ display: flex; gap: 10px; align-items: center; }}
  input[type=color] {{ width: 48px; height: 38px; padding: 2px; border: 1px solid var(--border);
    border-radius: 7px; background: #141518; cursor: pointer; }}
  .designer-grid {{ display: grid; grid-template-columns: 1.15fr 0.85fr; gap: 18px; align-items: start; }}
  @media (max-width: 780px) {{ .designer-grid {{ grid-template-columns: 1fr; }} }}
  .dc-preview {{ background: #2b2d31; border-left: 4px solid #8B5CF6; border-radius: 6px;
    padding: 12px 14px; font-size: 0.92rem; }}
  .dc-author {{ font-size: 0.84rem; font-weight: 600; margin-bottom: 6px; display: flex; align-items: center; gap: 8px; }}
  .dc-dot {{ width: 20px; height: 20px; border-radius: 50%; background: #5865f2; display: inline-block; }}
  .dc-title {{ font-weight: 700; font-size: 1rem; margin-bottom: 6px; color: #fff; }}
  .dc-desc {{ color: #dbdee1; white-space: pre-wrap; margin-bottom: 8px; }}
  .dc-fields {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 8px; }}
  .dc-fields.stacked {{ grid-template-columns: 1fr; }}
  .dc-field-name {{ font-size: 0.78rem; font-weight: 700; color: #f2f3f5; }}
  .dc-field-val {{ font-size: 0.85rem; color: #dbdee1; }}
  .dc-footer {{ font-size: 0.75rem; color: #949ba4; margin-top: 6px; }}
  .chips {{ display: flex; flex-wrap: wrap; gap: 6px; margin: 6px 0 12px; }}
  .chip {{ padding: 2px 8px; border-radius: 6px; background: #141518; border: 1px solid var(--border);
    color: #c9cdd6; font-size: 0.78rem; cursor: pointer; font-family: monospace; }}
  .chip:hover {{ border-color: var(--accent); color: #fff; }}
  .row {{ margin-bottom: 14px; }}
  .btn {{ display: inline-block; padding: 9px 16px; border: 0; border-radius: 7px;
    background: var(--accent); color: #fff; font-weight: 600; cursor: pointer;
    text-decoration: none; font-size: 0.92rem; }}
  .btn:hover {{ background: var(--accent-hover); }}
  .btn.secondary {{ background: #383b44; }}
  .btn.danger {{ background: var(--bad); padding: 5px 10px; font-size: 0.82rem; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px;
    font-size: 0.78rem; font-weight: 600; background: #32353f; color: var(--muted); }}
  .badge.ok {{ background: rgba(35,165,90,.2); color: #6ee7a0; }}
  .badge.warn {{ background: rgba(240,178,50,.2); color: #f6cf73; }}
  .alert {{ padding: 10px 14px; border-radius: 8px; margin-bottom: 14px;
    background: rgba(35,165,90,.18); border: 1px solid var(--ok); }}
  .alert.err {{ background: rgba(218,55,60,.18); border-color: var(--bad); }}
  .checks {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(190px, 1fr)); gap: 6px; }}
  .check-item {{ display: flex; align-items: center; gap: 6px; font-weight: 400; margin: 0; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; }}
  th, td {{ text-align: left; padding: 8px; border-bottom: 1px solid var(--border); vertical-align: top; }}
</style>
</head>
<body><div class="wrap">{content}</div></body>
</html>"""

    def _render_login(self, error: str) -> str:
        err_html = f'<div class="alert err">{html.escape(error)}</div>' if error else ""
        if not self.auth_configured:
            body = (
                f'<div class="card" style="max-width:460px;margin:40px auto">'
                f"<h1>Veronica Dashboard</h1>{err_html}"
                f'<p class="muted">Dashboard authentication is not configured yet. '
                f"Set <code>DASHBOARD_PASSWORD</code> (or Discord OAuth2 credentials) in "
                f"<code>.env</code> or Render Environment Variables and restart the bot.</p>"
                f"</div>"
            )
            return self._page_shell("Veronica Dashboard — Setup Required", body)

        pw_form = ""
        if self.config.dashboard_password:
            pw_form = (
                '<form method="post" action="/login">'
                '<div class="row"><label for="password">Admin Passphrase</label>'
                '<input id="password" type="password" name="password" required autofocus></div>'
                '<button class="btn" type="submit">Sign In</button></form>'
            )
        oauth_btn = ""
        if self.oauth_enabled:
            oauth_btn = (
                '<div style="margin-top:12px">'
                '<a class="btn secondary" href="/auth/discord">Sign in with Discord</a></div>'
            )

        body = (
            f'<div class="card" style="max-width:440px;margin:40px auto">'
            f"<h1>Veronica Dashboard</h1>"
            f'<p class="muted">Sign in to manage server log channels, AI settings, and warnings.</p>'
            f"{err_html}{pw_form}{oauth_btn}</div>"
        )
        return self._page_shell("Veronica Dashboard — Sign In", body)

    def _render_topbar(self, active: str) -> str:
        bot_user = getattr(self.bot, "user", None)
        bot_status = (
            f'<span class="badge ok">Online: {html.escape(str(bot_user))}</span>'
            if bot_user
            else '<span class="badge warn">Connecting to Discord...</span>'
        )
        groq_badge = (
            '<span class="badge ok">Groq configured</span>'
            if self.config.groq_api_key
            else '<span class="badge">Groq key unset</span>'
        )
        gemini_badge = (
            '<span class="badge ok">Gemini configured</span>'
            if self.config.gemini_api_key
            else '<span class="badge">Gemini key unset</span>'
        )
        srv_cls = "tab active" if active == "servers" else "tab"
        adm_cls = "tab active" if active == "admin" else "tab"
        return (
            f'<div class="topbar"><div><h1>Veronica Control Panel</h1>'
            f'<div style="display:flex;gap:8px;flex-wrap:wrap">{bot_status} {groq_badge} {gemini_badge}</div></div>'
            f'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
            f'<a class="{srv_cls}" href="/">Servers</a>'
            f'<a class="{adm_cls}" href="/admin">Admin &amp; Troubleshooting</a>'
            f'<form method="post" action="/logout" style="margin:0"><button class="btn secondary" type="submit">Sign Out</button></form>'
            f"</div></div>"
        )

    def _render_cookies_card(self, csrf: str, *, next_page: str = "admin", guild_id: int | None = None) -> str:
        cookie_sections = []
        for plat, label in (("instagram", "Instagram"), ("reddit", "Reddit")):
            cpath = self._cookie_target_path(plat)
            if cpath.is_file():
                st = cpath.stat()
                mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime(
                    "%Y-%m-%d %H:%M UTC"
                )
                status_badge = (
                    f'<span class="badge ok">Active ({html.escape(cpath.name)}, '
                    f"{st.st_size} B, {mtime})</span>"
                )
            else:
                status_badge = (
                    f'<span class="badge">Not set ({html.escape(cpath.name)})</span>'
                )
            gid_input = f'<input type="hidden" name="guild_id" value="{guild_id}">' if guild_id else ""
            cookie_sections.append(
                f'<div class="row" style="padding-top:10px;border-top:1px solid var(--border)">'
                f'<label>{label} Spare-Account Cookies {status_badge}</label>'
                f'<form method="post" action="/cookies/{plat}" enctype="multipart/form-data">'
                f'<input type="hidden" name="csrf_token" value="{csrf}">'
                f'<input type="hidden" name="next" value="{next_page}">'
                f"{gid_input}"
                f'<div class="row"><input type="file" name="cookie_file" accept=".txt,text/plain"></div>'
                f'<div class="row"><textarea name="cookie_text" placeholder="Or paste Netscape cookies.txt contents here (never displayed after saving)"></textarea></div>'
                f'<div style="display:flex;gap:8px;flex-wrap:wrap">'
                f'<button class="btn" type="submit" name="action" value="save">Save {label} Cookies</button>'
                f'<button class="btn danger" type="submit" name="action" value="delete">Delete {label} Cookies</button>'
                f"</div></form></div>"
            )
        return (
            '<div class="card"><h2>Spare-Account Cookies (Instagram &amp; Reddit)</h2>'
            '<p class="muted">Upload or paste Netscape-format <code>cookies.txt</code> exported from '
            "<strong>spare/throwaway accounts only</strong>. Contents are never shown again after saving.</p>"
            f'{"".join(cookie_sections)}</div>'
        )

    async def _render_admin(
        self,
        session: dict[str, Any],
        notice: str,
        error_notice: str = "",
    ) -> str:
        csrf = html.escape(session["csrf"], quote=True)
        topbar = self._render_topbar("admin")
        notice_html = f'<div class="alert">{html.escape(notice)}</div>' if notice else ""
        if error_notice:
            notice_html += f'<div class="alert err">{html.escape(error_notice)}</div>'
        if self.config.admin_dashboard_password:
            notice_html += (
                f'<div style="display:flex;justify-content:flex-end;margin-bottom:12px">'
                f'<form method="post" action="/admin/lock" style="margin:0">'
                f'<input type="hidden" name="csrf_token" value="{csrf}">'
                f'<button class="btn secondary" type="submit">Lock Admin Section</button>'
                f"</form></div>"
            )
        else:
            notice_html += (
                '<div class="alert err"><strong>Tip:</strong> Set <code>ADMIN_DASHBOARD_PASSWORD</code> '
                "in <code>.env</code> / Render env vars to require a secondary passphrase for this section.</div>"
            )

        # 1) Approved Servers card
        connected_by_id = {g.id: g for g in getattr(self.bot, "guilds", [])}
        approved_rows = []
        for gid in sorted(self.config.allowed_guild_ids):
            g_obj = connected_by_id.get(gid)
            g_name = html.escape(g_obj.name) if g_obj else "Not currently connected"
            badge = '<span class="badge ok">Connected</span>' if g_obj else '<span class="badge warn">Offline / Not invited</span>'
            approved_rows.append(
                f"<tr><td><code>{gid}</code></td><td>{g_name} {badge}</td>"
                f'<td><form method="post" action="/admin/guilds" style="margin:0">'
                f'<input type="hidden" name="csrf_token" value="{csrf}">'
                f'<input type="hidden" name="guild_id" value="{gid}">'
                f'<button class="btn danger" type="submit" name="action" value="remove">Remove</button>'
                f"</form></td></tr>"
            )
        approved_table = (
            "<table><thead><tr><th>Server ID</th><th>Name / Status</th><th>Action</th></tr></thead>"
            f"<tbody>{''.join(approved_rows)}</tbody></table>"
            if approved_rows
            else '<p class="muted">No approved servers configured.</p>'
        )

        unlisted = [
            g for g in getattr(self.bot, "guilds", [])
            if not is_allowed_guild(g.id, self.config.allowed_guild_ids)
        ]
        unlisted_rows = []
        for g in unlisted:
            unlisted_rows.append(
                f'<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:6px 0">'
                f'<span>{html.escape(g.name)} (<code>{g.id}</code>)</span>'
                f'<form method="post" action="/admin/guilds" style="margin:0">'
                f'<input type="hidden" name="csrf_token" value="{csrf}">'
                f'<input type="hidden" name="guild_id" value="{g.id}">'
                f'<button class="btn" type="submit" name="action" value="add">Approve</button>'
                f"</form></div>"
            )
        unlisted_block = (
            '<div class="row" style="margin-top:12px"><label>Connected Unlisted Servers</label>'
            + "".join(unlisted_rows)
            + "</div>"
            if unlisted_rows
            else ""
        )

        guilds_card = (
            f'<div class="card"><h2>Approved Servers (<code>ALLOWED_GUILD_IDS</code>)</h2>'
            f'<p class="muted">Changes apply immediately and persist in SQLite. Use Reset to revert to <code>.env</code>.</p>'
            f"{approved_table}{unlisted_block}"
            f'<form method="post" action="/admin/guilds" style="margin-top:14px;display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
            f'<input type="hidden" name="csrf_token" value="{csrf}">'
            f'<input type="text" name="guild_id" placeholder="Enter Discord Server ID" style="max-width:260px">'
            f'<button class="btn" type="submit" name="action" value="add">Add Server ID</button>'
            f'<button class="btn secondary" type="submit" name="action" value="reset">Reset to .env</button>'
            f"</form></div>"
        )

        # 2) Cookies card
        cookies_card = self._render_cookies_card(csrf, next_page="admin")

        # 3) AI Providers & Troubleshooting card
        ai_client = getattr(self.bot, "ai_client", None)
        ai_rows = []
        for name, base_url, model, has_key in (
            ("groq", self.config.groq_base_url, self.config.groq_model, bool(self.config.groq_api_key)),
            ("gemini", self.config.gemini_base_url, self.config.gemini_model, bool(self.config.gemini_api_key)),
        ):
            key_badge = '<span class="badge ok">Key set</span>' if has_key else '<span class="badge warn">Key missing</span>'
            cd_txt = "Ready"
            if ai_client is not None:
                until = ai_client._provider_cooldown_until.get(name, 0.0)
                rem = max(0, int(until - ai_client._time_fn()))
                if rem > 0:
                    cd_txt = f"Cooldown ({rem}s left)"
            ai_rows.append(
                f"<tr><td><strong>{name.title()}</strong></td>"
                f"<td><code>{html.escape(model)}</code><br><span class=\"muted\">{html.escape(base_url)}</span></td>"
                f"<td>{key_badge}</td><td>{cd_txt}</td></tr>"
            )
        ai_diag_card = (
            f'<div class="card"><h2>AI Providers, Keys &amp; Failover</h2>'
            f"<table><thead><tr><th>Provider</th><th>Model / Endpoint</th><th>Key</th><th>State</th></tr></thead>"
            f"<tbody>{''.join(ai_rows)}</tbody></table>"
            f'<div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:12px">'
            f'<form method="post" action="/admin/ai/test"><input type="hidden" name="csrf_token" value="{csrf}">'
            f'<button class="btn" type="submit">Test AI Providers</button></form>'
            f'<form method="post" action="/admin/ai/reset-cooldowns"><input type="hidden" name="csrf_token" value="{csrf}">'
            f'<button class="btn secondary" type="submit">Reset AI Cooldowns</button></form>'
            f"</div>"
            f'<hr style="border:none;border-top:1px solid var(--border);margin:16px 0">'
            f'<form method="post" action="/admin/api-keys">'
            f'<input type="hidden" name="csrf_token" value="{csrf}">'
            f'<div class="row"><label>Groq API Key (never displayed after saving)</label>'
            f'<input type="password" name="groq_api_key" autocomplete="new-password" '
            f'placeholder="Leave blank to keep current Groq key"></div>'
            f'<div class="row"><label>Groq Model</label>'
            f'<input type="text" name="groq_model" value="{html.escape(self.config.groq_model, quote=True)}"></div>'
            f'<div class="row"><label>Gemini API Key (never displayed after saving)</label>'
            f'<input type="password" name="gemini_api_key" autocomplete="new-password" '
            f'placeholder="Leave blank to keep current Gemini key"></div>'
            f'<div class="row"><label>Gemini Model</label>'
            f'<input type="text" name="gemini_model" value="{html.escape(self.config.gemini_model, quote=True)}"></div>'
            f'<div style="display:flex;gap:8px;flex-wrap:wrap">'
            f'<button class="btn" type="submit" name="action" value="save">Save Keys &amp; Models</button>'
            f'<button class="btn secondary" type="submit" name="action" value="reset">Reset to .env</button>'
            f"</div></form></div>"
        )

        # 3b) Upload Cap, Cooldowns & Media Settings card
        fixer_checked = "checked" if self.config.ig_use_embed_fixer else ""
        media_settings_card = (
            f'<div class="card"><h2>Upload Cap, Cooldowns &amp; Media Settings</h2>'
            f'<p class="muted">Changes apply immediately and persist in SQLite. Discord\'s default unboosted bot upload limit is 20 MB.</p>'
            f'<form method="post" action="/admin/settings">'
            f'<input type="hidden" name="csrf_token" value="{csrf}">'
            f'<div class="row"><label>Upload Cap (MB)</label>'
            f'<input type="number" name="max_upload_mb" step="0.5" min="0.5" max="500" '
            f'value="{self.config.max_upload_mb}"></div>'
            f'<div class="row"><label>Instagram &amp; Reddit Link Cooldown per User (seconds)</label>'
            f'<input type="number" name="ig_cooldown_seconds" step="1" min="0" max="3600" '
            f'value="{self.config.ig_cooldown_seconds}"></div>'
            f'<div class="row"><label>Veronica AI Reply Cooldown per User (seconds)</label>'
            f'<input type="number" name="ai_user_cooldown_seconds" step="1" min="0" max="3600" '
            f'value="{self.config.ai_user_cooldown_seconds}"></div>'
            f'<div class="row"><label style="display:flex;align-items:center;gap:8px">'
            f'<input type="checkbox" name="ig_use_embed_fixer" value="1" {fixer_checked} style="width:auto"> '
            f"Use Instagram Embed Fixer before yt-dlp</label></div>"
            f'<div class="row"><label>IG Embed Fixer Host</label>'
            f'<input type="text" name="ig_embed_fixer_domain" '
            f'value="{html.escape(self.config.ig_embed_fixer_domain, quote=True)}"></div>'
            f'<div style="display:flex;gap:8px;flex-wrap:wrap">'
            f'<button class="btn" type="submit" name="action" value="save">Save Settings</button>'
            f'<button class="btn secondary" type="submit" name="action" value="reset">Reset to .env</button>'
            f"</div></form></div>"
        )

        # 4) System & Media Technical Diagnostics card
        latency_raw = getattr(self.bot, "latency", None)
        latency_str = f"{int(latency_raw * 1000)} ms" if isinstance(latency_raw, (int, float)) and latency_raw >= 0 else "N/A"
        started = getattr(self.bot, "started_at", None)
        uptime_str = f"{int(time.monotonic() - started)} s" if isinstance(started, (int, float)) else "N/A"
        try:
            import yt_dlp
            ytdlp_ver = yt_dlp.version.__version__
        except Exception:
            ytdlp_ver = "Not installed"
        ffmpeg_ok = "Found" if shutil.which("ffmpeg") else "Missing"
        ffprobe_ok = "Found" if shutil.which("ffprobe") else "Missing"
        db_file = Path(self.config.db_path)
        db_size = f"{db_file.stat().st_size} bytes" if db_file.is_file() else self.config.db_path

        tech_card = (
            f'<div class="card"><h2>Technical Diagnostics</h2>'
            f"<table><tbody>"
            f"<tr><th>Discord Gateway Latency</th><td>{latency_str}</td><th>Uptime</th><td>{uptime_str}</td></tr>"
            f"<tr><th>yt-dlp</th><td>{html.escape(ytdlp_ver)}</td><th>ffmpeg / ffprobe</th><td>{ffmpeg_ok} / {ffprobe_ok}</td></tr>"
            f"<tr><th>Upload Cap</th><td>{self.config.max_upload_mb} MB</td><th>IG Embed Fixer</th><td>{'ON' if self.config.ig_use_embed_fixer else 'OFF'} ({html.escape(self.config.ig_embed_fixer_domain)})</td></tr>"
            f"<tr><th>SQLite DB</th><td><code>{html.escape(self.config.db_path)}</code> ({db_size})</td><th>Admin User IDs</th><td>{len(self.config.admin_user_ids)} configured</td></tr>"
            f"</tbody></table>"
            f'<form method="post" action="/admin/sync-commands" style="margin-top:12px">'
            f'<input type="hidden" name="csrf_token" value="{csrf}">'
            f'<button class="btn secondary" type="submit">Sync Slash Commands</button></form>'
            f"</div>"
        )

        # 5) Recent Bot Logs card
        log_lines = list(getattr(self.bot, "log_buffer", []))
        logs_text = html.escape("\n".join(log_lines[-120:])) if log_lines else "No logs recorded yet."
        logs_card = (
            f'<div class="card"><div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">'
            f'<h2 style="margin:0">Recent Bot Logs</h2>'
            f'<a class="tab" href="/admin">&#8635; Refresh Logs</a></div>'
            f'<pre style="margin:0;padding:12px;background:#141518;border:1px solid var(--border);border-radius:7px;'
            f'max-height:360px;overflow:auto;font-size:0.8rem;line-height:1.4;white-space:pre-wrap">{logs_text}</pre>'
            f"</div>"
        )

        return self._page_shell(
            "Veronica Admin & Troubleshooting",
            topbar
            + notice_html
            + guilds_card
            + cookies_card
            + ai_diag_card
            + media_settings_card
            + tech_card
            + logs_card,
        )

    async def _render_dashboard(
        self,
        session: dict[str, Any],
        guilds: list[Any],
        selected_guild: Any | None,
        notice: str,
        error_notice: str = "",
        selected_tpl: str = "welcome",
    ) -> str:
        csrf = html.escape(session["csrf"], quote=True)
        topbar = self._render_topbar("servers")
        notice_html = f'<div class="alert">{html.escape(notice)}</div>' if notice else ""
        if error_notice:
            notice_html += f'<div class="alert err">{html.escape(error_notice)}</div>'

        all_connected = list(getattr(self.bot, "guilds", []))
        unlisted_guilds = [
            g for g in all_connected if not is_allowed_guild(g.id, self.config.allowed_guild_ids)
        ]
        unlisted_html = ""
        if unlisted_guilds:
            items = ", ".join(
                f"{html.escape(g.name)} (<code>{g.id}</code>)" for g in unlisted_guilds
            )
            unlisted_html = (
                '<div class="card" style="border-color:var(--warn)">'
                "<strong>Connected servers not in <code>ALLOWED_GUILD_IDS</code> (ignored):</strong> "
                f'<span class="muted">{items}. Add the Server ID to <code>ALLOWED_GUILD_IDS</code> '
                "in <code>.env</code> (or Render Env Vars) and restart the bot, then refresh this page.</span>"
                "</div>"
            )

        if not guilds:
            return self._page_shell(
                "Veronica Dashboard",
                topbar
                + notice_html
                + unlisted_html
                + '<div class="card"><h2>No Allowed Servers Connected</h2>'
                '<p class="muted">Ensure <code>ALLOWED_GUILD_IDS</code> contains your server IDs '
                "and the bot has been invited to them, then <a href=\"/\" style=\"color:#fff\">refresh</a>.</p></div>",
            )

        tabs = ['<div class="tabs">']
        for g in guilds:
            cls = "tab active" if selected_guild and g.id == selected_guild.id else "tab"
            tabs.append(
                f'<a class="{cls}" href="/?guild_id={g.id}">{html.escape(g.name)}</a>'
            )
        cur_gid = selected_guild.id if selected_guild else guilds[0].id
        tabs.append(
            f'<a class="tab" href="/?guild_id={cur_gid}&tpl={selected_tpl}" title="Reload connected servers">&#8635; Refresh</a>'
        )
        tabs.append("</div>")

        assert selected_guild is not None
        gid = selected_guild.id
        channels = list(getattr(selected_guild, "text_channels", []))
        threads = list(getattr(selected_guild, "threads", []))
        all_targets = [(ch.id, f"#{ch.name}") for ch in channels] + [
            (th.id, f"Thread: {th.name}") for th in threads
        ]

        db_logs = await self.db.get_all_log_channels(gid)
        env_notes: list[str] = []
        log_rows: list[str] = []
        for ltype in LOG_TYPES:
            title, desc = LOG_LABELS[ltype]
            db_val = db_logs.get(ltype)
            env_ids, env_map = self.config.env_log_channels(ltype)
            env_val = env_map.get(gid) or next(
                (cid for cid in env_ids if selected_guild.get_channel_or_thread(cid) is not None),
                None,
            )

            default_label = "Use .env / disabled"
            if env_val:
                ch_obj = selected_guild.get_channel_or_thread(env_val)
                ch_name = f"#{ch_obj.name}" if ch_obj else str(env_val)
                default_label = f"Use .env default ({ch_name})"
            elif ltype == "welcome" and getattr(selected_guild, "system_channel", None):
                sys_ch = selected_guild.system_channel
                default_label = f"Server System Channel (#{sys_ch.name})"

            options = [f'<option value="">{html.escape(default_label)}</option>']
            for cid, label in all_targets:
                sel = " selected" if db_val == cid else ""
                options.append(f'<option value="{cid}"{sel}>{html.escape(label)}</option>')

            active_cid = db_val or env_val
            perm_badge = ""
            if active_cid and self.moderation is not None and getattr(selected_guild, "me", None) is not None:
                ch_obj = selected_guild.get_channel_or_thread(active_cid)
                if ch_obj is not None:
                    warn = self.moderation._missing_channel_perms_note(
                        selected_guild, ch_obj, ltype
                    )
                    if warn:
                        perm_badge = f' <span class="badge warn">{html.escape(warn)}</span>'
                    else:
                        perm_badge = ' <span class="badge ok">Permissions OK</span>'

            log_rows.append(
                f'<div class="row">'
                f'<label for="log_{ltype}">{html.escape(title)} {perm_badge}</label>'
                f'<div class="muted" style="margin-bottom:6px">{html.escape(desc)}</div>'
                f'<select id="log_{ltype}" name="log_{ltype}">{"".join(options)}</select>'
                f"</div>"
            )

        logs_card = (
            f'<div class="card"><h2>Log &amp; Welcome Channels</h2>'
            f'<p class="muted">Changes save to SQLite and apply immediately without restarting.</p>'
            f'<form method="post" action="/guild/{gid}/logs">'
            f'<input type="hidden" name="csrf_token" value="{csrf}">'
            f'{"".join(log_rows)}'
            f'<button class="btn" type="submit">Save Log Channels</button>'
            f"</form></div>"
        )

        # AI settings card
        guild_ai = await self.db.get_ai_settings(gid)
        reply_sel = "default"
        if guild_ai.reply_to_everyone is True:
            reply_sel = "everyone"
        elif guild_ai.reply_to_everyone is False:
            reply_sel = "admins"

        ch_mode = "default"
        selected_ai_channels: frozenset[int] = frozenset()
        if guild_ai.allowed_channel_ids is not None:
            if len(guild_ai.allowed_channel_ids) == 0:
                ch_mode = "all"
            else:
                ch_mode = "selected"
                selected_ai_channels = guild_ai.allowed_channel_ids

        ch_checks = []
        for ch in channels:
            checked = " checked" if ch.id in selected_ai_channels else ""
            ch_checks.append(
                f'<label class="check-item">'
                f'<input type="checkbox" name="ai_channels" value="{ch.id}"{checked}> '
                f'#{html.escape(ch.name)}</label>'
            )

        ai_card = (
            f'<div class="card"><h2>Veronica AI Settings</h2>'
            f'<form method="post" action="/guild/{gid}/ai">'
            f'<input type="hidden" name="csrf_token" value="{csrf}">'
            f'<div class="row"><label for="reply_to_everyone">Who can trigger Veronica in this server</label>'
            f'<select id="reply_to_everyone" name="reply_to_everyone">'
            f'<option value="default"{" selected" if reply_sel == "default" else ""}>Use .env default ({"Everyone" if self.config.ai_reply_to_everyone else "Admins only"})</option>'
            f'<option value="everyone"{" selected" if reply_sel == "everyone" else ""}>Everyone (@mention or reply)</option>'
            f'<option value="admins"{" selected" if reply_sel == "admins" else ""}>Admins only</option>'
            f'</select></div>'
            f'<div class="row"><label for="channel_mode">Allowed AI channels</label>'
            f'<select id="channel_mode" name="channel_mode">'
            f'<option value="default"{" selected" if ch_mode == "default" else ""}>Use .env default</option>'
            f'<option value="all"{" selected" if ch_mode == "all" else ""}>All channels in this server</option>'
            f'<option value="selected"{" selected" if ch_mode == "selected" else ""}>Only checked channels below</option>'
            f'</select></div>'
            f'<div class="row"><div class="checks">{"".join(ch_checks)}</div></div>'
            f'<button class="btn" type="submit">Save AI Settings</button>'
            f"</form></div>"
        )

        # Embed Designer card
        custom_templates = await self.db.get_all_embed_templates(gid)
        cur_tpl = custom_templates.get(selected_tpl) or DEFAULT_EMBED_TEMPLATES[selected_tpl]
        tpl_tabs = ['<div class="tabs">']
        for key in EMBED_TEMPLATE_KEYS:
            label, _, _ = EMBED_DESIGNER_META[key]
            cls = "tab active" if key == selected_tpl else "tab"
            badge = " *" if key in custom_templates else ""
            tpl_tabs.append(
                f'<a class="{cls}" href="/?guild_id={gid}&tpl={key}">{html.escape(label)}{badge}</a>'
            )
        tpl_tabs.append("</div>")

        _, placeholders, _ = EMBED_DESIGNER_META[selected_tpl]
        chips_html = "".join(
            f'<button class="chip" type="button" onclick="insertToken(\'{html.escape(p)}\')">{html.escape(p)}</button>'
            for p in placeholders
        )
        color_val = html.escape(cur_tpl.color_hex, quote=True)
        author_val = html.escape(cur_tpl.author_template, quote=True)
        title_val = html.escape(cur_tpl.title_template, quote=True)
        desc_val = html.escape(cur_tpl.description_template)
        footer_val = html.escape(cur_tpl.footer_template, quote=True)
        chk_author = " checked" if cur_tpl.show_author_avatar else ""
        chk_thumb = " checked" if cur_tpl.show_thumbnail else ""
        chk_ts = " checked" if cur_tpl.show_timestamp else ""
        chk_inline = " checked" if cur_tpl.inline_fields else ""

        designer_card = f"""
<div class="card" id="embed-designer">
  <h2>Embed Designer</h2>
  <p class="muted">Customize colors, headers, titles, descriptions, footers, and layout for each bot embed (* = customized).</p>
  {"".join(tpl_tabs)}
  <div class="designer-grid">
    <form method="post" action="/guild/{gid}/embeds/{selected_tpl}" id="embed-form">
      <input type="hidden" name="csrf_token" value="{csrf}">
      <div class="row">
        <label for="color_hex">Accent Color</label>
        <div class="color-row">
          <input type="color" id="color_picker" value="{color_val}">
          <input type="text" id="color_hex" name="color_hex" value="{color_val}" maxlength="7" placeholder="#8B5CF6">
        </div>
      </div>
      <div class="row">
        <label for="author_template">Author Header</label>
        <input type="text" id="author_template" name="author_template" value="{author_val}" placeholder="Optional header line">
      </div>
      <div class="row">
        <label for="title_template">Title</label>
        <input type="text" id="title_template" name="title_template" value="{title_val}" placeholder="Optional embed title">
      </div>
      <div class="row">
        <label for="description_template">Description</label>
        <textarea id="description_template" name="description_template" placeholder="Optional embed description">{desc_val}</textarea>
        <div class="muted">Click a placeholder to insert into the focused field:</div>
        <div class="chips">{chips_html}</div>
      </div>
      <div class="row">
        <label for="footer_template">Footer</label>
        <input type="text" id="footer_template" name="footer_template" value="{footer_val}" placeholder="Optional muted footer">
      </div>
      <div class="row checks">
        <label class="check-item"><input type="checkbox" id="show_author_avatar" name="show_author_avatar"{chk_author}> Author avatar</label>
        <label class="check-item"><input type="checkbox" id="show_thumbnail" name="show_thumbnail"{chk_thumb}> Thumbnail</label>
        <label class="check-item"><input type="checkbox" id="show_timestamp" name="show_timestamp"{chk_ts}> Timestamp</label>
        <label class="check-item"><input type="checkbox" id="inline_fields" name="inline_fields"{chk_inline}> 2-column fields</label>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <button class="btn" type="submit" name="action" value="save">Save Embed Design</button>
        <button class="btn secondary" type="submit" name="action" value="reset">Reset to Default</button>
      </div>
    </form>
    <div>
      <label>Live Discord Preview</label>
      <div class="dc-preview" id="dc-preview">
        <div class="dc-author" id="pv-author"><span class="dc-dot" id="pv-dot"></span><span id="pv-author-txt"></span></div>
        <div class="dc-title" id="pv-title"></div>
        <div class="dc-desc" id="pv-desc"></div>
        <div class="dc-fields" id="pv-fields">
          <div><div class="dc-field-name">Target</div><div class="dc-field-val">@Friend</div></div>
          <div><div class="dc-field-name">Reason</div><div class="dc-field-val">Sample reason</div></div>
        </div>
        <div class="dc-footer" id="pv-footer"></div>
      </div>
      <form method="post" action="/guild/{gid}/embeds/{selected_tpl}/test" style="margin-top:12px">
        <input type="hidden" name="csrf_token" value="{csrf}">
        <button class="btn secondary" type="submit">Send Test Embed to Channel</button>
      </form>
      <p class="muted" style="margin-top:6px">Save first, then click Send Test Embed to preview in Discord.</p>
    </div>
  </div>
</div>
<script>
(function() {{
  let lastFocused = document.getElementById("description_template");
  ["author_template", "title_template", "description_template", "footer_template"].forEach(id => {{
    const el = document.getElementById(id);
    if (el) el.addEventListener("focus", () => {{ lastFocused = el; }});
  }});
  window.insertToken = function(tok) {{
    if (!lastFocused) return;
    const start = lastFocused.selectionStart ?? lastFocused.value.length;
    const end = lastFocused.selectionEnd ?? lastFocused.value.length;
    lastFocused.value = lastFocused.value.slice(0, start) + tok + lastFocused.value.slice(end);
    lastFocused.focus();
    lastFocused.selectionStart = lastFocused.selectionEnd = start + tok.length;
    updatePreview();
  }};
  const sample = {{
    server: {json.dumps(selected_guild.name)},
    server_id: {json.dumps(str(gid))},
    mention: "@Friend",
    user: "friend#0001",
    user_id: "123456789012345678",
    moderator: "admin#0001",
    mod_mention: "@Admin",
    mod_id: "987654321098765432",
    target: "@Friend",
    action: "Timeout",
    reason: "Sample reason",
    details: "Duration: 10 min",
    channel: "#general",
    channel_id: "111222333444",
    content: "Deleted message text preview",
    before: "Old text",
    after: "New text",
    jump_url: "https://discord.com",
    msg_id: "555666777888",
    member_count: "42"
  }};
  function fill(str) {{
    return (str || "").replace(/\\{{([a-zA-Z0-9_]+)\\}}/g, (m, k) => (k in sample ? sample[k] : m));
  }}
  const picker = document.getElementById("color_picker");
  const hexIn = document.getElementById("color_hex");
  picker.addEventListener("input", () => {{ hexIn.value = picker.value.toUpperCase(); updatePreview(); }});
  hexIn.addEventListener("input", () => {{
    if (/^#[0-9a-fA-F]{{6}}$/.test(hexIn.value)) picker.value = hexIn.value;
    updatePreview();
  }});
  ["author_template", "title_template", "description_template", "footer_template",
   "show_author_avatar", "show_timestamp", "inline_fields"].forEach(id => {{
    const el = document.getElementById(id);
    if (el) el.addEventListener("input", updatePreview);
    if (el) el.addEventListener("change", updatePreview);
  }});
  function updatePreview() {{
    const pv = document.getElementById("dc-preview");
    const c = /^#[0-9a-fA-F]{{6}}$/.test(hexIn.value) ? hexIn.value : "#8B5CF6";
    pv.style.borderLeftColor = c;
    const auth = fill(document.getElementById("author_template").value);
    document.getElementById("pv-author").style.display = auth ? "flex" : "none";
    document.getElementById("pv-dot").style.display = document.getElementById("show_author_avatar").checked ? "inline-block" : "none";
    document.getElementById("pv-author-txt").textContent = auth;
    const title = fill(document.getElementById("title_template").value);
    document.getElementById("pv-title").style.display = title ? "block" : "none";
    document.getElementById("pv-title").textContent = title;
    const desc = fill(document.getElementById("description_template").value);
    document.getElementById("pv-desc").style.display = desc ? "block" : "none";
    document.getElementById("pv-desc").textContent = desc;
    const flds = document.getElementById("pv-fields");
    flds.className = document.getElementById("inline_fields").checked ? "dc-fields" : "dc-fields stacked";
    const foot = fill(document.getElementById("footer_template").value);
    const ts = document.getElementById("show_timestamp").checked ? "Today at 4:20 PM" : "";
    document.getElementById("pv-footer").textContent = [foot, ts].filter(Boolean).join(" • ");
  }}
  updatePreview();
}})();
</script>
"""

        # Warnings card
        warnings = await self.db.get_guild_warnings(gid, limit=30)
        if warnings:
            rows_html = []
            for w in warnings:
                member = selected_guild.get_member(w.user_id)
                user_label = f"{member} ({w.user_id})" if member else str(w.user_id)
                rows_html.append(
                    f"<tr>"
                    f"<td>#{w.id}</td>"
                    f"<td>{html.escape(user_label)}</td>"
                    f"<td>{html.escape(w.reason)}</td>"
                    f"<td class=\"muted\">{html.escape(w.created_at)}</td>"
                    f"<td><form method=\"post\" action=\"/guild/{gid}/warnings/{w.user_id}/clear\">"
                    f'<input type="hidden" name="csrf_token" value="{csrf}">'
                    f'<button class="btn danger" type="submit">Clear user</button></form></td>'
                    f"</tr>"
                )
            warn_body = (
                "<table><thead><tr><th>ID</th><th>User</th><th>Reason</th><th>Date (UTC)</th><th>Action</th></tr></thead>"
                f"<tbody>{''.join(rows_html)}</tbody></table>"
            )
        else:
            warn_body = '<p class="muted">No warnings recorded in this server.</p>'

        warnings_card = f'<div class="card"><h2>Recent Warnings</h2>{warn_body}</div>'

        return self._page_shell(
            f"Veronica Dashboard — {selected_guild.name}",
            topbar
            + notice_html
            + unlisted_html
            + "".join(tabs)
            + logs_card
            + designer_card
            + ai_card
            + warnings_card,
        )
