import yt_dlp
from concurrent import futures
import argparse
import os
import json
import re
import requests
import time
import random
import threading
from typing import Optional, Dict, Any
from datetime import datetime
import urllib3

# Rich library imports for enhanced terminal output
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich import box

# Disable SSL warnings for image downloads (TikTok CDN certificate issues)
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Initialize rich console
console = Console()


class SuppressLogger:
    """Custom logger to suppress yt-dlp error messages during metadata extraction"""
    def debug(self, msg):
        pass
    
    def info(self, msg):
        pass
    
    def warning(self, msg):
        pass
    
    def error(self, msg):
        # Suppress "No video formats found" errors - these are benign
        if "No video formats found" not in msg:
            pass  # Could log other errors if needed


def get_random_user_agent() -> str:
    """Return a random fallback User-Agent — delegates to the plugin's single source.

    This used to keep its OWN (staler: Chrome 120 + Firefox/Safari) copy of the UA list.
    The canonical list lives in ``navig_download.anti_detect``; every UA the downloader
    sets here is anyway stripped by ``apply_anti_detect`` when curl_cffi impersonation is
    active, so this only matters in the no-curl_cffi fallback — where one current, common
    Chrome UA is the least-suspicious choice.
    """
    from navig_download.anti_detect import random_user_agent  # noqa: PLC0415

    return random_user_agent()


def _harden(ydl_opts: Dict[str, Any], *, use_session: bool = True) -> Dict[str, Any]:
    """Add a real Chrome TLS/JA3 identity (impersonate) + env proxy/cookies to yt-dlp opts.

    Shared with the metadata/comments engine (``navig_download.anti_detect``). When
    ``curl_cffi`` is present this sets ``impersonate="chrome"`` — the single biggest
    anti-detection win — and lets curl_cffi own a coherent UA/sec-ch-ua; otherwise the
    existing rotating UA stays. Degrades gracefully if the helper import fails.
    """
    try:
        from navig_download.anti_detect import apply_anti_detect, resolve_fetch_defaults
    except Exception:  # noqa: BLE001 — never let hardening break a download
        return ydl_opts
    # use_session carries the CLI's --anon through: the vaulted session now reaches
    # the yt-dlp path, so an explicit "browse anonymously" has to be honoured here
    # too, not just on the browser tier where it always was.
    proxy, cookiefile, cfb = resolve_fetch_defaults(use_session=use_session)
    return apply_anti_detect(ydl_opts, proxy=proxy, cookiefile=cookiefile,
                             cookiesfrombrowser=cfb, impersonate=True)


def sanitize_username(username: str) -> str:
    """Reduce a username to a filesystem-safe path segment.

    The result is used as a directory name (``os.path.join(output_dir, name)`` +
    ``os.makedirs``), so it must not contain a path separator or traverse: a stray
    ``/``, ``\\`` or ``..`` would create/write OUTSIDE the output dir. Strips the
    ``@`` prefix + whitespace, reduces to ``[A-Za-z0-9_.@-]`` (a superset of real
    TikTok handles — a no-op for legit input), and neutralises leading/trailing
    dots so ``..`` / ``.`` can't survive as a segment.
    """
    if not username or not username.strip():
        raise ValueError("Username cannot be empty")
    cleaned = re.sub(r"[^\w.@-]+", "_", username.strip().lstrip("@")).strip("_.")
    if not cleaned:
        raise ValueError(f"Username has no filesystem-safe characters: {username!r}")
    return cleaned


def sanitize_video_id(segment: str) -> str:
    r"""Reduce a URL's last path segment to a filesystem-safe file stem.

    It becomes ``<folder>/<video_id>.%(ext)s`` in yt-dlp's outtmpl, and the URL is
    split on ``/`` only — so on Windows a segment like ``C:\x`` or ``\x`` is an
    absolute path that ``os.path.join`` lets replace the folder, and ``..\`` still
    traverses. Same character class as :func:`sanitize_username`, minus ``@``.
    """
    cleaned = re.sub(r"[^\w.-]+", "_", (segment or "").split("?")[0]).strip("_.")
    return cleaned or "video"


def detect_post_type(entry: Dict[str, Any]) -> str:
    """
    Detect the type of TikTok post based on available formats
    
    Args:
        entry: Video entry from yt-dlp extraction
        
    Returns:
        One of: 'video', 'audio_only', 'images', 'unknown'
    """
    formats = entry.get('formats', [])
    
    if not formats:
        return 'unknown'
    
    # Check if any format has a video codec
    has_video = any(
        f.get('vcodec') and f.get('vcodec') != 'none' 
        for f in formats
    )
    
    # Check if any format has an audio codec
    has_audio = any(
        f.get('acodec') and f.get('acodec') != 'none'
        for f in formats
    )
    
    # Check for slideshow posts (have thumbnails but no video)
    # TikTok slideshows/photo carousels only provide audio track via yt-dlp
    thumbnails = entry.get('thumbnails', [])
    has_thumbnails = len(thumbnails) > 0
    
    if has_video:
        return 'video'
    elif has_audio and not has_video and has_thumbnails:
        # Slideshow post (photo carousel) - has audio + thumbnails but no video
        return 'images'
    elif has_audio and not has_video:
        # Pure audio post (rare)
        return 'audio_only'
    else:
        return 'unknown'


def extract_metadata(entry: Dict[str, Any]) -> Dict[str, Any]:
    """
    Extract relevant metadata from a TikTok post

    Args:
        entry: Video entry from yt-dlp extraction

    Returns:
        Dictionary with post metadata
    """
    return {
        'id': entry.get('id'),
        'title': entry.get('title'),
        'description': entry.get('description'),
        'duration': entry.get('duration'),
        'view_count': entry.get('view_count'),
        'like_count': entry.get('like_count'),
        'comment_count': entry.get('comment_count'),
        'timestamp': entry.get('timestamp'),
        'upload_date': entry.get('upload_date'),
        'uploader': entry.get('uploader'),
        'uploader_id': entry.get('uploader_id'),
        'webpage_url': entry.get('webpage_url'),
        'post_type': detect_post_type(entry),
        'thumbnails': [
            {
                'url': t.get('url'),
                'width': t.get('width'),
                'height': t.get('height')
            }
            for t in entry.get('thumbnails', [])
        ]
    }


def should_download_post(post_type: str, content_filter: str) -> bool:
    """
    Determine if a post should be downloaded based on content filter

    Args:
        post_type: Type of post ('video', 'audio_only', 'images', 'unknown')
        content_filter: Content type filter ('all', 'video-only', 'audio-only', 'images-only', 'metadata-only')

    Returns:
        True if post should be downloaded
    """
    if content_filter == 'all':
        return True
    elif content_filter == 'video-only':
        return post_type == 'video'
    elif content_filter == 'audio-only':
        return post_type == 'audio_only'
    elif content_filter == 'images-only':
        return post_type == 'images'
    elif content_filter == 'metadata-only':
        return False  # Don't download any media
    return False


def download_image_from_url(url: str, output_path: str) -> bool:
    """
    Download an image from a URL and save it to the specified path

    Args:
        url: Image URL to download
        output_path: Full path where the image should be saved

    Returns:
        True if download successful, False otherwise
    """
    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        }
        response = requests.get(url, headers=headers, timeout=30, stream=True)
        response.raise_for_status()

        # Create directory if it doesn't exist
        os.makedirs(os.path.dirname(output_path), exist_ok=True)

        with open(output_path, 'wb') as f:
            for chunk in response.iter_content(chunk_size=8192):
                f.write(chunk)

        return True
    except Exception as e:
        console.print(f"    [red]✗[/red] Error downloading image: {e}")
        return False


def apply_rate_limit(args, delay_min, delay_max):
    """Apply rate limiting delay with random jitter"""
    if args.no_rate_limit:
        return

    delay = random.uniform(delay_min, delay_max)
    time.sleep(delay)


def download_from_url(link: str, watermark: bool, args, delay_min, delay_max) -> bool:
    """Download a single TikTok video from URL. True when a file actually landed.

    The return value is what lets ``download_urls`` report a real count. It used
    to say ``ok=True`` and ``count=len(urls)`` no matter what, so a batch where
    EVERY url failed still reported total success — the caller had no way to
    know, because this function reported nothing.

    A skip counts as False (nothing was fetched) without being an error, which
    is why the caller reports a count rather than a pass/fail verdict.
    """
    link = link.strip()
    if not link or not link.startswith("http"):
        return False

    # Apply rate limiting before download
    apply_rate_limit(args, delay_min, delay_max)

    # Bound before the try so the browser rescue below knows where to put the
    # file. An exception raised before the URL is parsed leaves this None, which
    # correctly disables the rescue — we would have nowhere to write.
    folder_name = None

    try:
        # A share link (vm.tiktok.com/XXXX) carries NO path, so the parse below
        # reads '' for the username and dies "Username cannot be empty" before a
        # single byte is fetched — on the exact link format the TikTok app hands
        # you. `fetch_file` has always resolved first; the batch path never did.
        # Best-effort by contract: an unresolvable link comes back unchanged.
        from navig_download.tiktok.engine import resolve_url

        link = resolve_url(link)

        # Extract username and video ID from URL. sanitize_username makes the
        # segment path-safe so a crafted URL (".../../video/1") can't traverse
        # out of output_dir via os.path.join below.
        parts = link.split("/")
        username = sanitize_username(parts[-3])
        video_id = sanitize_video_id(parts[-1])  # no separator, drive or ".." survives

        # Create folder for user in output directory
        folder_name = os.path.join(args.output_dir, username)
        os.makedirs(folder_name, exist_ok=True)

        # Check if file already exists (skip-existing feature)
        if args.skip_existing:
            for ext in ['mp4', 'webm', 'mkv', 'm4a', 'mp3', 'jpg', 'jpeg']:
                potential_file = os.path.join(folder_name, f"{video_id}.{ext}")
                if os.path.exists(potential_file):
                    console.print(f"[yellow]⊘[/yellow] Skipping: {username}/{video_id} (already exists)")
                    return False

        # Configure yt-dlp options with rate limiting and anti-detection
        ydl_opts = {
            'quiet': False,
            'no_warnings': True,  # Suppress impersonation warnings
            'outtmpl': os.path.join(folder_name, f'{video_id}.%(ext)s'),
            # Retry and error handling
            'retries': 3,
            'fragment_retries': 3,
            'skip_unavailable_fragments': True,
            # HTTP options for anti-detection
            'http_headers': {
                'User-Agent': get_random_user_agent(),
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'en-US,en;q=0.9',
                'Accept-Encoding': 'gzip, deflate',
                'DNT': '1',
                'Connection': 'keep-alive',
                'Upgrade-Insecure-Requests': '1',
            },
        }

        # Add rate limiting options only if enabled (prevents type comparison errors)
        if not args.no_rate_limit:
            ydl_opts['sleep_interval'] = 1
            ydl_opts['max_sleep_interval'] = 3
            ydl_opts['sleep_interval_requests'] = 1

        # Add throttle rate if specified
        if args.throttle_rate and not args.no_rate_limit:
            ydl_opts['ratelimit'] = args.throttle_rate

        # Format selection: prefer video formats, download audio if that's all available
        if watermark:
            ydl_opts['format'] = 'download/best'
        else:
            # Prefer video formats (mp4 with video codec), fallback to best available
            ydl_opts['format'] = 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best'

        with yt_dlp.YoutubeDL(_harden(ydl_opts, use_session=getattr(args, "use_session", True))) as ydl:
            info = ydl.extract_info(link, download=True)
            title = info.get('title', 'Unknown')
            console.print(f"[green]✓[/green] Downloaded: {username}/{video_id} - {title}")

            # Save metadata if requested
            if args.save_metadata:
                metadata_dir = os.path.join(folder_name, "metadata")
                os.makedirs(metadata_dir, exist_ok=True)
                metadata_file = os.path.join(metadata_dir, f"{video_id}.json")
                with open(metadata_file, 'w', encoding='utf-8') as f:
                    json.dump({
                        'id': info.get('id'),
                        'title': info.get('title'),
                        'description': info.get('description'),
                        'duration': info.get('duration'),
                        'view_count': info.get('view_count'),
                        'like_count': info.get('like_count'),
                        'comment_count': info.get('comment_count'),
                        'upload_date': info.get('upload_date'),
                        'uploader': info.get('uploader'),
                        'uploader_id': info.get('uploader_id'),
                        'webpage_url': info.get('webpage_url'),
                        'ext': info.get('ext'),
                        'format': info.get('format'),
                        'resolution': f"{info.get('width')}x{info.get('height')}" if info.get('width') else None,
                        'filesize': info.get('filesize'),
                    }, f, indent=4, ensure_ascii=False)

    except Exception as e:
        # A browser carrying the vaulted session reads posts yt-dlp cannot see at
        # all — measured on a live age-gated post. The bot's buttons already
        # escalate through engine.fetch_file; without this the CLI batch was the
        # one surface where a login could not help, so `navig tt download` failed
        # on exactly the posts the operator logged in for.
        if _browser_rescue_batch(link, folder_name, watermark, args):
            return True
        console.print(f"[red]✗[/red] Error: {link} - {str(e)}")
        # Beside the downloads, not in the shell's cwd. This was a bare "logs",
        # so `navig tt download` created a logs/ folder wherever the operator
        # happened to be standing — scattering error logs across unrelated
        # directories and, worse, splitting one batch's failures across several
        # of them if the cwd ever differed. output_dir is the directory the
        # operator actually chose for this batch's output.
        log_dir = os.path.join(getattr(args, "output_dir", None) or ".", "logs")
        error_log = os.path.join(log_dir, "errors.txt")
        # Best-effort: an unusable --out (a regular file, no write permission) fails
        # here for the same reason the download did, and an exception escaping this
        # handler aborts the whole batch through the worker pool's `list(map(...))`.
        try:
            os.makedirs(log_dir, exist_ok=True)
            with open(error_log, 'a', encoding='utf-8') as error:
                error.write(f"{link} - {str(e)}\n")
        except OSError as log_exc:
            console.print(f"[yellow]⚠[/yellow] Couldn't write {error_log}: {log_exc}")
        return False
    return True


#: The batch runs its URLs through a thread pool, so without this every worker
#: that hits a gated post launches its own browser — `--workers 10` on a gated
#: batch would mean ten concurrent Camoufox instances, each with its own profile
#: and child tree. The rescue is the rare path by construction, so serialising
#: it costs almost nothing and removes a way to run the machine out of memory.
_RESCUE_LOCK = threading.Lock()

#: The CLI batch is not bound by the daemon's memory budget that sets the browser
#: tier's shared 80 MB default, and nothing on the command line can raise it — so
#: without its own ceiling a gated post between 80 and 300 MB, which this rescue
#: used to land, failed. Serialised by :data:`_RESCUE_LOCK`, so one at a time.
CLI_RESCUE_MAX_BYTES = 300 * 1024 * 1024


def _browser_rescue_batch(link: str, folder_name: Optional[str], watermark: bool,
                          args) -> bool:
    """Last-resort browser download for one batch item. True if it landed.

    False on **any** failure, so the caller still prints and logs the original
    yt-dlp error — the one that was actually diagnosed. Off entirely when the
    caller asked to browse anonymously *and* has no session to offer, and never
    allowed to raise: one rescued post must never abort a batch.

    Serialised across workers — see :data:`_RESCUE_LOCK`.
    """
    if not folder_name or not getattr(args, "browser_fallback", True):
        return False
    try:
        from navig_download.tiktok.browser_video import fetch_video_sync

        os.makedirs(folder_name, exist_ok=True)
        with _RESCUE_LOCK:
            path = fetch_video_sync(
                link, dest_dir=folder_name, watermark=watermark,
                session_host=("tiktok.com" if getattr(args, "use_session", True) else None),
                max_bytes=CLI_RESCUE_MAX_BYTES,
            )
        console.print(f"[green]✓[/green] Downloaded via browser: {os.path.basename(path)}")
        if getattr(args, "save_metadata", False):
            _save_rescue_metadata(link, folder_name, path)
        return True
    except Exception as exc:  # noqa: BLE001 — the original error is the useful one
        import logging

        logging.getLogger(__name__).debug(
            "tiktok batch: browser rescue failed for %s: %s", link, exc)
        return False


def _save_rescue_metadata(link: str, folder_name: str, path: str) -> None:
    """Write ``metadata/<id>.json`` for a browser-rescued post — best-effort.

    The rescue returned before the yt-dlp path's metadata block, so a gated post
    reported as downloaded silently had no per-post JSON even with ``--metadata``
    (the default). The browser tier hands back only the file, so this records
    what is known; a write failure never fails a download that landed.
    """
    try:
        video_id = os.path.splitext(os.path.basename(path))[0]
        metadata_dir = os.path.join(folder_name, "metadata")
        os.makedirs(metadata_dir, exist_ok=True)
        with open(os.path.join(metadata_dir, f"{video_id}.json"), "w", encoding="utf-8") as f:
            json.dump({
                "id": video_id,
                "webpage_url": link,
                "ext": os.path.splitext(path)[1].lstrip(".") or None,
                "filesize": os.path.getsize(path) if os.path.exists(path) else None,
                "source": "browser",
            }, f, indent=4, ensure_ascii=False)
    except OSError as exc:
        import logging

        logging.getLogger(__name__).debug(
            "tiktok batch: rescue metadata not written for %s: %s", link, exc)


def download_user_profile(
    username: str,
    output_dir: str = "downloads",
    max_downloads: Optional[int] = None,
    use_archive: bool = True,
    watermark: bool = False,
    content_type: str = "video-only",
    args = None,
    delay_min: float = 1.0,
    delay_max: float = 3.0
) -> Dict[str, Any]:
    """
    Download content from a TikTok user's profile with filtering options

    Args:
        username: TikTok username
        output_dir: Base output directory
        max_downloads: Maximum items to process
        use_archive: Enable archive tracking
        watermark: Download watermarked versions
        content_type: Type of content to download (all, video-only, audio-only, images-only, metadata-only)
        args: Argument namespace with configuration
        delay_min: Minimum delay between downloads
        delay_max: Maximum delay between downloads

    Returns:
        Dictionary with download results
    """

    clean_username = sanitize_username(username)
    profile_url = f"https://www.tiktok.com/@{clean_username}"
    user_output_dir = os.path.join(output_dir, clean_username)
    os.makedirs(user_output_dir, exist_ok=True)

    # Create subdirectories for organized storage
    videos_dir = os.path.join(user_output_dir, "videos")
    audio_dir = os.path.join(user_output_dir, "audio")
    images_dir = os.path.join(user_output_dir, "images")

    if content_type in ['all', 'video-only']:
        os.makedirs(videos_dir, exist_ok=True)
    if content_type in ['all', 'audio-only']:
        os.makedirs(audio_dir, exist_ok=True)
    if content_type in ['all', 'images-only']:
        os.makedirs(images_dir, exist_ok=True)

    # Display profile download configuration in a panel
    config_text = f"""[cyan]Profile:[/cyan] @{clean_username}
[cyan]URL:[/cyan] {profile_url}
[cyan]Output:[/cyan] {user_output_dir}
[cyan]Content Type:[/cyan] {content_type}
[cyan]Archive:[/cyan] {'Enabled' if use_archive else 'Disabled'}"""

    if max_downloads:
        config_text += f"\n[cyan]Max Downloads:[/cyan] {max_downloads}"

    console.print(Panel(config_text, title="[bold blue]Profile Download Configuration[/bold blue]", border_style="blue", box=box.ROUNDED))
    console.print()

    # First pass: Extract metadata for all posts
    console.print("[bold cyan]Fetching profile information...[/bold cyan]")

    ydl_opts_extract = {
        'quiet': True,
        'no_warnings': True,
        'extract_flat': False,
        'ignoreerrors': True,
        'skip_download': True,  # Don't download, just extract info
        'logger': SuppressLogger(),  # Use custom logger to suppress benign errors
        # Anti-detection headers
        'http_headers': {
            'User-Agent': get_random_user_agent(),
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
        },
    }

    all_metadata = []
    posts_to_download = []

    try:
        with yt_dlp.YoutubeDL(_harden(ydl_opts_extract, use_session=getattr(args, "use_session", True))) as ydl:
            info = ydl.extract_info(profile_url, download=False)

            if not info or 'entries' not in info:
                console.print("[red]✗[/red] No posts found in profile")
                return {'success': False, 'error': 'No posts found'}

            entries = [e for e in info['entries'] if e is not None]
            total_posts = len(entries)

            console.print(f"[green]✓[/green] Found {total_posts} posts in profile\n")

            for entry in entries[:max_downloads] if max_downloads else entries:
                metadata = extract_metadata(entry)
                all_metadata.append(metadata)

                post_type = metadata['post_type']

                # Determine if we should download this post
                if should_download_post(post_type, content_type):
                    posts_to_download.append(entry)

        # Save metadata if requested
        if content_type in ['all', 'metadata-only']:
            metadata_file = os.path.join(user_output_dir, f"{clean_username}_metadata.json")
            with open(metadata_file, 'w', encoding='utf-8') as f:
                json.dump({
                    'profile_username': clean_username,
                    'extraction_date': datetime.now().isoformat(),
                    'total_posts': len(all_metadata),
                    'posts': all_metadata
                }, f, indent=2, ensure_ascii=False)
            console.print(f"[green]✓[/green] Saved metadata for {len(all_metadata)} posts to {metadata_file}\n")

        # If metadata-only, we're done
        if content_type == 'metadata-only':
            return {
                'success': True,
                'username': clean_username,
                'posts_processed': len(all_metadata),
                'metadata_saved': True
            }

        # Download filtered posts
        if not posts_to_download:
            console.print(f"[yellow]⚠[/yellow] No posts match filter '{content_type}'\n")
            return {
                'success': True,
                'username': clean_username,
                'posts_downloaded': 0,
                'message': f'No {content_type} posts found'
            }

        console.print(f"[bold cyan]Downloading {len(posts_to_download)} posts matching '{content_type}' filter...[/bold cyan]\n")

        downloads_completed = 0

        for idx, entry in enumerate(posts_to_download, 1):
            post_type = detect_post_type(entry)
            post_id = entry.get('id', 'unknown')
            title = entry.get('title', 'Untitled')[:50]

            # Handle image posts (slideshows) differently
            if post_type == 'images':
                # Download thumbnail images from slideshow posts
                thumbnails = entry.get('thumbnails', [])
                if thumbnails:
                    # Use the first thumbnail (usually the highest quality)
                    thumbnail_url = thumbnails[0].get('url')
                    if thumbnail_url:
                        # Generate filename
                        safe_title = "".join(c for c in title if c.isalnum() or c in (' ', '-', '_'))[:50].strip()
                        filename = f"{idx:04d}_{safe_title}_{post_id}.jpg"
                        output_path = os.path.join(images_dir, filename)

                        # Skip if file already exists
                        if args and args.skip_existing and os.path.exists(output_path):
                            console.print(f"  [{idx}/{len(posts_to_download)}] [yellow]⊘[/yellow] Skipping: {title}... (already exists)")
                            downloads_completed += 1
                            continue

                        if download_image_from_url(thumbnail_url, output_path):
                            downloads_completed += 1
                            console.print(f"  [{idx}/{len(posts_to_download)}] [green]✓[/green] Downloaded image: {title}... ({post_type})")

                            # Mark in archive if enabled
                            if use_archive:
                                archive_path = os.path.join(user_output_dir, "archive.txt")
                                with open(archive_path, 'a', encoding='utf-8') as f:
                                    f.write(f"tiktok {post_id}\n")
                        else:
                            console.print(f"  [{idx}/{len(posts_to_download)}] [red]✗[/red] Failed to download image: {title}")
                else:
                    console.print(f"  [{idx}/{len(posts_to_download)}] [yellow]⚠[/yellow] No thumbnails available for: {title}")
                continue

            # Handle video and audio posts with yt-dlp
            # Determine output directory based on post type
            if post_type == 'video':
                target_dir = videos_dir
            elif post_type == 'audio_only':
                target_dir = audio_dir
            else:
                target_dir = images_dir

            # Check if file already exists (skip-existing feature)
            if args and args.skip_existing:
                potential_files = [
                    f for f in os.listdir(target_dir) if f.endswith((f'[{post_id}].mp4', f'[{post_id}].m4a', f'[{post_id}].webm'))
                ] if os.path.exists(target_dir) else []
                if potential_files:
                    console.print(f"  [{idx}/{len(posts_to_download)}] [yellow]⊘[/yellow] Skipping: {title}... (already exists)")
                    downloads_completed += 1
                    continue

            # Apply rate limiting between downloads in profile mode
            if idx > 1:  # Skip delay for first download
                apply_rate_limit(args, delay_min, delay_max)

            # Configure download options for this specific post
            ydl_opts_download = {
                'outtmpl': f"{target_dir}/%(autonumber)04d_%(title)s_[%(id)s].%(ext)s",
                'ignoreerrors': False,
                'quiet': False,
                'no_warnings': True,  # Suppress impersonation warnings
                # Retry and error handling
                'retries': 3,
                'fragment_retries': 3,
                # Anti-detection
                'http_headers': {
                    'User-Agent': get_random_user_agent(),
                    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                    'Accept-Language': 'en-US,en;q=0.9',
                },
            }

            # Add rate limiting options only if enabled (prevents type comparison errors)
            if args and not args.no_rate_limit:
                ydl_opts_download['sleep_interval'] = 1
                ydl_opts_download['max_sleep_interval'] = 3

            # Add throttle rate if specified
            if args and args.throttle_rate and not args.no_rate_limit:
                ydl_opts_download['ratelimit'] = args.throttle_rate

            # Format selection based on post type and watermark preference
            if watermark:
                ydl_opts_download['format'] = 'download/best'
            else:
                if post_type == 'video':
                    ydl_opts_download['format'] = 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best'
                elif post_type == 'audio_only':
                    ydl_opts_download['format'] = 'bestaudio/best'
                else:  # images
                    ydl_opts_download['format'] = 'best'

            if use_archive:
                archive_path = os.path.join(user_output_dir, "archive.txt")
                ydl_opts_download['download_archive'] = archive_path

            try:
                with yt_dlp.YoutubeDL(_harden(ydl_opts_download, use_session=getattr(args, "use_session", True))) as ydl:
                    ydl.download([entry.get('webpage_url', entry.get('url'))])
                    downloads_completed += 1
                    console.print(f"  [{idx}/{len(posts_to_download)}] [green]✓[/green] Downloaded: {title}... ({post_type})")
            except Exception as e:
                console.print(f"  [{idx}/{len(posts_to_download)}] [red]✗[/red] Error downloading {post_id}: {e}")
                continue

        # Create summary table
        summary_table = Table(title="Download Summary", box=box.ROUNDED, border_style="green")
        summary_table.add_column("Metric", style="cyan", no_wrap=True)
        summary_table.add_column("Value", style="white")

        summary_table.add_row("Username", f"@{clean_username}")
        summary_table.add_row("Posts Downloaded", f"{downloads_completed}/{len(posts_to_download)}")
        summary_table.add_row("Content Type", content_type)
        summary_table.add_row("Output Directory", user_output_dir)

        console.print()
        console.print(summary_table)
        console.print()

        return {
            'success': True,
            'username': clean_username,
            'posts_downloaded': downloads_completed,
            'posts_total': len(all_metadata),
            'content_type': content_type
        }

    except Exception as e:
        error_str = str(e)
        if "Maximum number of downloads reached" in error_str or "max-downloads" in error_str:
            console.print()
            console.print(Panel(f"[green]✓[/green] Reached maximum download limit: {max_downloads}",
                              title="[bold green]Download Limit Reached[/bold green]",
                              border_style="green",
                              box=box.ROUNDED))
            console.print()
            return {'success': True, 'posts_downloaded': max_downloads}

        console.print()
        console.print(f"[red]✗[/red] Error downloading profile: {e}\n")
        return {'success': False, 'error': str(e)}


def main():
    """Main entry point for the CLI"""
    parser = argparse.ArgumentParser(
        description="NAVIG TikTok download engine - Download videos, images, and audio from URLs or entire user profiles",
        epilog="Vendored and adapted for NAVIG"
    )

    # Mode selection: URL batch or profile download
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--links", help="Path to .txt file with TikTok URLs for batch download")
    mode_group.add_argument("--profile", help="TikTok username to download all videos from user profile")

    # Common options
    watermark_group = parser.add_mutually_exclusive_group()
    watermark_group.add_argument("--no-watermark", action="store_true", help="Download videos without watermarks (Default)")
    watermark_group.add_argument("--watermark", action="store_true", help="Download videos with watermarks")

    parser.add_argument("--workers", default=2, type=int, help="Number of concurrent downloads for batch mode (Default: 2, Max recommended: 5)")
    parser.add_argument("--output-dir", default="downloads", help="Output directory (Default: downloads)")
    parser.add_argument("--max-downloads", type=int, help="Maximum videos to download (profile mode only)")
    parser.add_argument("--no-archive", action="store_true", help="Disable archive tracking (profile mode)")
    parser.add_argument("--skip-existing", action="store_true", help="Skip downloading files that already exist")
    parser.add_argument("--save-metadata", action="store_true", help="Save detailed metadata for each downloaded item")
    parser.add_argument("--delay", type=float, default=2.0, help="Delay between downloads in seconds (Default: 2.0, adds random jitter)")
    parser.add_argument("--min-delay", type=float, help="Minimum delay between downloads (overrides --delay for range)")
    parser.add_argument("--max-delay", type=float, help="Maximum delay between downloads (overrides --delay for range)")
    parser.add_argument("--throttle-rate", help="Limit download speed (e.g., 500K, 1M, 2M for bytes/sec)")
    parser.add_argument("--no-rate-limit", action="store_true", help="Disable all rate limiting (NOT RECOMMENDED - risk of IP ban)")
    parser.add_argument(
        "--content-type",
        choices=["all", "video-only", "audio-only", "images-only", "metadata-only"],
        default="video-only",
        help="Type of content to download from profile (Default: video-only)"
    )

    args = parser.parse_args()

    # Default to links.txt if no mode specified
    if not args.links and not args.profile:
        args.links = "links.txt"

    # Validate and warn about rate limiting
    if args.workers > 5:
        console.print()
        console.print(Panel(
            "[yellow]⚠[/yellow]  WARNING: Using >5 concurrent workers increases risk of IP blocking!\n"
            "   Recommended: 2-5 workers with delays enabled.\n"
            "   Proceed at your own risk.",
            title="[bold yellow]High Worker Count Warning[/bold yellow]",
            border_style="yellow",
            box=box.ROUNDED
        ))
        console.print()
        time.sleep(2)  # Give user time to read warning

    if args.no_rate_limit:
        console.print()
        console.print(Panel(
            "[red]⚠[/red]  DANGER: Rate limiting disabled! High risk of TikTok blocking your IP.\n"
            "   This is NOT recommended for batch downloads.",
            title="[bold red]Rate Limiting Disabled[/bold red]",
            border_style="red",
            box=box.ROUNDED
        ))
        console.print()
        time.sleep(2)

    # Calculate delay range
    if args.min_delay and args.max_delay:
        delay_min = args.min_delay
        delay_max = args.max_delay
    elif args.min_delay or args.max_delay:
        console.print("[red]✗[/red] Error: --min-delay and --max-delay must be used together")
        exit(1)
    else:
        # Add +/- 50% jitter to base delay
        delay_min = args.delay * 0.5
        delay_max = args.delay * 1.5

    # Execute based on mode
    if args.profile:
        # Profile download mode
        result = download_user_profile(
            username=args.profile,
            output_dir=args.output_dir,
            max_downloads=args.max_downloads,
            use_archive=not args.no_archive,
            watermark=args.watermark,
            content_type=args.content_type,
            args=args,
            delay_min=delay_min,
            delay_max=delay_max
        )
        exit(0 if result['success'] else 1)

    elif args.links:
        # Batch URL download mode
        with open(args.links, "r", encoding="utf-8") as links:
            tiktok_links = links.read().split("\n")

        valid_links = [l for l in tiktok_links if l.strip()]

        console.print()
        console.print(Panel(
            f"[cyan]Links File:[/cyan] {args.links}\n"
            f"[cyan]Total URLs:[/cyan] {len(valid_links)}\n"
            f"[cyan]Workers:[/cyan] {args.workers}\n"
            f"[cyan]Output:[/cyan] {args.output_dir}",
            title="[bold blue]Batch Download Configuration[/bold blue]",
            border_style="blue",
            box=box.ROUNDED
        ))
        console.print()

        with futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
            executor.map(lambda link: download_from_url(link, args.watermark, args, delay_min, delay_max), tiktok_links)

        console.print()
        console.print(Panel(
            "[green]✓[/green] All downloads completed!",
            title="[bold green]Batch Download Complete[/bold green]",
            border_style="green",
            box=box.ROUNDED
        ))
        console.print()


if __name__ == "__main__":
    main()
