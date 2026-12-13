"""Unit tests for SQLite warnings and guild settings."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from db import BotDatabase, EmbedTemplate


class DatabaseTests(unittest.TestCase):
    def test_warnings_crud_and_modlog_setting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = BotDatabase(str(Path(tmp) / "test.db"))
            w1 = db.add_warning_sync(10, 200, 1, "Spamming")
            w2 = db.add_warning_sync(10, 200, 2, "Rude")
            self.assertEqual(w1.id + 1, w2.id)

            listed = db.get_warnings_sync(10, 200)
            self.assertEqual(len(listed), 2)
            self.assertEqual(listed[0].reason, "Spamming")

            # Other guild isolation
            self.assertEqual(db.get_warnings_sync(99, 200), [])

            cleared = db.clear_warnings_sync(10, 200)
            self.assertEqual(cleared, 2)
            self.assertEqual(db.get_warnings_sync(10, 200), [])

            self.assertIsNone(db.get_mod_log_channel_sync(10))
            db.set_mod_log_channel_sync(10, 555)
            self.assertEqual(db.get_mod_log_channel_sync(10), 555)
            db.set_log_channel_sync(10, "deleted", 777)
            db.set_log_channel_sync(10, "edited", 888)
            self.assertEqual(
                db.get_all_log_channels_sync(10),
                {"admin": 555, "deleted": 777, "edited": 888},
            )
            db.set_mod_log_channel_sync(10, None)
            self.assertIsNone(db.get_mod_log_channel_sync(10))

            # Embed templates CRUD
            self.assertIsNone(db.get_embed_template_sync(10, "welcome"))
            tpl = EmbedTemplate(
                template_key="welcome",
                color_hex="#FF5500",
                author_template="Yo",
                title_template="Welcome {mention}",
                description_template="Server: {server}",
                footer_template="Count: {member_count}",
                show_author_avatar=False,
                show_thumbnail=True,
                show_timestamp=False,
                inline_fields=False,
            )
            db.set_embed_template_sync(10, tpl)
            loaded = db.get_embed_template_sync(10, "welcome")
            self.assertEqual(loaded, tpl)
            self.assertEqual(list(db.get_all_embed_templates_sync(10).keys()), ["welcome"])
            db.delete_embed_template_sync(10, "welcome")
            self.assertIsNone(db.get_embed_template_sync(10, "welcome"))

            # Allowed guilds override CRUD
            self.assertIsNone(db.get_allowed_guilds_override_sync())
            db.set_allowed_guilds_override_sync([10, 20, 30])
            self.assertEqual(db.get_allowed_guilds_override_sync(), frozenset({10, 20, 30}))
            db.set_allowed_guilds_override_sync(None)
            self.assertIsNone(db.get_allowed_guilds_override_sync())

            # Generic admin overrides CRUD
            self.assertEqual(db.get_admin_overrides_sync(), {})
            db.set_admin_override_sync("max_upload_mb", "20.0")
            db.set_admin_override_sync("groq_api_key", "gsk_test_123")
            self.assertEqual(
                db.get_admin_overrides_sync(),
                {"max_upload_mb": "20.0", "groq_api_key": "gsk_test_123"},
            )
            db.set_admin_override_sync("groq_api_key", None)
            self.assertEqual(db.get_admin_overrides_sync(), {"max_upload_mb": "20.0"})
            db.close()


if __name__ == "__main__":
    unittest.main()
