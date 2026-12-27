"""Tests for video format selection, temp-dir isolation, and size-capped transcoding."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from ig_reels_bot.downloader import (
    ReelDownloadError,
    _format_ffmpeg_error,
    _select_smaller_format,
    _transcode_to_h264,
    download_reel,
)
from ig_reels_bot.models import ReelInfo


def test_select_smaller_format_uses_filesize_approx_and_prefers_highest_res() -> None:
    info = {
        "duration": 700.0,
        "formats": [
            {
                "format_id": "a1",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "mp4a.40.5",
                "filesize": None,
                "filesize_approx": 5_000_000,
                "tbr": 57.0,
            },
            {
                "format_id": "v360",
                "ext": "mp4",
                "vcodec": "vp09.00.21",
                "acodec": "none",
                "height": 640,
                "filesize": None,
                "filesize_approx": 12_000_000,
                "tbr": 137.0,
            },
            {
                "format_id": "v540",
                "ext": "mp4",
                "vcodec": "vp09.00.30",
                "acodec": "none",
                "height": 960,
                "filesize": None,
                "filesize_approx": 30_000_000,
                "tbr": 342.0,
            },
            {
                "format_id": "v720",
                "ext": "mp4",
                "vcodec": "vp09.00.31",
                "acodec": "none",
                "height": 1280,
                "filesize": None,
                "filesize_approx": 55_000_000,
                "tbr": 621.0,
            },
        ],
    }

    spec = _select_smaller_format(info, max_bytes=49 * 1024 * 1024)
    assert spec == "v540+a1"


def test_select_smaller_format_falls_back_to_tbr_estimate() -> None:
    info = {
        "duration": 100.0,
        "formats": [
            {
                "format_id": "c_small",
                "ext": "mp4",
                "vcodec": "avc1",
                "acodec": "mp4a",
                "height": 480,
                "tbr": 800.0,  # ~10 MB
            },
            {
                "format_id": "c_big",
                "ext": "mp4",
                "vcodec": "avc1",
                "acodec": "mp4a",
                "height": 1080,
                "tbr": 5000.0,  # ~62.5 MB
            },
        ],
    }
    assert _select_smaller_format(info, max_bytes=49 * 1024 * 1024) == "c_small"


def test_select_smaller_format_returns_none_when_all_exceed() -> None:
    info = {
        "duration": 1000.0,
        "formats": [
            {
                "format_id": "a1",
                "vcodec": "none",
                "acodec": "mp4a",
                "filesize_approx": 10_000_000,
            },
            {
                "format_id": "v1",
                "vcodec": "vp09",
                "acodec": "none",
                "height": 640,
                "filesize_approx": 50_000_000,
            },
        ],
    }
    assert _select_smaller_format(info, max_bytes=49 * 1024 * 1024) is None


def test_format_ffmpeg_error_extracts_root_cause_before_stats() -> None:
    stderr = (
        "frame= 1063 fps=211 size= 4864KiB\n"
        "[vost#0:0/libx264] Error submitting a packet to the muxer: Operation timed out\n"
        "[out#0/mp4] Error muxing a packet\n"
        "[libx264] kb/s:2042.86\n"
        "[aac] Qavg: 643.488\n"
        "Conversion failed!\n"
    )
    msg = _format_ffmpeg_error(stderr)
    assert "Operation timed out" in msg
    assert "Conversion failed!" in msg


def test_transcode_to_h264_keeps_source_under_limit_when_ffmpeg_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    src = tmp_path / "sample.mp4"
    src.write_bytes(b"x" * 1024)

    err = subprocess.CalledProcessError(
        returncode=1,
        cmd=["ffmpeg"],
        stderr="[out#0/mp4] Error muxing a packet: Operation timed out\nConversion failed!\n",
    )
    with (
        patch("ig_reels_bot.downloader.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch("ig_reels_bot.downloader.subprocess.run", side_effect=err),
    ):
        result = _transcode_to_h264(src, max_video_mb=49.0)

    assert result == src
    assert src.exists()
    assert "Operation timed out" in caplog.text


def test_transcode_to_h264_compresses_when_crf23_overshoots_limit(tmp_path: Path) -> None:
    src = tmp_path / "vp9_40mb.mp4"
    src.write_bytes(b"a" * (40 * 1024 * 1024))

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        out_path = Path(cmd[-1])
        if "-pass" in cmd and cmd[cmd.index("-pass") + 1] == "1":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if out_path.name.endswith("_h264.mp4"):
            # Simulate CRF 23 inflating VP9 40 MB -> 52 MB (> 49 MB limit)
            out_path.write_bytes(b"b" * (52 * 1024 * 1024))
        elif out_path.name.endswith("_compressed.mp4"):
            out_path.write_bytes(b"c" * (45 * 1024 * 1024))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        patch("ig_reels_bot.downloader.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch("ig_reels_bot.downloader.subprocess.run", side_effect=fake_run),
        patch(
            "ig_reels_bot.downloader._probe_video",
            return_value=("vp9", 1080, 1920, 300),
        ),
    ):
        result = _transcode_to_h264(src, max_video_mb=49.0)

    assert result.name == "vp9_40mb_compressed.mp4"
    assert result.stat().st_size == 45 * 1024 * 1024
    assert not src.exists()


def test_download_reel_preselects_smaller_stream_and_runs_in_tempdir(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    reel = ReelInfo(username="alimcforever", shortcode="DhDG6ZDoa_T", pk="1")

    meta_info = {
        "duration": 1035.0,
        "width": 360,
        "height": 640,
        "requested_formats": [
            {
                "format_id": "v1080",
                "vcodec": "vp09",
                "acodec": "none",
                "filesize_approx": 167_000_000,
            },
            {
                "format_id": "a1",
                "vcodec": "none",
                "acodec": "mp4a",
                "filesize_approx": 5_800_000,
            },
        ],
        "formats": [
            {
                "format_id": "a1",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "mp4a",
                "filesize_approx": 5_800_000,
            },
            {
                "format_id": "v360",
                "ext": "mp4",
                "vcodec": "vp09",
                "acodec": "none",
                "height": 640,
                "filesize_approx": 21_600_000,
                "tbr": 167.0,
            },
            {
                "format_id": "v1080",
                "ext": "mp4",
                "vcodec": "vp09",
                "acodec": "none",
                "height": 1920,
                "filesize_approx": 167_000_000,
                "tbr": 1292.0,
            },
        ],
    }

    seen_formats: list[str] = []

    class FakeYDL:
        def __init__(self, opts: dict[str, object]) -> None:
            self.opts = opts
            seen_formats.append(str(opts["format"]))

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def extract_info(self, _url: str, download: bool = True) -> dict[str, object]:
            if download:
                out_tmpl = str(self.opts["outtmpl"])
                out_file = Path(out_tmpl.replace("%(ext)s", "mp4"))
                out_file.write_bytes(b"small-video" * 100)
            return meta_info

        def prepare_filename(self, _info: dict[str, object]) -> str:
            return str(self.opts["outtmpl"]).replace("%(ext)s", "mp4")

        def process_ie_result(self, _info: dict[str, object], download: bool = True) -> None:
            raise AssertionError("Should not download oversized default format")

    with (
        patch("ig_reels_bot.downloader.yt_dlp.YoutubeDL", FakeYDL),
        patch("ig_reels_bot.downloader._probe_video", return_value=("h264", 360, 640, 1035)),
    ):
        result = download_reel(reel, downloads_dir=downloads_dir, max_video_mb=49.0)

    assert len(seen_formats) == 2
    assert seen_formats[1] == "v360+a1"
    assert result.path.parent == downloads_dir
    assert result.path.exists()
    assert result.width == 360
    assert result.height == 640
    assert result.duration == 1035


def test_download_reel_raises_when_duration_too_long_to_compress(tmp_path: Path) -> None:
    downloads_dir = tmp_path / "downloads"
    reel = ReelInfo(username="longacct", shortcode="TooLong", pk="1")

    meta_info = {
        "duration": 7200.0,
        "requested_formats": [
            {"format_id": "v1", "vcodec": "h264", "acodec": "mp4a", "filesize_approx": 60_000_000}
        ],
        "formats": [],
    }

    class FakeYDL:
        def __init__(self, opts: dict[str, object]) -> None:
            self.opts = opts

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def extract_info(self, _url: str, download: bool = True) -> dict[str, object]:
            return meta_info

        def process_ie_result(self, _info: dict[str, object], download: bool = True) -> None:
            out_file = Path(str(self.opts["outtmpl"]).replace("%(ext)s", "mp4"))
            out_file.write_bytes(b"x" * (55 * 1024 * 1024))

        def prepare_filename(self, _info: dict[str, object]) -> str:
            return str(self.opts["outtmpl"]).replace("%(ext)s", "mp4")

    with (
        patch("ig_reels_bot.downloader.yt_dlp.YoutubeDL", FakeYDL),
        patch("ig_reels_bot.downloader.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch("ig_reels_bot.downloader._probe_video", return_value=("h264", 640, 360, 7200)),
        pytest.raises(ReelDownloadError, match="too long to compress"),
    ):
        download_reel(reel, downloads_dir=downloads_dir, max_video_mb=49.0)

    # Temp dir cleaned up automatically; nothing left behind in downloads_dir
    assert list(downloads_dir.iterdir()) == []


def test_download_reel_retries_anonymously_when_cookies_fail_with_html(tmp_path: Path) -> None:
    import yt_dlp

    downloads_dir = tmp_path / "downloads"
    cookies_file = tmp_path / "cookies.txt"
    cookies_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    reel = ReelInfo(username="perfectunion", shortcode="DfJoJ-QJTV3", pk="123")
    seen_cookiefiles: list[object] = []

    class FakeYDL:
        def __init__(self, opts: dict[str, object]) -> None:
            self.opts = opts
            seen_cookiefiles.append(opts.get("cookiefile"))

        def __enter__(self) -> FakeYDL:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def extract_info(self, _url: str, download: bool = True) -> dict[str, object]:
            if self.opts.get("cookiefile"):
                raise yt_dlp.utils.DownloadError(
                    'ERROR: [Instagram] DfJoJ-QJTV3: Failed to parse JSON '
                    '(caused by JSONDecodeError("Expecting value in \'<!DOCTYPE \': '
                    'line 1 column 1 (char 0)"))'
                )
            if download:
                out_file = Path(str(self.opts["outtmpl"]).replace("%(ext)s", "mp4"))
                out_file.write_bytes(b"anon-video" * 100)
            return {
                "duration": 12.0,
                "requested_formats": [{"format_id": "v1", "vcodec": "h264", "acodec": "mp4a"}],
                "formats": [],
            }

        def process_ie_result(self, _info: dict[str, object], download: bool = True) -> None:
            if download:
                out_file = Path(str(self.opts["outtmpl"]).replace("%(ext)s", "mp4"))
                out_file.write_bytes(b"anon-video" * 100)

        def prepare_filename(self, _info: dict[str, object]) -> str:
            return str(self.opts["outtmpl"]).replace("%(ext)s", "mp4")

    with (
        patch("ig_reels_bot.downloader.yt_dlp.YoutubeDL", FakeYDL),
        patch("ig_reels_bot.downloader._probe_video", return_value=("h264", 720, 1280, 12)),
    ):
        result = download_reel(
            reel,
            downloads_dir=downloads_dir,
            cookies_file=cookies_file,
        )

    assert len(seen_cookiefiles) == 2
    assert isinstance(seen_cookiefiles[0], str)
    assert seen_cookiefiles[0] != str(cookies_file)
    assert seen_cookiefiles[0].endswith("/cookies.txt")
    assert seen_cookiefiles[1] is None
    assert result.path.exists()
