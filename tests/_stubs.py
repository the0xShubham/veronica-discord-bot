"""Test helpers for running pure-logic unit tests even without discord.py/aiohttp installed."""

from __future__ import annotations

import importlib.util
import sys
import types


def ensure_optional_stubs() -> None:
    """Install minimal stubs for `discord` and `aiohttp` only if they are missing."""
    if "discord" not in sys.modules and importlib.util.find_spec("discord") is None:
        discord_mod = types.ModuleType("discord")

        class _AllowedMentions:
            @staticmethod
            def none():
                return _AllowedMentions()

        class _Color:
            @staticmethod
            def blurple():
                return 0x5865F2

        class _Embed:
            def __init__(self, **kwargs):
                self.title = kwargs.get("title")
                self.description = kwargs.get("description")
                self.url = kwargs.get("url")
                self.color = kwargs.get("color")
                self.video = types.SimpleNamespace(url=None)
                self.image = types.SimpleNamespace(url=None)
                self.thumbnail = types.SimpleNamespace(url=None)

        discord_mod.AllowedMentions = _AllowedMentions
        discord_mod.Color = _Color
        discord_mod.Embed = _Embed
        discord_mod.HTTPException = Exception
        discord_mod.Message = object
        discord_mod.ClientUser = object
        discord_mod.File = object
        discord_mod.Guild = object
        discord_mod.Role = object
        sys.modules["discord"] = discord_mod

    if "aiohttp" not in sys.modules and importlib.util.find_spec("aiohttp") is None:
        aiohttp_mod = types.ModuleType("aiohttp")
        aiohttp_mod.ClientError = Exception
        aiohttp_mod.ClientTimeout = lambda **kwargs: kwargs

        class _ClientSession:
            closed = False

            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def close(self):
                self.closed = True

        aiohttp_mod.ClientSession = _ClientSession
        sys.modules["aiohttp"] = aiohttp_mod
