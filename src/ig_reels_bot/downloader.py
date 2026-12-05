"""Download Instagram Reels with yt-dlp and prepare them for Telegram."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import yt_dlp

from .models import ReelInfo

logger = logging.getLogger(__name__)


class ReelDownloadError(RuntimeError):
    """Raised when downloading or preparing a Reel video fails."""


@dataclass(frozen=True, slots=True)
class DownloadedVideo:
    """Local video file and stream metadata for Telegram upload."""

    path: Path
    width: int | None = None
    height: int | None = None
    duration: int | None = None


def _probe_video(path: Path) -> tuple[str | None, int | None, int | None, int | None]:
    """Return `(video_codec, width, height, duration_sec)` using ffprobe if installed."""
    if not shutil.which("ffprobe"):
        return None, None, None, None
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,codec_name,width,height",
                "-of",
                "json",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        data = json.loads(proc.stdout)
    except (subprocess.SubprocessError, json.JSONDecodeError):
        return None, None, None, None

    vcodec: str | None = None
    width: int | None = None
    height: int | None = None
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            vcodec = stream.get("codec_name")
            width = int(stream["width"]) if stream.get("width") else None
            height = int(stream["height"]) if stream.get("height") else None
            break

    dur_raw = (data.get("format") or {}).get("duration")
    duration = round(float(dur_raw)) if dur_raw else None
    return vcodec, width, height, duration


def _transcode_to_h264(src: Path, max_video_mb: float) -> Path:
    """Transcode `src` to Telegram-friendly H.264/AAC MP4 with faststart."""
    if not shutil.which("ffmpeg"):
        logger.warning("ffmpeg not found; skipping H.264 transcode for %s", src.name)
        return src

    dst = src.with_name(f"{src.stem}_h264.mp4")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src),
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "23",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(dst),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        logger.warning("ffmpeg transcode failed (%s); keeping original file", exc.stderr[-300:])
        if dst.exists():
            dst.unlink()
        return src

    if dst.stat().st_size > max_video_mb * 1024 * 1024:
        logger.warning(
            "Transcoded file %s exceeds %.1f MB; keeping smaller version", dst, max_video_mb
        )
        if src.stat().st_size < dst.stat().st_size:
            dst.unlink()
            return src

    src.unlink(missing_ok=True)
    return dst


def download_reel(
    reel: ReelInfo,
    downloads_dir: Path,
    cookies_file: Path | None = None,
    transcode_to_h264: bool = True,
    max_video_mb: float = 49.0,
) -> DownloadedVideo:
    """Download `reel` to `downloads_dir` and return a Telegram-ready `DownloadedVideo`."""
    downloads_dir.mkdir(parents=True, exist_ok=True)
    out_template = str(downloads_dir / f"{reel.username}_{reel.shortcode}.%(ext)s")

    ydl_opts: dict[str, object] = {
        "format": "bv*[vcodec^=avc]+ba/bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
        "merge_output_format": "mp4",
        "outtmpl": out_template,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "retries": 3,
    }
    if cookies_file and cookies_file.exists():
        ydl_opts["cookiefile"] = str(cookies_file)

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(reel.url, download=True)
            downloaded_str = ydl.prepare_filename(info)
    except Exception as exc:
        raise ReelDownloadError(f"yt-dlp failed for {reel.url}: {exc}") from exc

    video_path = Path(downloaded_str)
    if not video_path.exists():
        mp4_candidate = video_path.with_suffix(".mp4")
        if mp4_candidate.exists():
            video_path = mp4_candidate
        else:
            raise ReelDownloadError(f"Downloaded file not found for {reel.url}: {video_path}")

    size_bytes = video_path.stat().st_size
    max_bytes = int(max_video_mb * 1024 * 1024)
    if size_bytes > max_bytes:
        # Retry with a filesize-capped format before giving up
        video_path.unlink(missing_ok=True)
        capped_opts = dict(ydl_opts)
        capped_opts["format"] = (
            f"b[filesize<{int(max_video_mb)}M]/bv*[filesize<{int(max_video_mb - 4)}M]+ba/b[ext=mp4]"
        )
        try:
            with yt_dlp.YoutubeDL(capped_opts) as ydl:
                info = ydl.extract_info(reel.url, download=True)
                video_path = Path(ydl.prepare_filename(info)).with_suffix(".mp4")
        except Exception as exc:
            raise ReelDownloadError(
                f"Reel {reel.url} exceeded {max_video_mb} MB and fallback download failed: {exc}"
            ) from exc

        if not video_path.exists() or video_path.stat().st_size > max_bytes:
            video_path.unlink(missing_ok=True)
            raise ReelDownloadError(
                f"Reel {reel.url} exceeds Telegram's {max_video_mb:.0f} MB upload limit."
            )

    vcodec, width, height, duration = _probe_video(video_path)
    if transcode_to_h264 and vcodec and vcodec.lower() != "h264":
        logger.debug(
            "Transcoding %s (%s -> h264) for Telegram compatibility", video_path.name, vcodec
        )
        video_path = _transcode_to_h264(video_path, max_video_mb=max_video_mb)
        _, width, height, duration = _probe_video(video_path)

    if width is None and isinstance(info, dict) and info.get("width"):
        width = int(info["width"])
    if height is None and isinstance(info, dict) and info.get("height"):
        height = int(info["height"])
    if duration is None and isinstance(info, dict) and info.get("duration"):
        duration = round(float(info["duration"]))

    return DownloadedVideo(path=video_path, width=width, height=height, duration=duration)
