"""Unit tests for AI failover, provider cooldowns, user cooldown, global cap, and trimming."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from tests._stubs import ensure_optional_stubs

ensure_optional_stubs()

from ai import (
    AIClient,
    ChatCompletionResult,
    FALLBACK_LINES,
    format_history_lines,
    parse_retry_after,
    split_message,
    trim_message,
)
from config import load_config


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class AITests(unittest.IsolatedAsyncioTestCase):
    def _make_config(self, **overrides: str):
        env = {
            "DISCORD_TOKEN": "dummy",
            "ADMIN_USER_IDS": "1",
            "ALLOWED_GUILD_IDS": "10",
            "GROQ_API_KEY": "g-key",
            "GEMINI_API_KEY": "m-key",
            "AI_USER_COOLDOWN_SECONDS": "8",
            "AI_GLOBAL_RPM": "3",
            "AI_PROVIDER_COOLDOWN_SECONDS": "300",
        }
        env.update(overrides)
        return load_config(env=env, require_token=True, load_dotenv_file=False)

    def test_message_trimming_and_splitting(self) -> None:
        self.assertEqual(trim_message("  hello  ", 20), "hello")
        trimmed = trim_message("a" * 25, 10)
        self.assertEqual(len(trimmed), 10)
        self.assertTrue(trimmed.endswith("..."))

        long_text = ("hello world " * 250).strip()
        chunks = split_message(long_text, limit=2000)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 2000)

    def test_history_formatting_respects_max_chars_and_keeps_latest(self) -> None:
        entries = [
            ("Alice", "first old message " * 5),
            ("Bob", "second message"),
            ("Charlie", "latest question"),
        ]
        formatted = format_history_lines(entries, max_chars=55)
        self.assertIn("Charlie: latest question", formatted)
        self.assertNotIn("Alice:", formatted)
        self.assertLessEqual(len(formatted), 55)

    def test_parse_retry_after(self) -> None:
        self.assertEqual(parse_retry_after("42", 300.0), 42.0)
        self.assertEqual(parse_retry_after(None, 300.0), 300.0)
        self.assertEqual(parse_retry_after("invalid", 300.0), 300.0)

    def test_user_cooldown_and_global_rpm(self) -> None:
        clock = FakeClock()
        client = AIClient(self._make_config(), time_fn=clock)

        self.assertTrue(client.check_user_cooldown(42))
        self.assertFalse(client.check_user_cooldown(42))
        clock.advance(8.1)
        self.assertTrue(client.check_user_cooldown(42))

        self.assertTrue(client.check_global_rate_limit())
        self.assertTrue(client.check_global_rate_limit())
        self.assertTrue(client.check_global_rate_limit())
        self.assertFalse(client.check_global_rate_limit())
        clock.advance(60.1)
        self.assertTrue(client.check_global_rate_limit())

    async def test_failover_order_and_429_cooldown(self) -> None:
        clock = FakeClock()
        calls: list[str] = []

        async def fake_caller(_session, provider, _messages, _max_tokens, _timeout):
            calls.append(provider.name)
            if provider.name == "groq":
                return ChatCompletionResult(
                    ok=False, status_code=429, retry_after_seconds=120.0, reason="rate_limited"
                )
            return ChatCompletionResult(ok=True, text="Haan bol, kya scene hai?", status_code=200)

        client = AIClient(self._make_config(), time_fn=clock, chat_caller=fake_caller)

        reply1 = await client.complete("Bob: hi", "Bob", "hi")
        self.assertEqual(reply1, "Haan bol, kya scene hai?")
        self.assertEqual(calls, ["groq", "gemini"])

        # While Groq is on 120s cooldown, next call goes straight to Gemini.
        calls.clear()
        clock.advance(30.0)
        reply2 = await client.complete("Bob: hi", "Bob", "hi again")
        self.assertEqual(reply2, "Haan bol, kya scene hai?")
        self.assertEqual(calls, ["gemini"])

        # After cooldown expires, Groq is tried first again.
        calls.clear()
        clock.advance(95.0)
        await client.complete("Bob: hi", "Bob", "back")
        self.assertEqual(calls, ["groq", "gemini"])

    async def test_empty_reply_and_all_fail_returns_in_character_fallback(self) -> None:
        async def failing_caller(_session, provider, _messages, _max_tokens, _timeout):
            if provider.name == "groq":
                return ChatCompletionResult(ok=False, status_code=200, reason="empty_reply")
            return ChatCompletionResult(ok=False, status_code=503, reason="server_error")

        client = AIClient(self._make_config(), chat_caller=failing_caller)
        reply = await client.complete("Bob: hi", "Bob", "hello")
        self.assertIn(reply, FALLBACK_LINES)

    async def test_dm_access_rules(self) -> None:
        client = AIClient(self._make_config())
        bot_user = SimpleNamespace(id=999)
        non_admin_dm = SimpleNamespace(
            author=SimpleNamespace(id=555, bot=False),
            guild=None,
            content="hi",
            mentions=[],
            reference=None,
        )
        admin_dm = SimpleNamespace(
            author=SimpleNamespace(id=1, bot=False),
            guild=None,
            content="hi",
            mentions=[],
            reference=None,
        )
        self.assertFalse(await client.should_reply(non_admin_dm, bot_user))
        self.assertTrue(await client.should_reply(admin_dm, bot_user))


if __name__ == "__main__":
    unittest.main()
