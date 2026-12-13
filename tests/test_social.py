"""Unit tests for Instagram and Reddit social-link helpers."""

from __future__ import annotations

import unittest

from tests._stubs import ensure_optional_stubs

ensure_optional_stubs()

from config import load_config
from social import (
    MediaDownloadResult,
    SocialHandler,
    build_media_embed,
    compress_video_to_limit,
    detect_post_type,
    download_image,
    embed_fixer_url,
    extract_og_image_url,
    extract_social_url,
    fetch_reddit_oembed,
    format_count,
    has_usable_discord_embed,
)


class _FakeStreamContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def iter_chunked(self, _size: int):
        for chunk in self._chunks:
            yield chunk


class _FakeResponse:
    def __init__(self, status: int, headers: dict[str, str], chunks: list[bytes]) -> None:
        self.status = status
        self.headers = headers
        self.content = _FakeStreamContent(chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    def get(self, _url: str):
        return self._response


class SocialTests(unittest.IsolatedAsyncioTestCase):
    def test_extract_social_url_and_ddinstagram_drops_query(self) -> None:
        res = extract_social_url("Check https://www.instagram.com/reel/ABC123/?igsh=xyz123!")
        self.assertIsNotNone(res)
        platform, url = res
        self.assertEqual(platform, "Instagram")
        self.assertEqual(
            embed_fixer_url(url),
            "https://www.ddinstagram.com/reel/ABC123/",
        )
        self.assertEqual(
            embed_fixer_url(url, "https://kkinstagram.com/"),
            "https://kkinstagram.com/reel/ABC123/",
        )

        reddit = extract_social_url("Look at https://redd.it/xyz99.")
        self.assertEqual(reddit, ("Reddit", "https://redd.it/xyz99"))

    def test_reddit_embed_ignores_generic_site_icons(self) -> None:
        from types import SimpleNamespace

        icon_only = SimpleNamespace(
            video=SimpleNamespace(url=None),
            image=SimpleNamespace(url=None),
            thumbnail=SimpleNamespace(url="https://www.redditstatic.com/icon.png"),
        )
        real_img = SimpleNamespace(
            video=SimpleNamespace(url=None),
            image=SimpleNamespace(url="https://i.redd.it/photo.jpg"),
            thumbnail=SimpleNamespace(url=None),
        )
        self.assertFalse(has_usable_discord_embed([icon_only], ignore_reddit_icons=True))
        self.assertTrue(has_usable_discord_embed([real_img], ignore_reddit_icons=True))

    def test_compress_video_to_limit_returns_none_without_ffmpeg(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "clip.mp4"
            src.write_bytes(b"0" * 1024)
            with patch("social.shutil.which", return_value=None):
                self.assertIsNone(compress_video_to_limit(src, 8 * 1024 * 1024))

    def test_format_count_and_build_media_embed(self) -> None:
        self.assertEqual(format_count(None), "N/A")
        self.assertEqual(format_count(950), "950")
        self.assertEqual(format_count(1500), "1.5K")
        self.assertEqual(format_count(7355442), "7.4M")

        self.assertEqual(detect_post_type("Instagram", "https://www.instagram.com/reel/abc/", 1), "Reel")
        self.assertEqual(detect_post_type("Instagram", "https://www.instagram.com/stories/u/1/", 1), "Story")
        self.assertEqual(detect_post_type("Instagram", "https://www.instagram.com/p/abc/", 3), "Carousel")
        self.assertEqual(detect_post_type("Instagram", "https://www.instagram.com/p/abc/", 1), "Post")

        res = MediaDownloadResult(
            title="Video by marvelstudios",
            caption="He used to be different.",
            post_type="Reel",
            author="Marvel Studios",
            likes=7355442,
            views=1200000,
            shares=None,
        )
        embed = build_media_embed("Instagram", "https://www.instagram.com/reel/abc/", res)
        self.assertEqual(embed.title, "Video by marvelstudios")
        self.assertEqual(embed.description, "He used to be different.")
        self.assertIn("Type: Reel", embed.footer.text)
        self.assertIn("7.4M", embed.footer.text)
        self.assertIn("1.2M", embed.footer.text)
        self.assertIn("Shares: N/A", embed.footer.text)

    async def test_fetch_reddit_oembed_parses_json(self) -> None:
        class _JsonResp:
            status = 200

            async def json(self, content_type=None):
                return {"title": "Cool post", "thumbnail_url": "https://i.redd.it/x.jpg"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _JsonSess:
            def get(self, _url: str, params=None):
                return _JsonResp()

        data = await fetch_reddit_oembed(_JsonSess(), "https://www.reddit.com/r/aww/comments/1/")
        self.assertEqual(data["title"], "Cool post")
        self.assertEqual(data["thumbnail_url"], "https://i.redd.it/x.jpg")

    def test_extract_og_image_url(self) -> None:
        html_doc = '<meta property="og:image" content="https://example.com/a.jpg?w=10&amp;h=20">'
        self.assertEqual(extract_og_image_url(html_doc), "https://example.com/a.jpg?w=10&h=20")

    async def test_download_image_enforces_size_cap_in_chunks(self) -> None:
        ok_resp = _FakeResponse(
            200,
            {"Content-Type": "image/png"},
            [b"abc", b"def"],
        )
        ok_res = await download_image(_FakeSession(ok_resp), "https://example.com/a.png", max_bytes=10)
        self.assertEqual(ok_res, (b"abcdef", ".png"))

        too_big_chunks = _FakeResponse(
            200,
            {"Content-Type": "image/jpeg"},
            [b"123456", b"789012"],
        )
        self.assertIsNone(
            await download_image(_FakeSession(too_big_chunks), "https://example.com/b.jpg", max_bytes=10)
        )

        too_big_header = _FakeResponse(
            200,
            {"Content-Type": "image/jpeg", "Content-Length": "99999999"},
            [b"123"],
        )
        self.assertIsNone(
            await download_image(_FakeSession(too_big_header), "https://example.com/c.jpg", max_bytes=10)
        )


    def test_reddit_cooldown_blocks_rapid_repeat(self) -> None:
        now = [100.0]
        cfg = load_config(
            env={"DISCORD_TOKEN": "dummy", "IG_COOLDOWN_SECONDS": "15"},
            require_token=True,
            load_dotenv_file=False,
        )
        handler = SocialHandler(cfg, time_fn=lambda: now[0])
        self.assertTrue(handler._check_reddit_cooldown(42))
        self.assertFalse(handler._check_reddit_cooldown(42))
        now[0] += 16.0
        self.assertTrue(handler._check_reddit_cooldown(42))


if __name__ == "__main__":
    unittest.main()
