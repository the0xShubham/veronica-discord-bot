"""Instagram and Reddit link handling for allowed servers."""

from __future__ import annotations

import asyncio
import html
import io
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import aiohttp
import discord

from config import BotConfig
from permissions import is_allowed_guild

logger = logging.getLogger("veronica.social")

SOCIAL_LINK_RE = re.compile(
    r"https?://(?:[a-z0-9-]+\.)?(?:instagram\.com|reddit\.com|redd\.it)/[^\s]+",
    re.IGNORECASE,
)
OG_IMAGE_RE = re.compile(
    r'<meta\s+[^>]*property=["\']og:image["\'][^>]*content=["\']([^"\']+)',
    re.IGNORECASE,
)
OG_IMAGE_RE_REVERSED = re.compile(
    r'<meta\s+[^>]*content=["\']([^"\']+)["\'][^>]*property=["\']og:image["\']',
    re.IGNORECASE,
)

EMBED_CHECK_ATTEMPTS = 3
EMBED_CHECK_DELAY = 3.0
REDDIT_EMBED_WAIT_SECONDS = 2.5
CHUNK_SIZE = 64 * 1024
REDDIT_USER_AGENT = "VeronicaDiscordBot/1.0 (private server link preview helper)"


def extract_social_url(content: str) -> tuple[str, str] | None:
    """Return `(platform, url)` if `content` contains an Instagram or Reddit link."""
    match = SOCIAL_LINK_RE.search(content)
    if not match:
        return None
    url = match.group(0).rstrip(".,)>]\"'")
    host = urlsplit(url).netloc.lower()
    platform = "Instagram" if "instagram.com" in host else "Reddit"
    return platform, url


def embed_fixer_url(url: str, domain: str = "www.ddinstagram.com") -> str:
    """Build an embed-fixer link using only the URL path (dropping query parameters)."""
    clean_domain = domain.strip().removeprefix("https://").removeprefix("http://").strip("/")
    clean_domain = clean_domain or "www.ddinstagram.com"
    path = urlsplit(url).path or "/"
    return f"https://{clean_domain}{path}"


def extract_og_image_url(page_html: str) -> str | None:
    """Extract and unescape the Open Graph `og:image` URL from HTML."""
    match = OG_IMAGE_RE.search(page_html) or OG_IMAGE_RE_REVERSED.search(page_html)
    if not match:
        return None
    return html.unescape(match.group(1)).strip() or None


_REDDIT_ICON_HOSTS = ("redditstatic.com", "styles.redditmedia.com")


def _is_generic_reddit_icon(url: str | None) -> bool:
    if not url:
        return True
    lower = url.lower()
    return any(host in lower for host in _REDDIT_ICON_HOSTS)


def has_usable_discord_embed(
    embeds: list[discord.Embed],
    *,
    require_video: bool = False,
    allow_thumbnail: bool = True,
    ignore_reddit_icons: bool = False,
) -> bool:
    """Return True if Discord produced usable media inside `embeds`."""
    for embed in embeds:
        if embed.video and embed.video.url:
            return True
        if not require_video:
            if embed.image and embed.image.url:
                return True
            if allow_thumbnail and embed.thumbnail and embed.thumbnail.url:
                if ignore_reddit_icons and _is_generic_reddit_icon(embed.thumbnail.url):
                    continue
                return True
    return False


async def download_image(
    session: aiohttp.ClientSession,
    image_url: str,
    max_bytes: int,
) -> tuple[bytes, str] | None:
    """Stream an image in chunks, enforcing `max_bytes` before buffering the full payload."""
    try:
        async with session.get(image_url) as response:
            content_type = response.headers.get("Content-Type", "").lower()
            if response.status != 200 or not content_type.startswith("image/"):
                return None

            content_length = response.headers.get("Content-Length")
            if content_length and content_length.isdigit() and int(content_length) > max_bytes:
                return None

            buf = bytearray()
            async for chunk in response.content.iter_chunked(CHUNK_SIZE):
                if len(buf) + len(chunk) > max_bytes:
                    return None
                buf.extend(chunk)
    except aiohttp.ClientError:
        return None

    if not buf:
        return None

    extension = ".jpg"
    if "png" in content_type:
        extension = ".png"
    elif "gif" in content_type:
        extension = ".gif"
    elif "webp" in content_type:
        extension = ".webp"
    return bytes(buf), extension


async def fetch_og_image(
    session: aiohttp.ClientSession,
    page_url: str,
    max_bytes: int,
) -> tuple[bytes, str] | None:
    """Fetch a page's HTML and stream its `og:image` within `max_bytes`."""
    try:
        async with session.get(page_url, allow_redirects=True) as response:
            if response.status != 200:
                return None
            # Cap HTML read to 1 MB to avoid huge pages.
            raw_html = await response.content.read(1024 * 1024)
            page = raw_html.decode("utf-8", errors="ignore")
    except aiohttp.ClientError:
        return None

    og_url = extract_og_image_url(page)
    if not og_url:
        return None
    return await download_image(session, og_url, max_bytes=max_bytes)


def _probe_duration_seconds(path: Path) -> float:
    """Return video duration in seconds via ffprobe, or a safe fallback."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 30.0
    try:
        out = subprocess.check_output(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            stderr=subprocess.DEVNULL,
            timeout=10,
            text=True,
        ).strip()
        val = float(out)
        return val if val > 0.5 else 30.0
    except (subprocess.SubprocessError, ValueError, OSError):
        return 30.0


def compress_video_to_limit(src: Path, max_bytes: int) -> Path | None:
    """Re-encode an oversized video with ffmpeg so it fits under `max_bytes`."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or max_bytes <= 256 * 1024:
        return None
    duration = _probe_duration_seconds(src)
    target_bytes = int(max_bytes * 0.88)
    total_kbps = max(200, int((target_bytes * 8) / duration / 1000))
    audio_kbps = min(96, max(48, total_kbps // 5))
    video_kbps = max(120, total_kbps - audio_kbps)
    dst = src.with_name(f"{src.stem}_fit.mp4")
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(src),
        "-vf",
        "scale='min(720,iw)':-2",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-b:v",
        f"{video_kbps}k",
        "-maxrate",
        f"{video_kbps}k",
        "-bufsize",
        f"{video_kbps * 2}k",
        "-c:a",
        "aac",
        "-b:a",
        f"{audio_kbps}k",
        "-movflags",
        "+faststart",
        "-fs",
        str(max_bytes - 65536),
        str(dst),
    ]
    try:
        subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=45,
            check=False,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if dst.is_file() and 0 < dst.stat().st_size <= max_bytes:
        return dst
    return None


@dataclass(frozen=True)
class MediaDownloadResult:
    """Downloaded media files plus extracted post metadata."""

    files: list[Path] = field(default_factory=list)
    title: str = ""
    caption: str = ""
    post_type: str = "Post"
    author: str = ""
    likes: int | None = None
    views: int | None = None
    shares: int | None = None


def detect_post_type(platform: str, url: str, file_count: int = 1) -> str:
    """Detect human-readable post type (Reel, Story, Carousel, IGTV, Video, Post)."""
    path = urlsplit(url).path.lower()
    if platform == "Instagram":
        if "/reel" in path:
            return "Reel"
        if "/stories/" in path:
            return "Story"
        if "/tv/" in path:
            return "IGTV"
        if file_count > 1:
            return "Carousel"
        return "Post"
    if file_count > 1:
        return "Gallery"
    return "Video"


def format_count(value: int | None) -> str:
    """Format engagement numbers compactly (e.g. 7355442 -> 7.4M), or N/A."""
    if value is None:
        return "N/A"
    if value >= 1_000_000_000:
        s = f"{value / 1_000_000_000:.1f}"
        return f"{s[:-2] if s.endswith('.0') else s}B"
    if value >= 1_000_000:
        s = f"{value / 1_000_000:.1f}"
        return f"{s[:-2] if s.endswith('.0') else s}M"
    if value >= 1_000:
        s = f"{value / 1_000:.1f}"
        return f"{s[:-2] if s.endswith('.0') else s}K"
    return str(value)


def build_media_embed(
    platform: str,
    url: str,
    result: MediaDownloadResult,
) -> discord.Embed:
    """Build a sleek metadata embed with title, caption, post type, likes, views, and shares."""
    post_type = result.post_type or "Post"
    title_text = (result.title or f"{platform} {post_type}").strip()
    if len(title_text) > 250:
        title_text = title_text[:247].rstrip() + "..."

    caption_text = result.caption.strip()
    if caption_text == title_text:
        caption_text = ""
    elif len(caption_text) > 600:
        caption_text = caption_text[:597].rstrip() + "..."

    embed = discord.Embed(
        title=title_text,
        description=caption_text or None,
        url=url,
        color=0x8B5CF6,
    )
    author_parts = [platform, post_type]
    if result.author:
        author_parts.append(result.author[:100])
    embed.set_author(name=" • ".join(author_parts))

    stats = (
        f"Type: {post_type}  •  "
        f"❤️ Likes: {format_count(result.likes)}  •  "
        f"👁️ Views: {format_count(result.views)}  •  "
        f"🔁 Shares: {format_count(result.shares)}"
    )
    embed.set_footer(text=stats)
    return embed


def ytdlp_download_with_info_sync(
    url: str,
    outdir: str,
    *,
    max_upload_bytes: int,
    cookies_file: str = "",
    max_items: int = 4,
    platform: str = "Instagram",
) -> MediaDownloadResult:
    """Run blocking `yt-dlp` download inside a worker thread and return files + metadata.

    Never logs cookie file contents.
    """
    import yt_dlp  # imported lazily so the bot still runs if yt-dlp is not installed

    download_cap = max(max_upload_bytes * 6, 48 * 1024 * 1024)
    fmt = (
        f"best[ext=mp4][filesize<={max_upload_bytes}]/"
        f"bestvideo[ext=mp4][filesize<={max_upload_bytes}]+bestaudio[ext=m4a]/"
        "best[ext=mp4]/bestvideo+bestaudio/best"
    )
    opts: dict[str, object] = {
        "outtmpl": str(Path(outdir) / "%(id)s_%(autonumber)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": False,
        "playlist_items": f"1-{max_items}",
        "max_filesize": download_cap,
        "merge_output_format": "mp4",
        "socket_timeout": 20,
        "retries": 1,
        "format": fmt,
    }
    if cookies_file and os.path.isfile(cookies_file):
        opts["cookiefile"] = cookies_file

    info: dict | None = None
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)

    files = sorted(
        p
        for p in Path(outdir).iterdir()
        if p.is_file() and not p.name.endswith((".part", ".ytdl"))
    )
    kept: list[Path] = []
    total = 0
    for path in files:
        size = path.stat().st_size
        chosen = path
        if size > max_upload_bytes and path.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv"}:
            compressed = compress_video_to_limit(path, max_upload_bytes)
            if compressed is not None:
                chosen = compressed
                size = compressed.stat().st_size
        if 0 < size <= max_upload_bytes and total + size <= max_upload_bytes:
            kept.append(chosen)
            total += size
        if len(kept) >= max_items:
            break

    def _opt_int(key: str) -> int | None:
        if not isinstance(info, dict):
            return None
        val = info.get(key)
        return int(val) if isinstance(val, (int, float)) else None

    author = ""
    title = ""
    caption = ""
    if isinstance(info, dict):
        author = str(info.get("uploader") or info.get("channel") or "").strip()
        title = str(info.get("title") or "").strip()
        caption = str(info.get("description") or "").replace("\xa0", " ").strip()

    post_type = detect_post_type(platform, url, len(kept))
    return MediaDownloadResult(
        files=kept,
        title=title or f"{platform} {post_type}",
        caption=caption,
        post_type=post_type,
        author=author,
        likes=_opt_int("like_count"),
        views=_opt_int("view_count"),
        shares=_opt_int("repost_count"),
    )


def ytdlp_download_sync(
    url: str,
    outdir: str,
    *,
    max_upload_bytes: int,
    cookies_file: str = "",
    max_items: int = 4,
) -> list[Path]:
    """Run blocking `yt-dlp` download inside a worker thread.

    Never logs cookie file contents.
    """
    return ytdlp_download_with_info_sync(
        url,
        outdir,
        max_upload_bytes=max_upload_bytes,
        cookies_file=cookies_file,
        max_items=max_items,
    ).files


class RedditMediaProvider(Protocol):
    """Interface allowing future OAuth Reddit provider swap-in without rewriting handlers."""

    async def fetch_image(self, url: str, max_bytes: int) -> tuple[bytes, str] | None: ...


async def resolve_redirect_url(session: aiohttp.ClientSession, url: str) -> str:
    """Resolve short/share links (e.g. redd.it or /s/ share links) to canonical URLs."""
    try:
        async with session.get(url, allow_redirects=True) as resp:
            if resp.status < 400:
                return str(resp.url)
    except aiohttp.ClientError:
        pass
    return url


async def fetch_reddit_oembed(
    session: aiohttp.ClientSession,
    post_url: str,
) -> dict[str, str]:
    """Fetch public no-key metadata from Reddit's official oEmbed endpoint."""
    try:
        async with session.get(
            "https://www.reddit.com/oembed",
            params={"url": post_url},
        ) as resp:
            if resp.status != 200:
                return {}
            data = await resp.json(content_type=None)
            if isinstance(data, dict):
                return {
                    k: str(v)
                    for k, v in data.items()
                    if isinstance(v, (str, int, float))
                }
    except (aiohttp.ClientError, ValueError):
        pass
    return {}


class NoKeyRedditProvider:
    """No-key Reddit preview fetcher using public HTML `og:image` and official oEmbed."""

    def __init__(self, user_agent: str = REDDIT_USER_AGENT) -> None:
        self.user_agent = user_agent

    async def resolve_post_url(self, url: str) -> str:
        parts = urlsplit(url)
        if "redd.it" in parts.netloc.lower() or "/s/" in parts.path.lower():
            timeout = aiohttp.ClientTimeout(total=10)
            headers = {"User-Agent": self.user_agent}
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                return await resolve_redirect_url(session, url)
        return url

    async def fetch_image(self, url: str, max_bytes: int) -> tuple[bytes, str] | None:
        timeout = aiohttp.ClientTimeout(total=15)
        headers = {"User-Agent": self.user_agent}
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            target_url = await resolve_redirect_url(session, url) if (
                "redd.it" in url.lower() or "/s/" in url.lower()
            ) else url

            result = await fetch_og_image(session, target_url, max_bytes=max_bytes)
            if result is not None:
                return result

            parts = urlsplit(target_url)
            if parts.netloc.lower() in {"www.reddit.com", "reddit.com", "m.reddit.com"}:
                old_url = f"https://old.reddit.com{parts.path}"
                old_res = await fetch_og_image(session, old_url, max_bytes=max_bytes)
                if old_res is not None:
                    return old_res

            # Official public no-key oEmbed fallback for thumbnail/preview images
            oembed = await fetch_reddit_oembed(session, target_url)
            thumb_url = oembed.get("thumbnail_url")
            if thumb_url:
                return await download_image(session, thumb_url, max_bytes=max_bytes)
            return None


class SocialHandler:
    """Coordinates Instagram and Reddit link expansion in allowed servers."""

    def __init__(
        self,
        config: BotConfig,
        *,
        reddit_provider: RedditMediaProvider | None = None,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.reddit_provider = reddit_provider or NoKeyRedditProvider()
        self._time_fn = time_fn
        self._download_semaphore = asyncio.Semaphore(1)
        self._ig_last_use: dict[int, float] = {}
        self._reddit_last_use: dict[int, float] = {}
        self._ytdlp_missing_logged = False

    def _check_user_cooldown(self, bucket: dict[int, float], user_id: int) -> bool:
        now = self._time_fn()
        last = bucket.get(user_id)
        if last is not None and (now - last) < self.config.ig_cooldown_seconds:
            return False
        bucket[user_id] = now
        return True

    def _check_ig_cooldown(self, user_id: int) -> bool:
        return self._check_user_cooldown(self._ig_last_use, user_id)

    def _check_reddit_cooldown(self, user_id: int) -> bool:
        return self._check_user_cooldown(self._reddit_last_use, user_id)

    async def _run_ytdlp(
        self, url: str, tmpdir: str, *, use_ig_cookies: bool, platform: str = "Instagram"
    ) -> MediaDownloadResult:
        if platform == "Instagram" and use_ig_cookies:
            cookies = self.config.effective_ig_cookies_file
        elif platform == "Reddit":
            cookies = self.config.effective_reddit_cookies_file
        else:
            cookies = ""
        try:
            async with self._download_semaphore:
                result = await asyncio.wait_for(
                    asyncio.to_thread(
                        ytdlp_download_with_info_sync,
                        url,
                        tmpdir,
                        max_upload_bytes=self.config.max_upload_bytes,
                        cookies_file=cookies,
                        max_items=4,
                        platform=platform,
                    ),
                    timeout=self.config.ig_download_timeout,
                )
                if not result.files:
                    logger.warning(
                        "yt-dlp produced 0 files under %.1f MB limit",
                        self.config.max_upload_mb,
                    )
                return result
        except ImportError:
            if not self._ytdlp_missing_logged:
                logger.warning(
                    "yt-dlp is not installed; video/carousel fallback is disabled. "
                    "Install with: pip install -U \"yt-dlp[default,curl-cffi]\""
                )
                self._ytdlp_missing_logged = True
        except asyncio.TimeoutError:
            logger.warning("yt-dlp download timed out after %.0fs", self.config.ig_download_timeout)
        except Exception as exc:  # yt-dlp raises varied extractor/network exceptions
            hint = ""
            if platform == "Instagram" and not (cookies and os.path.isfile(cookies)):
                hint = " (IG_COOKIES_FILE is not set or file not found)"
            elif platform == "Reddit" and not (cookies and os.path.isfile(cookies)):
                hint = " (REDDIT_COOKIES_FILE is not set or file not found)"
            elif "ffmpeg" in str(exc).lower():
                hint = " (ffmpeg is not installed for merging video+audio)"
            summary = str(exc).splitlines()[0][:160] if str(exc) else ""
            logger.warning(
                "yt-dlp download failed: %s%s (%s)",
                type(exc).__name__,
                hint,
                summary or "no details",
            )
        return MediaDownloadResult()

    async def _dd_embed_worked(self, reply: discord.Message, is_reel: bool) -> bool:
        for _ in range(EMBED_CHECK_ATTEMPTS):
            await asyncio.sleep(EMBED_CHECK_DELAY)
            try:
                reply = await reply.channel.fetch_message(reply.id)
            except discord.HTTPException:
                return False
            if has_usable_discord_embed(reply.embeds, require_video=is_reel):
                return True
        return False

    async def _send_plain_link_embed(self, message: discord.Message, platform: str, url: str) -> None:
        embed = discord.Embed(
            description=f"[{platform} post]({url})",
            url=url,
            color=0x8B5CF6,
        )
        await message.reply(
            embed=embed,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def handle_instagram(self, message: discord.Message, url: str) -> None:
        """Order: (1) ddinstagram -> (2) 3x3s check -> (3) yt-dlp -> (4) plain link embed."""
        if not self._check_ig_cooldown(message.author.id):
            return

        is_reel = "/reel" in urlsplit(url).path.lower()

        if self.config.ig_use_embed_fixer:
            async with message.channel.typing():
                dd_reply = await message.reply(
                    embed_fixer_url(url, self.config.ig_embed_fixer_domain),
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                if await self._dd_embed_worked(dd_reply, is_reel):
                    return
                try:
                    await dd_reply.delete()
                except discord.HTTPException:
                    pass

        tmpdir = tempfile.mkdtemp(prefix="igdl_")
        try:
            async with message.channel.typing():
                result = await self._run_ytdlp(
                    url, tmpdir, use_ig_cookies=True, platform="Instagram"
                )
            if result.files:
                await message.reply(
                    embed=build_media_embed("Instagram", url, result),
                    files=[discord.File(str(p)) for p in result.files],
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        await self._send_plain_link_embed(message, "Instagram", url)

    async def _discord_reddit_embed_state(self, message: discord.Message) -> tuple[bool, bool]:
        """Return `(has_video, has_image)` from Discord's own unfurled embeds."""
        def _inspect(embeds: list[discord.Embed]) -> tuple[bool, bool]:
            has_vid = any(bool(e.video and e.video.url) for e in embeds)
            has_img = any(bool(e.image and e.image.url) for e in embeds)
            return has_vid, has_img

        has_vid, has_img = _inspect(message.embeds)
        if has_vid or has_img:
            return has_vid, has_img
        for _ in range(2):
            await asyncio.sleep(2.0)
            try:
                refreshed = await message.channel.fetch_message(message.id)
                has_vid, has_img = _inspect(refreshed.embeds)
                if has_vid or has_img:
                    return has_vid, has_img
            except discord.HTTPException:
                return False, False
        return False, False

    async def handle_reddit(self, message: discord.Message, url: str) -> None:
        """No-key order: Discord embed -> yt-dlp video -> og:image/oEmbed -> plain link embed."""
        if not self._check_reddit_cooldown(message.author.id):
            logger.debug("Reddit cooldown active for user %s", message.author.id)
            return
        has_vid, has_img = await self._discord_reddit_embed_state(message)
        if has_vid:
            logger.info("Reddit: Discord already embedded playable video for %s", url)
            return

        resolved_url = url
        resolve_fn = getattr(self.reddit_provider, "resolve_post_url", None)
        if callable(resolve_fn):
            resolved_url = await resolve_fn(url)

        tmpdir = tempfile.mkdtemp(prefix="rddt_")
        try:
            async with message.channel.typing():
                result = await self._run_ytdlp(
                    resolved_url, tmpdir, use_ig_cookies=False, platform="Reddit"
                )
            if result.files:
                logger.info("Reddit: uploaded %d video/media file(s) via yt-dlp", len(result.files))
                await message.reply(
                    embed=build_media_embed("Reddit", url, result),
                    files=[discord.File(str(p)) for p in result.files],
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        if has_img:
            logger.info("Reddit: Discord already embedded full image (no video) for %s", url)
            return

        image = await self.reddit_provider.fetch_image(
            resolved_url, max_bytes=self.config.max_upload_bytes
        )
        if image:
            logger.info("Reddit: uploaded preview image via og:image/oEmbed")
            image_data, extension = image
            await message.reply(
                content="Reddit:",
                file=discord.File(io.BytesIO(image_data), filename=f"reddit{extension}"),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        logger.info("Reddit: all media methods failed, sending plain link embed")
        await self._send_plain_link_embed(message, "Reddit", url)

    async def handle_message(self, message: discord.Message) -> bool:
        """Handle social media links in allowed guilds. Return True if a link was processed."""
        if message.author.bot or message.guild is None:
            return False
        if not is_allowed_guild(message.guild.id, self.config.allowed_guild_ids):
            return False

        extracted = extract_social_url(message.content)
        if not extracted:
            return False

        platform, url = extracted
        if platform == "Instagram":
            await self.handle_instagram(message, url)
        else:
            await self.handle_reddit(message, url)
        return True
