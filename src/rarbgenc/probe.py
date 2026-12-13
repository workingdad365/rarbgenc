"""ffprobe 로 원본 동영상 정보를 읽음."""

from __future__ import annotations

import json
import struct
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from rarbgenc import languages

# Windows 에서 콘솔 창 생성 방지
_CREATION_FLAGS = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


class ProbeError(RuntimeError):
    pass


@dataclass
class AudioTrack:
    stream_index: int  # 파일 전체 기준 스트림 인덱스 (-map 0:N)
    order: int  # 오디오 스트림 중 순번 (0부터)
    codec: str
    channels: int
    channel_layout: str
    language: str | None  # 정규화된 ISO 639-2 코드, 없으면 None
    title: str
    is_default: bool
    profile: str = ""

    def label(self) -> str:
        codec = {"pcm_bluray": "LPCM", "ac3": "AC3", "dts": "DTS"}.get(self.codec, self.codec)
        if self.codec == "dts" and self.profile.startswith("DTS"):
            codec = self.profile
        parts = [f"#{self.order + 1}", self.language or "(no language)", codec]
        parts.append(self.channel_layout or f"{self.channels}ch")
        if self.title:
            parts.append(f'"{self.title}"')
        if self.is_default:
            parts.append("[default]")
        return "  ".join(parts)


@dataclass
class MediaInfo:
    path: Path
    duration: float | None
    width: int | None
    height: int | None
    video_codec: str | None
    audio_tracks: list[AudioTrack] = field(default_factory=list)
    color_transfer: str | None = None

    @property
    def has_video(self) -> bool:
        return self.video_codec is not None

    @property
    def is_1080p(self) -> bool:
        return self._matches_frame(1920, 1080)

    @property
    def is_uhd(self) -> bool:
        return self._matches_frame(3840, 2160)

    @property
    def supported_resolution(self) -> bool:
        return self.is_1080p or self.is_uhd

    def _matches_frame(self, max_width: int, max_height: int) -> bool:
        width, height = self.width, self.height
        if not self.has_video or not isinstance(width, int) or not isinstance(height, int):
            return False
        return (
            0 < width <= max_width and 0 < height <= max_height
            and width % 2 == 0 and height % 2 == 0
            and (width == max_width or height == max_height)
        )

    def summary(self) -> str:
        parts = []
        if self.video_codec:
            parts.append(f"{self.video_codec} {self.width}x{self.height}")
            if self.is_uhd:
                parts.append("1080p SDR" if self.color_transfer == "smpte2084" else "1080p")
        if self.duration:
            total = int(self.duration)
            parts.append(f"{total // 3600:d}:{total % 3600 // 60:02d}:{total % 60:02d}")
        parts.append(f"{len(self.audio_tracks)} audio track(s)")
        return "  |  ".join(parts)


def _to_float(value) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def _clip_languages(path: Path) -> dict[int, str]:
    """Blu-ray CLPI의 ProgramInfo에서 오디오 PID별 언어를 읽음."""
    if path.suffix.lower() != ".m2ts" or path.parent.name.upper() != "STREAM":
        return {}
    clip = path.parent.parent / "CLIPINF" / f"{path.stem}.clpi"
    result = {}
    try:
        with clip.open("rb") as f:
            magic, offset = struct.unpack(">4s8xI", f.read(16))
            if magic != b"HDMV":
                return {}
            f.seek(offset)
            size, = struct.unpack(">I", f.read(4))
            if size > 1024 * 1024:
                return {}
            data = f.read(size)
            if len(data) != size:
                return {}

        pos = 2
        for _ in range(data[1]):
            count = data[pos + 6]
            pos += 8
            for _ in range(count):
                pid, length = struct.unpack_from(">HB", data, pos)
                pos += 3
                if not length or pos + length > size:
                    return {}
                if length >= 5 and data[pos] in (*range(0x80, 0x87), 0xA1, 0xA2):
                    code = languages.normalize(data[pos + 2:pos + 5].decode("ascii", "replace"))
                    if code:
                        result.setdefault(pid, code)
                pos += length
    except (OSError, struct.error, IndexError):
        return {}
    return result


def parse_probe(path: Path, data: dict) -> MediaInfo:
    """ffprobe JSON 출력을 MediaInfo 로 변환함"""
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    video = next(
        (
            s for s in streams
            if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )

    duration = _to_float(fmt.get("duration"))
    if duration is None and video is not None:
        duration = _to_float(video.get("duration"))

    tracks: list[AudioTrack] = []
    clip_languages = None
    for s in streams:
        if s.get("codec_type") != "audio":
            continue
        tags = {k.lower(): v for k, v in (s.get("tags") or {}).items()}
        language = languages.normalize(tags.get("language"))
        if not language and s.get("id") is not None:
            if clip_languages is None:
                clip_languages = _clip_languages(path)
            if clip_languages:
                try:
                    language = clip_languages.get(int(str(s["id"]), 0))
                except ValueError:
                    pass
        tracks.append(
            AudioTrack(
                stream_index=int(s.get("index", 0)),
                order=len(tracks),
                codec=s.get("codec_name") or "unknown",
                profile=s.get("profile") or "",
                channels=int(s.get("channels") or 0),
                channel_layout=s.get("channel_layout") or "",
                language=language,
                title=tags.get("title") or "",
                is_default=bool((s.get("disposition") or {}).get("default")),
            )
        )

    return MediaInfo(
        path=path,
        duration=duration,
        width=video.get("width") if video else None,
        height=video.get("height") if video else None,
        video_codec=video.get("codec_name") if video else None,
        color_transfer=video.get("color_transfer") if video else None,
        audio_tracks=tracks,
    )


def probe(ffprobe: str, path: Path, timeout: float = 60) -> MediaInfo:
    cmd = [
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    try:
        result = subprocess.run(
            cmd, capture_output=True, timeout=timeout, creationflags=_CREATION_FLAGS
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProbeError(f"ffprobe execution failed: {exc}") from exc
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise ProbeError(message or f"ffprobe exited with code {result.returncode}")
    try:
        data = json.loads(result.stdout.decode("utf-8", "replace"))
    except ValueError as exc:
        raise ProbeError(f"Invalid ffprobe output: {exc}") from exc
    return parse_probe(path, data)
