"""Unit tests for the built-in aiohttp web dashboard and per-guild AI overrides."""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from ai import AIClient
from config import BotConfig, load_config
from dashboard import DashboardServer
from db import BotDatabase


class _FakeChannel:
    def __init__(self, cid: int, name: str) -> None:
        self.id = cid
        self.name = name


class _FakeGuild:
    def __init__(self, gid: int, name: str, channels: list[_FakeChannel]) -> None:
        self.id = gid
        self.name = name
        self.text_channels = channels
        self.threads: list[_FakeChannel] = []
        self.system_channel = channels[0] if channels else None
        self._by_id = {c.id: c for c in channels}

    def get_channel_or_thread(self, cid: int):
        return self._by_id.get(cid)

    def get_member(self, _uid: int):
        return None


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_auth_csrf_logs_ai_and_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(str(Path(tmp) / "test.db"))
            db.add_warning_sync(10, 55, 1, "Spam")

            ig_cookie_path = Path(tmp) / "cookies_ig.txt"
            reddit_cookie_path = Path(tmp) / "cookies_reddit.txt"
            cfg = load_config(
                env={
                    "DISCORD_TOKEN": "dummy-token-1234",
                    "ADMIN_USER_IDS": "1",
                    "ALLOWED_GUILD_IDS": "10",
                    "DASHBOARD_PASSWORD": "correct-horse-battery",
                    "ADMIN_DASHBOARD_PASSWORD": "admin-second-secret",
                    "DASHBOARD_SESSION_SECRET": "test-secret",
                    "IG_COOKIES_FILE": str(ig_cookie_path),
                    "REDDIT_COOKIES_FILE": str(reddit_cookie_path),
                    "DB_PATH": str(Path(tmp) / "test.db"),
                },
                require_token=True,
                load_dotenv_file=False,
            )
            channels = [
                _FakeChannel(101, "welcome"),
                _FakeChannel(102, "leaves"),
                _FakeChannel(103, "admin-log"),
                _FakeChannel(104, "deleted-log"),
                _FakeChannel(105, "edited-log"),
            ]
            guild = _FakeGuild(10, "Friends", channels)
            unlisted_guild = _FakeGuild(99, "SecondServer", [])
            fake_bot = SimpleNamespace(
                user="Veronica#1312",
                guilds=[guild, unlisted_guild],
                env_allowed_guild_ids=frozenset({10}),
                started_at=0.0,
                latency=0.042,
                log_buffer=["2026-12-13 [INFO] veronica.bot: Logged in"],
            )

            server = DashboardServer(fake_bot, cfg, db)
            app = server.create_app()

            async with TestClient(TestServer(app)) as client:
                # 1) Health check works unauthenticated
                health_resp = await client.get("/health")
                self.assertEqual(health_resp.status, 200)
                health_json = await health_resp.json()
                self.assertEqual(health_json["status"], "ok")
                self.assertEqual(health_json["guilds"], 1)

                # 2) Unauthenticated / redirects to /login; POST returns 401
                idx_resp = await client.get("/", allow_redirects=False)
                self.assertEqual(idx_resp.status, 302)
                self.assertEqual(idx_resp.headers["Location"], "/login")

                unauth_post = await client.post("/guild/10/logs", data={"log_welcome": "101"})
                self.assertEqual(unauth_post.status, 401)

                # 3) Wrong password fails; correct password sets session cookie
                bad_login = await client.post(
                    "/login", data={"password": "wrong"}, allow_redirects=False
                )
                self.assertIn("Invalid", bad_login.headers["Location"])

                good_login = await client.post(
                    "/login",
                    data={"password": "correct-horse-battery"},
                    allow_redirects=False,
                )
                self.assertEqual(good_login.status, 302)
                self.assertEqual(good_login.headers["Location"], "/")

                # 4) Dashboard renders and extracts CSRF token
                page = await client.get("/")
                self.assertEqual(page.status, 200)
                html_text = await page.text()
                self.assertIn("Friends", html_text)
                self.assertIn("SecondServer", html_text)
                self.assertIn("99", html_text)
                self.assertIn("#deleted-log", html_text)
                self.assertNotIn("Spare-Account Cookies", html_text)
                match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html_text)
                self.assertIsNotNone(match)
                csrf_token = match.group(1)

                # 5) Invalid CSRF is rejected
                bad_csrf = await client.post(
                    "/guild/10/logs",
                    data={"csrf_token": "tampered", "log_welcome": "101"},
                )
                self.assertEqual(bad_csrf.status, 403)

                # 6) Valid CSRF saves all 5 log channels
                save_logs = await client.post(
                    "/guild/10/logs",
                    data={
                        "csrf_token": csrf_token,
                        "log_welcome": "101",
                        "log_leave": "102",
                        "log_admin": "103",
                        "log_deleted": "104",
                        "log_edited": "105",
                    },
                    allow_redirects=False,
                )
                self.assertEqual(save_logs.status, 302)
                self.assertEqual(
                    db.get_all_log_channels_sync(10),
                    {
                        "welcome": 101,
                        "leave": 102,
                        "admin": 103,
                        "deleted": 104,
                        "edited": 105,
                    },
                )

                # 7) Save AI overrides & verify AIClient respects them
                save_ai = await client.post(
                    "/guild/10/ai",
                    data={
                        "csrf_token": csrf_token,
                        "reply_to_everyone": "admins",
                        "channel_mode": "selected",
                        "ai_channels": ["105"],
                    },
                    allow_redirects=False,
                )
                self.assertEqual(save_ai.status, 302)
                ai_settings = db.get_ai_settings_sync(10)
                self.assertFalse(ai_settings.reply_to_everyone)
                self.assertEqual(ai_settings.allowed_channel_ids, frozenset({105}))

                ai_client = AIClient(cfg, db=db)
                bot_user = SimpleNamespace(id=999)
                non_admin_msg = SimpleNamespace(
                    author=SimpleNamespace(id=777, bot=False),
                    guild=SimpleNamespace(id=10),
                    channel=SimpleNamespace(id=105),
                    content="<@999> hi",
                    mentions=[bot_user],
                    reference=None,
                )
                admin_wrong_ch = SimpleNamespace(
                    author=SimpleNamespace(id=1, bot=False),
                    guild=SimpleNamespace(id=10),
                    channel=SimpleNamespace(id=101),
                    content="<@999> hi",
                    mentions=[bot_user],
                    reference=None,
                )
                admin_right_ch = SimpleNamespace(
                    author=SimpleNamespace(id=1, bot=False),
                    guild=SimpleNamespace(id=10),
                    channel=SimpleNamespace(id=105),
                    content="<@999> hi",
                    mentions=[bot_user],
                    reference=None,
                )
                self.assertFalse(await ai_client.should_reply(non_admin_msg, bot_user))
                self.assertFalse(await ai_client.should_reply(admin_wrong_ch, bot_user))
                self.assertTrue(await ai_client.should_reply(admin_right_ch, bot_user))

                # 8) Save & reset custom embed template via Embed Designer
                save_embed = await client.post(
                    "/guild/10/embeds/welcome",
                    data={
                        "csrf_token": csrf_token,
                        "action": "save",
                        "color_hex": "#12AB34",
                        "author_template": "New Join",
                        "title_template": "Hey {mention}!",
                        "description_template": "Welcome to {server}!",
                        "footer_template": "Member #{member_count}",
                        "show_thumbnail": "on",
                        "show_timestamp": "on",
                    },
                    allow_redirects=False,
                )
                self.assertEqual(save_embed.status, 302)
                saved_tpl = db.get_embed_template_sync(10, "welcome")
                self.assertIsNotNone(saved_tpl)
                self.assertEqual(saved_tpl.color_hex, "#12AB34")
                self.assertEqual(saved_tpl.title_template, "Hey {mention}!")
                self.assertFalse(saved_tpl.show_author_avatar)

                reset_embed = await client.post(
                    "/guild/10/embeds/welcome",
                    data={"csrf_token": csrf_token, "action": "reset"},
                    allow_redirects=False,
                )
                self.assertEqual(reset_embed.status, 302)
                self.assertIsNone(db.get_embed_template_sync(10, "welcome"))

                # 9) Unlock /admin, then save & delete IG and Reddit spare-account cookies (never echoed in HTML)
                unlock_resp = await client.post(
                    "/admin/unlock",
                    data={"csrf_token": csrf_token, "admin_password": "admin-second-secret"},
                    allow_redirects=False,
                )
                self.assertEqual(unlock_resp.status, 302)
                secret_cookie = "# Netscape HTTP Cookie File\n.reddit.com\tTRUE\t/\tTRUE\t1999999999\treddit_session\tSUPER_SECRET_COOKIE_VALUE\n"
                save_cookie = await client.post(
                    "/cookies/reddit",
                    data={
                        "csrf_token": csrf_token,
                        "guild_id": "10",
                        "action": "save",
                        "cookie_text": secret_cookie,
                    },
                    allow_redirects=False,
                )
                self.assertEqual(save_cookie.status, 302)
                self.assertTrue(reddit_cookie_path.is_file())
                self.assertIn("SUPER_SECRET_COOKIE_VALUE", reddit_cookie_path.read_text(encoding="utf-8"))

                page_after_cookie = await (await client.get("/admin")).text()
                self.assertNotIn("SUPER_SECRET_COOKIE_VALUE", page_after_cookie)
                self.assertIn("Active (cookies_reddit.txt", page_after_cookie)

                # Invalid non-Netscape text is rejected
                bad_cookie = await client.post(
                    "/cookies/instagram",
                    data={
                        "csrf_token": csrf_token,
                        "guild_id": "10",
                        "action": "save",
                        "cookie_text": "not a netscape cookie file",
                    },
                    allow_redirects=False,
                )
                self.assertIn("Invalid", bad_cookie.headers["Location"])
                self.assertFalse(ig_cookie_path.exists())

                del_cookie = await client.post(
                    "/cookies/reddit",
                    data={"csrf_token": csrf_token, "guild_id": "10", "action": "delete"},
                    allow_redirects=False,
                )
                self.assertEqual(del_cookie.status, 302)
                self.assertFalse(reddit_cookie_path.exists())

                # 10) Admin & Troubleshooting section: view /admin, approve/remove/reset server IDs
                admin_page = await client.get("/admin")
                self.assertEqual(admin_page.status, 200)
                admin_html = await admin_page.text()
                self.assertIn("Approved Servers", admin_html)
                self.assertIn("Technical Diagnostics", admin_html)
                self.assertIn("Logged in", admin_html)

                add_srv = await client.post(
                    "/admin/guilds",
                    data={"csrf_token": csrf_token, "guild_id": "99", "action": "add"},
                    allow_redirects=False,
                )
                self.assertEqual(add_srv.status, 302)
                self.assertIn(99, cfg.allowed_guild_ids)
                self.assertEqual(db.get_allowed_guilds_override_sync(), frozenset({10, 99}))

                rm_srv = await client.post(
                    "/admin/guilds",
                    data={"csrf_token": csrf_token, "guild_id": "99", "action": "remove"},
                    allow_redirects=False,
                )
                self.assertEqual(rm_srv.status, 302)
                self.assertNotIn(99, cfg.allowed_guild_ids)

                reset_srv = await client.post(
                    "/admin/guilds",
                    data={"csrf_token": csrf_token, "action": "reset"},
                    allow_redirects=False,
                )
                self.assertEqual(reset_srv.status, 302)
                self.assertIsNone(db.get_allowed_guilds_override_sync())
                self.assertEqual(cfg.allowed_guild_ids, frozenset({10}))

                # 11) Clear warnings from dashboard
                clear_resp = await client.post(
                    "/guild/10/warnings/55/clear",
                    data={"csrf_token": csrf_token},
                    allow_redirects=False,
                )
                self.assertEqual(clear_resp.status, 302)
                self.assertEqual(db.get_warnings_sync(10, 55), [])
            db.close()

    async def test_admin_password_lock_and_live_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(str(Path(tmp) / "test.db"))
            cfg = BotConfig(
                discord_token="x",
                admin_user_ids=frozenset({1}),
                allowed_guild_ids=frozenset({10}),
                auto_leave_unallowed_guilds=False,
                mod_log_channel_ids={},
                dashboard_password="main-password",
                admin_dashboard_password="admin-second-password",
                dashboard_session_secret="test-secret-key",
                max_upload_mb=8.0,
                ig_use_embed_fixer=False,
                ig_embed_fixer_domain="www.ddinstagram.com",
            )
            fake_bot = SimpleNamespace(
                user="Veronica#1312",
                guilds=[_FakeGuild(10, "Friends", [_FakeChannel(101, "welcome")])],
                env_allowed_guild_ids=frozenset({10}),
                started_at=0.0,
                latency=0.042,
                log_buffer=[],
            )
            server = DashboardServer(fake_bot, cfg, db)
            async with TestClient(TestServer(server.create_app())) as client:
                await client.post("/login", data={"password": "main-password"}, allow_redirects=False)
                home_html = await (await client.get("/")).text()
                csrf_token = re.search(r'name="csrf_token"\s+value="([^"]+)"', home_html).group(1)

                # /admin is locked behind secondary password
                locked_get = await client.get("/admin", allow_redirects=False)
                self.assertEqual(locked_get.status, 302)
                self.assertEqual(locked_get.headers["Location"], "/admin/unlock")

                locked_post = await client.post(
                    "/admin/settings",
                    data={"csrf_token": csrf_token, "max_upload_mb": "20"},
                    allow_redirects=False,
                )
                self.assertEqual(locked_post.status, 401)

                # Wrong admin password rejected
                bad_unlock = await client.post(
                    "/admin/unlock",
                    data={"csrf_token": csrf_token, "admin_password": "wrong"},
                    allow_redirects=False,
                )
                self.assertIn("Invalid", bad_unlock.headers["Location"])

                # Correct admin password unlocks /admin
                ok_unlock = await client.post(
                    "/admin/unlock",
                    data={"csrf_token": csrf_token, "admin_password": "admin-second-password"},
                    allow_redirects=False,
                )
                self.assertEqual(ok_unlock.status, 302)
                self.assertEqual(ok_unlock.headers["Location"], "/admin")
                self.assertEqual((await client.get("/admin")).status, 200)

                # Update upload cap, cooldowns & IG embed fixer live
                save_media = await client.post(
                    "/admin/settings",
                    data={
                        "csrf_token": csrf_token,
                        "action": "save",
                        "max_upload_mb": "20",
                        "ig_cooldown_seconds": "45",
                        "ai_user_cooldown_seconds": "12",
                        "ig_use_embed_fixer": "1",
                        "ig_embed_fixer_domain": "kkinstagram.com",
                    },
                    allow_redirects=False,
                )
                self.assertEqual(save_media.status, 302)
                self.assertEqual(cfg.max_upload_mb, 20.0)
                self.assertEqual(cfg.ig_cooldown_seconds, 45.0)
                self.assertEqual(cfg.ai_user_cooldown_seconds, 12.0)
                self.assertTrue(cfg.ig_use_embed_fixer)
                self.assertEqual(cfg.ig_embed_fixer_domain, "kkinstagram.com")

                # Update API keys & models live without leaking keys in HTML
                save_keys = await client.post(
                    "/admin/api-keys",
                    data={
                        "csrf_token": csrf_token,
                        "action": "save",
                        "groq_api_key": "gsk_super_secret_key_value",
                        "gemini_api_key": "AIza_super_secret_gemini_key",
                        "groq_model": "llama-3.3-70b-versatile",
                        "gemini_model": "gemini-2.5-flash",
                    },
                    allow_redirects=False,
                )
                self.assertEqual(save_keys.status, 302)
                self.assertEqual(cfg.groq_api_key, "gsk_super_secret_key_value")
                self.assertEqual(cfg.gemini_api_key, "AIza_super_secret_gemini_key")

                admin_html = await (await client.get("/admin")).text()
                self.assertNotIn("gsk_super_secret_key_value", admin_html)
                self.assertNotIn("AIza_super_secret_gemini_key", admin_html)
                self.assertIn("20.0", admin_html)

                # Lock admin section again
                lock_resp = await client.post(
                    "/admin/lock",
                    data={"csrf_token": csrf_token},
                    allow_redirects=False,
                )
                self.assertEqual(lock_resp.status, 302)
                relocked = await client.get("/admin", allow_redirects=False)
                self.assertEqual(relocked.headers["Location"], "/admin/unlock")
            db.close()

    async def test_admin_disabled_when_password_missing_and_login_rate_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(str(Path(tmp) / "test.db"))
            cfg = BotConfig(
                discord_token="x",
                admin_user_ids=frozenset({1}),
                allowed_guild_ids=frozenset({10}),
                auto_leave_unallowed_guilds=True,
                mod_log_channel_ids={},
                dashboard_password="main-password-20-chars!",
                admin_dashboard_password="",
                dashboard_session_secret="",
            )
            fake_bot = SimpleNamespace(
                user="Veronica#1312",
                guilds=[_FakeGuild(10, "Friends", [_FakeChannel(101, "welcome")])],
                env_allowed_guild_ids=frozenset({10}),
                started_at=0.0,
                latency=0.042,
                log_buffer=[],
            )
            server_a = DashboardServer(fake_bot, cfg, db)
            server_b = DashboardServer(fake_bot, cfg, db)
            # Ephemeral signing keys must NOT be derived from dashboard_password
            self.assertNotEqual(server_a._secret, server_b._secret)

            async with TestClient(TestServer(server_a.create_app())) as client:
                # GET /login must render cleanly even when ADMIN_DASHBOARD_PASSWORD is unset
                login_get = await client.get("/login")
                self.assertEqual(login_get.status, 200)
                self.assertIn("Veronica Dashboard", await login_get.text())

                # Spoofing the leftmost X-Forwarded-For IP cannot bypass per-IP lockout
                for idx in range(5):
                    r = await client.post(
                        "/login",
                        data={"password": "wrong"},
                        headers={"X-Forwarded-For": f"198.51.100.{idx}, 203.0.113.10"},
                        allow_redirects=False,
                    )
                    self.assertEqual(r.status, 302)
                r6 = await client.post(
                    "/login",
                    data={"password": "wrong"},
                    headers={"X-Forwarded-For": "198.51.100.99, 203.0.113.10"},
                    allow_redirects=False,
                )
                self.assertEqual(r6.status, 429)

                # Normal login from a different IP works
                ok = await client.post(
                    "/login",
                    data={"password": "main-password-20-chars!"},
                    headers={"X-Forwarded-For": "10.0.0.2"},
                    allow_redirects=False,
                )
                self.assertEqual(ok.status, 302)

                # Without ADMIN_DASHBOARD_PASSWORD, /admin is disabled and /admin/guilds is 401
                admin_get = await client.get("/admin", allow_redirects=False)
                self.assertEqual(admin_get.status, 302)
                self.assertEqual(admin_get.headers["Location"], "/admin/unlock")
                unlock_page = await (await client.get("/admin/unlock")).text()
                self.assertIn("Admin Section Disabled", unlock_page)
                home_html = await (await client.get("/")).text()
                csrf_token = re.search(r'name="csrf_token"\s+value="([^"]+)"', home_html).group(1)
                admin_post = await client.post(
                    "/admin/guilds",
                    data={"csrf_token": csrf_token, "guild_id": "99", "action": "add"},
                    allow_redirects=False,
                )
                self.assertEqual(admin_post.status, 401)

                # Global lockout triggers after 15 failed attempts even across rotating IPs
                for idx in range(10):
                    await client.post(
                        "/login",
                        data={"password": "wrong"},
                        headers={"X-Forwarded-For": f"203.0.114.{idx}"},
                        allow_redirects=False,
                    )
                global_locked = await client.post(
                    "/login",
                    data={"password": "wrong"},
                    headers={"X-Forwarded-For": "203.0.114.200"},
                    allow_redirects=False,
                )
                self.assertEqual(global_locked.status, 429)
            db.close()


if __name__ == "__main__":
    unittest.main()
