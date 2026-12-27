"""Download Instagram Reels with yt-dlp and prepare them for Telegram."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yt_dlp

from .accounts import normalize_handle
from .instagram import cookies_has_sessionid
from .models import ReelInfo, shortcode_to_pk

logger = logging.getLogger(__name__)

_DEFAULT_FORMAT = "bv*[vcodec^=avc]+ba/bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b"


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


def _format_ffmpeg_error(stderr: str) -> str:
    """Extract informative error lines from ffmpeg stderr for logging."""
    if not stderr:
        return "unknown ffmpeg error"
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    keywords = (
        "error",
        "failed",
        "timed out",
        "invalid",
        "unable",
        "could not",
        "permission",
        "no space",
        "no such",
    )
    matched = [line for line in lines if any(kw in line.lower() for kw in keywords)]
    excerpt = "\n".join(matched[-6:]) if matched else "\n".join(lines[-8:])
    return excerpt[-600:]


def _estimate_format_bytes(fmt: dict[str, Any], duration: float | None) -> int | None:
    """Estimate format size in bytes from filesize, filesize_approx, or bitrate."""
    filesize = fmt.get("filesize")
    if isinstance(filesize, (int, float)) and filesize > 0:
        return int(filesize)
    approx = fmt.get("filesize_approx")
    if isinstance(approx, (int, float)) and approx > 0:
        return int(approx)
    tbr = fmt.get("tbr")
    if isinstance(tbr, (int, float)) and tbr > 0 and duration and duration > 0:
        return int(float(tbr) * 1000 / 8 * float(duration))
    return None


def _requested_size_estimate(info: dict[str, Any]) -> int | None:
    """Return lower-bound byte estimate for the format(s) yt-dlp selected."""
    duration = info.get("duration")
    dur = float(duration) if isinstance(duration, (int, float)) and duration > 0 else None
    req = info.get("requested_formats")
    formats = req if isinstance(req, list) and req else [info]
    estimates = [
        est
        for fmt in formats
        if isinstance(fmt, dict) and (est := _estimate_format_bytes(fmt, dur)) is not None
    ]
    return sum(estimates) if estimates else None


def _select_smaller_format(info: dict[str, Any], max_bytes: int) -> str | None:
    """Pick the highest-quality format combination estimated to fit within `max_bytes`."""
    formats = info.get("formats")
    if not isinstance(formats, list) or not formats:
        return None

    duration_raw = info.get("duration")
    duration = (
        float(duration_raw)
        if isinstance(duration_raw, (int, float)) and duration_raw > 0
        else None
    )
    # Leave ~4% headroom for MP4 muxing overhead and H.264 re-encoding variance
    budget_bytes = int(max_bytes * 0.96)

    audio_only: list[tuple[dict[str, Any], int]] = []
    video_only: list[tuple[dict[str, Any], int]] = []
    combined: list[tuple[dict[str, Any], int]] = []

    for fmt in formats:
        if not isinstance(fmt, dict) or not fmt.get("format_id"):
            continue
        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")
        est = _estimate_format_bytes(fmt, duration)
        if est is None:
            continue

        has_video = vcodec not in (None, "none")
        has_audio = acodec not in (None, "none")
        if has_video and has_audio:
            combined.append((fmt, est))
        elif has_video and not has_audio:
            video_only.append((fmt, est))
        elif has_audio and not has_video:
            audio_only.append((fmt, est))

    best_audio: tuple[dict[str, Any], int] | None = None
    if audio_only:
        best_audio = min(
            audio_only,
            key=lambda item: (
                item[1],
                0 if str(item[0].get("ext", "")).lower() in {"m4a", "mp4"} else 1,
            ),
        )

    candidates: list[tuple[tuple[int, int, float, int], str]] = []

    for fmt, est in combined:
        if est <= budget_bytes:
            height = int(fmt.get("height") or 0)
            is_h264 = 1 if str(fmt.get("vcodec") or "").lower().startswith("avc") else 0
            tbr = float(fmt.get("tbr") or 0.0)
            candidates.append(((height, is_h264, tbr, -est), str(fmt["format_id"])))

    if best_audio is not None:
        audio_fmt, audio_est = best_audio
        audio_id = str(audio_fmt["format_id"])
        for fmt, v_est in video_only:
            total_est = v_est + audio_est
            if total_est <= budget_bytes:
                height = int(fmt.get("height") or 0)
                is_h264 = 1 if str(fmt.get("vcodec") or "").lower().startswith("avc") else 0
                tbr = float(fmt.get("tbr") or 0.0)
                spec = f"{fmt['format_id']}+{audio_id}"
                candidates.append(((height, is_h264, tbr, -total_est), spec))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _scale_filter(width: int | None, height: int | None, video_kbps: int) -> str:
    """Return an even-dimension ffmpeg scale filter suited to the target bitrate."""
    max_dim = max(width or 0, height or 0)
    if video_kbps < 450 and (max_dim == 0 or max_dim > 640):
        return (
            "scale='if(gt(iw,ih),trunc(min(iw,640)/2)*2,-2)'"
            ":'if(gt(iw,ih),-2,trunc(min(ih,640)/2)*2)'"
        )
    if video_kbps < 900 and (max_dim == 0 or max_dim > 960):
        return (
            "scale='if(gt(iw,ih),trunc(min(iw,960)/2)*2,-2)'"
            ":'if(gt(iw,ih),-2,trunc(min(ih,960)/2)*2)'"
        )
    return "scale=trunc(iw/2)*2:trunc(ih/2)*2"


def _two_pass_compress(
    src: Path,
    dst: Path,
    video_kbps: int,
    audio_kbps: int,
    vf: str,
) -> None:
    """Run two-pass libx264/AAC compression writing `dst` with `+faststart`."""
    passlog = src.with_name(f"{src.stem}_2pass")
    common_video = [
        "-map",
        "0:v:0",
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-b:v",
        f"{video_kbps}k",
        "-maxrate",
        f"{int(video_kbps * 1.25)}k",
        "-bufsize",
        f"{video_kbps * 2}k",
        "-pix_fmt",
        "yuv420p",
        "-passlogfile",
        str(passlog),
    ]
    pass1_cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src),
        *common_video,
        "-an",
        "-pass",
        "1",
        "-f",
        "mp4",
        os.devnull,
    ]
    pass2_cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src),
        *common_video,
        "-map",
        "0:a:0?",
        "-c:a",
        "aac",
        "-b:a",
        f"{audio_kbps}k",
        "-max_muxing_queue_size",
        "1024",
        "-movflags",
        "+faststart",
        "-pass",
        "2",
        str(dst),
    ]
    try:
        subprocess.run(pass1_cmd, check=True, capture_output=True, text=True)
        subprocess.run(pass2_cmd, check=True, capture_output=True, text=True)
    finally:
        for artifact in src.parent.glob(f"{passlog.name}*"):
            artifact.unlink(missing_ok=True)


def _compress_to_target_size(src: Path, max_video_mb: float) -> Path:
    """Compress `src` to H.264/AAC MP4 within `max_video_mb` using 2-pass encoding."""
    max_bytes = int(max_video_mb * 1024 * 1024)
    if not shutil.which("ffmpeg"):
        raise ReelDownloadError(
            f"Video exceeds {max_video_mb:.0f} MB and ffmpeg is not installed to compress it."
        )

    _, width, height, duration = _probe_video(src)
    if not duration or duration <= 0:
        raise ReelDownloadError(
            f"Video exceeds {max_video_mb:.0f} MB and duration could not be probed for compression."
        )

    # Target slightly under both max_video_mb MiB and Telegram's 50,000,000-byte cap
    target_bytes = int(max_bytes * 0.94)
    if max_video_mb >= 48.0:
        target_bytes = min(target_bytes, 47 * 1024 * 1024)

    total_kbps = int((target_bytes * 8) / duration / 1000)
    audio_kbps = 64 if total_kbps < 500 else (96 if total_kbps < 900 else 128)
    video_kbps = total_kbps - audio_kbps

    if video_kbps < 64:
        raise ReelDownloadError(
            f"Video ({duration}s) is too long to compress cleanly under {max_video_mb:.0f} MB."
        )

    dst = src.with_name(f"{src.stem}_compressed.mp4")
    for factor in (1.0, 0.85):
        attempt_kbps = max(64, int(video_kbps * factor))
        vf = _scale_filter(width, height, attempt_kbps)
        try:
            _two_pass_compress(src, dst, attempt_kbps, audio_kbps, vf)
        except subprocess.CalledProcessError as exc:
            dst.unlink(missing_ok=True)
            raise ReelDownloadError(
                f"ffmpeg size compression failed: {_format_ffmpeg_error(exc.stderr)}"
            ) from exc

        if dst.exists() and dst.stat().st_size <= max_bytes:
            src.unlink(missing_ok=True)
            return dst
        dst.unlink(missing_ok=True)

    raise ReelDownloadError(
        f"Reel still exceeds Telegram's {max_video_mb:.0f} MB upload limit after compression."
    )


def _transcode_to_h264(src: Path, max_video_mb: float) -> Path:
    """Transcode `src` to Telegram-friendly H.264/AAC MP4 with faststart."""
    max_bytes = int(max_video_mb * 1024 * 1024)
    if not shutil.which("ffmpeg"):
        logger.warning("ffmpeg not found; skipping H.264 transcode for %s", src.name)
        if src.stat().st_size > max_bytes:
            raise ReelDownloadError(
                f"Video exceeds {max_video_mb:.0f} MB and ffmpeg is not installed."
            )
        return src

    if src.stat().st_size > max_bytes:
        return _compress_to_target_size(src, max_video_mb=max_video_mb)

    dst = src.with_name(f"{src.stem}_h264.mp4")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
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
        "-max_muxing_queue_size",
        "1024",
        "-movflags",
        "+faststart",
        str(dst),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        logger.warning(
            "ffmpeg transcode failed (%s); keeping original file",
            _format_ffmpeg_error(exc.stderr),
        )
        dst.unlink(missing_ok=True)
        return src

    if dst.stat().st_size > max_bytes:
        logger.warning(
            "Transcoded file %s exceeds %.1f MB; compressing to fit Telegram limit",
            dst.name,
            max_video_mb,
        )
        dst.unlink(missing_ok=True)
        try:
            return _compress_to_target_size(src, max_video_mb=max_video_mb)
        except ReelDownloadError:
            if src.stat().st_size <= max_bytes:
                return src
            raise

    src.unlink(missing_ok=True)
    return dst


def _resolve_downloaded_path(ydl: yt_dlp.YoutubeDL, info: dict[str, Any]) -> Path:
    """Resolve the merged MP4 file path produced by yt-dlp."""
    video_path = Path(ydl.prepare_filename(info))
    if video_path.exists():
        return video_path
    mp4_candidate = video_path.with_suffix(".mp4")
    if mp4_candidate.exists():
        return mp4_candidate
    raise ReelDownloadError(f"Downloaded file not found: {video_path}")


_TITLE_AUTHOR_RE = re.compile(r"^(?:Video|Post|Reel)\s+by\s+([A-Za-z0-9._]{1,30})\b", re.IGNORECASE)


def _pick_video_entry(info: dict[str, Any], source_url: str) -> dict[str, Any]:
    """Unwrap playlist/carousel metadata and ensure a video stream exists."""
    target = info
    if info.get("_type") == "playlist" and isinstance(info.get("entries"), list):
        entries = [e for e in info["entries"] if isinstance(e, dict)]
        video_entry = next(
            (
                e
                for e in entries
                if e.get("vcodec") not in (None, "none")
                or str(e.get("ext") or "").lower() == "mp4"
                or any(
                    isinstance(f, dict) and f.get("vcodec") not in (None, "none")
                    for f in (e.get("formats") or [])
                )
            ),
            None,
        )
        if video_entry is None:
            raise ReelDownloadError(f"No video found in Instagram post {source_url}.")
        target = video_entry

    formats = target.get("formats") or []
    has_video_format = any(
        isinstance(f, dict) and f.get("vcodec") not in (None, "none") for f in formats
    )
    ext = str(target.get("ext") or "").lower()
    if ext in {"jpg", "jpeg", "png", "webp"} and not has_video_format:
        raise ReelDownloadError(f"Instagram link {source_url} is an image post, not a video/Reel.")
    return target


def _resolve_username_from_info(
    info: dict[str, Any],
    fallback_username: str | None = None,
) -> str:
    """Resolve the Instagram @handle from yt-dlp metadata."""
    candidates: list[str] = []
    for key in ("channel", "uploader_url"):
        val = info.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
    if fallback_username:
        candidates.append(fallback_username)
    title = info.get("title")
    if isinstance(title, str):
        match = _TITLE_AUTHOR_RE.match(title.strip())
        if match:
            candidates.append(match.group(1))
    uploader = info.get("uploader")
    if isinstance(uploader, str) and uploader.strip():
        candidates.append(uploader.strip())

    for raw in candidates:
        try:
            return normalize_handle(raw)
        except ValueError:
            continue
    return "instagram"


def _extract_and_download(
    source_url: str,
    shortcode: str,
    ydl_opts: dict[str, object],
    max_bytes: int,
    max_video_mb: float,
) -> tuple[dict[str, Any], Path, bool]:
    """Run yt-dlp metadata inspection and download, returning `(info, path, used_smaller)`."""
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        raw_info = ydl.extract_info(source_url, download=False)
        if not isinstance(raw_info, dict):
            raise ReelDownloadError(f"yt-dlp returned empty metadata for {source_url}")
        info = _pick_video_entry(raw_info, source_url)

        est_bytes = _requested_size_estimate(info)
        smaller_spec: str | None = None
        if est_bytes is not None and est_bytes > max_bytes:
            smaller_spec = _select_smaller_format(info, max_bytes)
            if smaller_spec:
                logger.info(
                    "Default format for %s estimated at %.1f MB (> %.1f MB); "
                    "selecting smaller stream %s",
                    shortcode,
                    est_bytes / (1024 * 1024),
                    max_video_mb,
                    smaller_spec,
                )
                capped_opts = dict(ydl_opts)
                capped_opts["format"] = smaller_spec
                with yt_dlp.YoutubeDL(capped_opts) as capped_ydl:
                    dl_raw = capped_ydl.extract_info(
                        info.get("webpage_url") or source_url, download=True
                    )
                    dl_info = _pick_video_entry(dl_raw, source_url)
                    return dl_info, _resolve_downloaded_path(capped_ydl, dl_info), True
        ydl.process_ie_result(info, download=True)
        return info, _resolve_downloaded_path(ydl, info), False


def _should_retry_without_cookies(exc: Exception) -> bool:
    err = str(exc).lower()
    return any(
        marker in err
        for marker in (
            "expecting value in '<!doctype",
            "failed to parse json",
            "empty media",
            "login",
            "cookies",
            "challenge",
            "401",
            "403",
        )
    )


def _download_and_prepare(
    source_url: str,
    file_stem: str,
    shortcode: str,
    downloads_dir: Path,
    *,
    cookies_file: Path | None = None,
    transcode_to_h264: bool = True,
    max_video_mb: float = 49.0,
) -> tuple[dict[str, Any], DownloadedVideo]:
    """Download `source_url`, fit Telegram size/codec constraints, and move to `downloads_dir`."""
    downloads_dir.mkdir(parents=True, exist_ok=True)
    max_bytes = int(max_video_mb * 1024 * 1024)

    # Run yt-dlp and ffmpeg in a local temp directory so cloud-synced folders
    # (e.g. OneDrive FileProvider) do not stall MP4 faststart/muxing with ETIMEDOUT.
    with tempfile.TemporaryDirectory(prefix="ig_reels_") as tmp_dir:
        work_dir = Path(tmp_dir)
        out_template = str(work_dir / f"{file_stem}.%(ext)s")

        ydl_opts: dict[str, object] = {
            "format": _DEFAULT_FORMAT,
            "merge_output_format": "mp4",
            "outtmpl": out_template,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "retries": 3,
        }
        has_cookies = bool(cookies_file and cookies_file.exists())
        if has_cookies:
            # Copy cookies into local temp work_dir so yt-dlp's save_cookies() on
            # exit never writes back into cloud-synced storage (e.g. OneDrive).
            work_cookies = work_dir / "cookies.txt"
            shutil.copy2(cookies_file, work_cookies)
            ydl_opts["cookiefile"] = str(work_cookies)

        try:
            info, video_path, used_smaller = _extract_and_download(
                source_url, shortcode, ydl_opts, max_bytes, max_video_mb
            )
        except ReelDownloadError:
            raise
        except Exception as exc:
            if has_cookies and _should_retry_without_cookies(exc):
                logger.warning(
                    "yt-dlp failed with cookies for %s (%s); retrying anonymously...",
                    source_url,
                    exc,
                )
                anon_opts = {k: v for k, v in ydl_opts.items() if k != "cookiefile"}
                try:
                    info, video_path, used_smaller = _extract_and_download(
                        source_url, shortcode, anon_opts, max_bytes, max_video_mb
                    )
                    ydl_opts = anon_opts
                except ReelDownloadError:
                    raise
                except Exception as anon_exc:
                    msg = f"yt-dlp failed for {source_url}: {anon_exc}"
                    if not cookies_has_sessionid(cookies_file):
                        msg += (
                            "\n\nNote: cookies.txt has no active 'sessionid' cookie, so "
                            "Instagram blocks restricted/login-walled Reels."
                        )
                    raise ReelDownloadError(msg) from anon_exc
            else:
                msg = f"yt-dlp failed for {source_url}: {exc}"
                if _should_retry_without_cookies(exc) and not cookies_has_sessionid(cookies_file):
                    msg += (
                        "\n\nNote: cookies.txt has no active 'sessionid' cookie, so Instagram "
                        "blocks restricted/login-walled Reels. Re-export cookies.txt including "
                        "HttpOnly cookies from a logged-in browser session."
                    )
                raise ReelDownloadError(msg) from exc

        if video_path.stat().st_size > max_bytes and not used_smaller:
            alt_spec = _select_smaller_format(info, max_bytes)
            if alt_spec:
                video_path.unlink(missing_ok=True)
                capped_opts = dict(ydl_opts)
                capped_opts["format"] = alt_spec
                try:
                    with yt_dlp.YoutubeDL(capped_opts) as capped_ydl:
                        dl_raw = capped_ydl.extract_info(
                            info.get("webpage_url") or source_url, download=True
                        )
                        info = _pick_video_entry(dl_raw, source_url)
                        video_path = _resolve_downloaded_path(capped_ydl, info)
                except Exception as exc:
                    raise ReelDownloadError(
                        f"Reel {source_url} exceeded {max_video_mb} MB and fallback download "
                        f"failed: {exc}"
                    ) from exc

        vcodec, width, height, duration = _probe_video(video_path)
        oversized = video_path.stat().st_size > max_bytes
        if oversized:
            logger.info(
                "Downloaded video %s is %.1f MB (> %.1f MB); compressing with ffmpeg",
                video_path.name,
                video_path.stat().st_size / (1024 * 1024),
                max_video_mb,
            )
            video_path = _compress_to_target_size(video_path, max_video_mb=max_video_mb)
            _, width, height, duration = _probe_video(video_path)
        elif transcode_to_h264 and vcodec and vcodec.lower() != "h264":
            logger.debug(
                "Transcoding %s (%s -> h264) for Telegram compatibility",
                video_path.name,
                vcodec,
            )
            video_path = _transcode_to_h264(video_path, max_video_mb=max_video_mb)
            _, width, height, duration = _probe_video(video_path)

        if video_path.stat().st_size > max_bytes:
            raise ReelDownloadError(
                f"Reel {source_url} exceeds Telegram's {max_video_mb:.0f} MB upload limit."
            )

        if width is None and isinstance(info, dict) and info.get("width"):
            width = int(info["width"])
        if height is None and isinstance(info, dict) and info.get("height"):
            height = int(info["height"])
        if duration is None and isinstance(info, dict) and info.get("duration"):
            duration = round(float(info["duration"]))

        final_path = downloads_dir / video_path.name
        final_path.unlink(missing_ok=True)
        shutil.move(str(video_path), str(final_path))

    return info, DownloadedVideo(path=final_path, width=width, height=height, duration=duration)


def download_reel(
    reel: ReelInfo,
    downloads_dir: Path,
    cookies_file: Path | None = None,
    transcode_to_h264: bool = True,
    max_video_mb: float = 49.0,
) -> DownloadedVideo:
    """Download `reel` to `downloads_dir` and return a Telegram-ready `DownloadedVideo`."""
    _, video = _download_and_prepare(
        reel.url,
        f"{reel.username}_{reel.shortcode}",
        reel.shortcode,
        downloads_dir,
        cookies_file=cookies_file,
        transcode_to_h264=transcode_to_h264,
        max_video_mb=max_video_mb,
    )
    return video


def download_reel_from_url(
    url: str,
    shortcode: str,
    downloads_dir: Path,
    *,
    url_username: str | None = None,
    cookies_file: Path | None = None,
    transcode_to_h264: bool = True,
    max_video_mb: float = 49.0,
) -> tuple[ReelInfo, DownloadedVideo]:
    """Download an arbitrary Instagram Reel/post URL and resolve its `ReelInfo`."""
    info, video = _download_and_prepare(
        url,
        f"link_{shortcode}",
        shortcode,
        downloads_dir,
        cookies_file=cookies_file,
        transcode_to_h264=transcode_to_h264,
        max_video_mb=max_video_mb,
    )
    username = _resolve_username_from_info(info, fallback_username=url_username)
    pk_val = shortcode_to_pk(shortcode)
    reel = ReelInfo(
        username=username,
        shortcode=shortcode,
        pk=str(pk_val) if pk_val > 0 else "",
    )
    return reel, video
