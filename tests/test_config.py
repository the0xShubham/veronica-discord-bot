"""Unit tests for config parsing."""

from __future__ import annotations

import unittest

from config import (
    DEFAULT_GEMINI_BASE_URL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GROQ_BASE_URL,
    DEFAULT_GROQ_MODEL,
    load_config,
)


class ConfigTests(unittest.TestCase):
    def test_missing_token_fails_fast(self) -> None:
        with self.assertRaises(SystemExit):
            load_config(env={}, require_token=True, load_dotenv_file=False)

    def test_parses_ids_modlog_and_defaults(self) -> None:
        cfg = load_config(
            env={
                "DISCORD_TOKEN": "dummy",
                "ADMIN_USER_IDS": "1, 2, invalid, 3",
                "ALLOWED_GUILD_IDS": "10,20",
                "MOD_LOG_CHANNEL_IDS": "10:100, 200",
                "WELCOME_CHANNEL_IDS": "10:101",
                "LEAVE_LOG_CHANNEL_IDS": "10:102",
                "DELETE_LOG_CHANNEL_IDS": "10:103",
                "EDIT_LOG_CHANNEL_IDS": "10:104",
                "IG_COOKIES_FILE": "my_ig.txt",
                "REDDIT_COOKIES_FILE": "my_reddit.txt",
                "AI_REPLY_TO_EVERYONE": "false",
                "AI_HISTORY_MESSAGES": "15",
            },
            require_token=True,
            load_dotenv_file=False,
        )
        self.assertEqual(cfg.admin_user_ids, frozenset({1, 2, 3}))
        self.assertEqual(cfg.allowed_guild_ids, frozenset({10, 20}))
        self.assertEqual(cfg.mod_log_guild_map, {10: 100})
        self.assertEqual(cfg.mod_log_channel_ids, frozenset({200}))
        self.assertEqual(cfg.welcome_guild_map, {10: 101})
        self.assertEqual(cfg.leave_log_guild_map, {10: 102})
        self.assertEqual(cfg.delete_log_guild_map, {10: 103})
        self.assertEqual(cfg.edit_log_guild_map, {10: 104})
        self.assertEqual(cfg.effective_ig_cookies_file, "my_ig.txt")
        self.assertEqual(cfg.effective_reddit_cookies_file, "my_reddit.txt")
        self.assertFalse(cfg.ai_reply_to_everyone)
        self.assertEqual(cfg.ai_history_messages, 15)
        self.assertEqual(cfg.groq_base_url, DEFAULT_GROQ_BASE_URL)
        self.assertEqual(cfg.groq_model, DEFAULT_GROQ_MODEL)
        self.assertEqual(cfg.gemini_base_url, DEFAULT_GEMINI_BASE_URL)
        self.assertEqual(cfg.gemini_model, DEFAULT_GEMINI_MODEL)

    def test_cookie_path_colocates_with_db_dir(self) -> None:
        cfg_local = load_config(
            env={"DISCORD_TOKEN": "dummy", "DB_PATH": "veronica.db"},
            require_token=True,
            load_dotenv_file=False,
        )
        self.assertEqual(cfg_local.effective_ig_cookies_file, "cookies_ig.txt")
        self.assertEqual(cfg_local.effective_reddit_cookies_file, "cookies_reddit.txt")

        cfg_disk = load_config(
            env={"DISCORD_TOKEN": "dummy", "DB_PATH": "/var/data/veronica.db"},
            require_token=True,
            load_dotenv_file=False,
        )
        self.assertTrue(cfg_disk.effective_ig_cookies_file.endswith("cookies_ig.txt"))
        self.assertIn("data", cfg_disk.effective_ig_cookies_file)


if __name__ == "__main__":
    unittest.main()
