"""Source presentation timelines and verified MP4 exports."""

import bisect
import json
import logging
import math
import os
import subprocess
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Literal


Variant = Literal["highlight", "prefixed"]
_AUDIO_RATE = 48000
BED_RELEASES_MS = (640, 480, 320)


@dataclass(frozen=True)
class Span:
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class SourceInfo:
    duration_ms: int
    video_start_ms: int
    frame_pts_ms: tuple[float, ...]
    rotation: int
    audio_start_ms: int | None
    has_audio: bool
    width: int
    height: int


@dataclass(frozen=True)
class _Timeline:
    info: SourceInfo
    video_index: int
    audio_index: int | None
    origin: Fraction
    frames: tuple[Fraction, ...]
    seekable: bool = False


def media_timeout() -> float:
    """Maximum wall time per media subprocess, including validation."""
    seconds = float(os.getenv("CLIPPER_MEDIA_TIMEOUT_SECONDS", "1800"))
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("CLIPPER_MEDIA_TIMEOUT_SECONDS must be positive and finite")
    return seconds


def _run(program: str, *arguments: str) -> bytes:
    result = subprocess.run([program, *arguments], capture_output=True, timeout=media_timeout())
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"{program}: {detail or 'media processing failed'}")
    return result.stdout


def _probe(source: Path, *options: str) -> dict:
    return json.loads(_run("ffprobe", "-v", "error", *options, "-of", "json", str(source)))


def _stream_start(stream: dict, fallback: Fraction) -> Fraction:
    if "start_pts" in stream:
        return Fraction(stream["start_pts"]) * Fraction(stream["time_base"])
    start = stream.get("start_time")
    return Fraction(start) if start not in (None, "N/A") else fallback


def _identity(source: Path) -> tuple[Path, int, int, int, int, int]:
    path = source.resolve()
    info = path.stat()
    return path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=64)
def _streams(identity: tuple) -> tuple[dict, dict | None, dict]:
    metadata = _probe(identity[0], "-show_streams", "-show_format")
    streams = metadata["streams"]
    video = next((stream for stream in streams if stream["codec_type"] == "video"
                  and not stream.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise ValueError("Source contains no video stream")
    audio = next((stream for stream in streams if stream["codec_type"] == "audio"), None)
    return video, audio, metadata.get("format", {})


def container_start_ms(source: Path) -> int | None:
    """Origin for FFmpeg input -ss, which can precede the first picture."""
    _, _, fmt = _streams(_identity(source))
    start = fmt.get("start_time")
    return None if start in (None, "N/A") else round(Fraction(start) * 1000)


def _info(video, audio, origin: Fraction, duration: Fraction, frames=()) -> SourceInfo:
    rotation = next((round(entry["rotation"]) for entry in video.get("side_data_list", [])
                     if "rotation" in entry), 0)
    return SourceInfo(
        duration_ms=math.ceil(duration * 1000),
        video_start_ms=round(origin * 1000),
        frame_pts_ms=tuple(float(time * 1000) for time in frames),
        rotation=rotation,
        audio_start_ms=round(_stream_start(audio, origin) * 1000) if audio is not None else None,
        has_audio=audio is not None,
        width=int(video["width"]),
        height=int(video["height"]),
    )


def _indexed_mp4(video: dict, fmt: dict, *, metadata_only: bool = False) -> bool:
    # HEVC can use a verified CFR sample table for the episode clock only.
    # Keep decoded frame selection and the existing seek policy for exports.
    avc = video["codec_name"] == "h264"
    hevc = (metadata_only and video["codec_name"] == "hevc"
            and video.get("codec_tag_string") in {"hvc1", "hev1"}
            and type(video.get("start_pts")) is int and video["start_pts"] >= 0)
    return (
        "mp4" in fmt.get("format_name", "").split(",") and (avc or hevc)
        and "start_pts" in video and int(video.get("duration_ts", 0)) > 0
        and int(video.get("nb_frames", 0)) > 0
    )


def fast_probe(source: Path) -> SourceInfo:
    """Return stream metadata without a frame index for ordinary CFR MP4s.

    Call probe() when actual frame timestamps are required. Irregular inputs
    retain the presentation timeline fallback, including their frame index.
    """
    identity = _identity(source)
    video, audio, fmt = _streams(identity)
    if (_indexed_mp4(video, fmt, metadata_only=True)
            and video.get("avg_frame_rate") == video.get("r_frame_rate")
            and video.get("avg_frame_rate") not in (None, "0/0", "0/1")):
        duration = int(video["duration_ts"]) * Fraction(video["time_base"])
        if duration * Fraction(video["avg_frame_rate"]) == int(video["nb_frames"]):
            if video["codec_name"] == "h264":
                return _info(video, audio, _stream_start(video, Fraction(0)), duration)
            try:
                if _verified_packets(identity[0], video, constant=True):
                    return _info(video, audio, _stream_start(video, Fraction(0)), duration)
            except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
                # A missing packet table need not make a decodable episode unavailable.
                pass
    return _timeline(identity).info


def _verified_packets(source: Path, video: dict, *, constant: bool = False) -> list[dict] | None:
    """Check the entire presentation clock, including the very last sample."""
    packets = _probe(
        source, "-select_streams", str(video["index"]), "-show_packets",
        "-show_entries", "packet=pts,duration,flags",
    ).get("packets", [])
    if (len(packets) != int(video["nb_frames"])
            or any("pts" not in p or "duration" not in p or "flags" not in p
                   or "D" in p["flags"] or "C" in p["flags"]
                   for p in packets)):
        return None
    packets.sort(key=lambda p: p["pts"])
    first = int(video["start_pts"])
    end = first + int(video["duration_ts"])
    if packets[0]["pts"] != first or "K" not in packets[0]["flags"]:
        return None
    # A discontinuity, edit list or ambiguous B-frame duration is resolved by
    # the decoder below. Fractional/VFR presentation intervals remain exact.
    for i, p in enumerate(packets):
        next_pts = packets[i + 1]["pts"] if i + 1 < len(packets) else end
        if p["duration"] <= 0 or p["pts"] + p["duration"] != next_pts:
            return None
        if constant and p["duration"] != packets[0]["duration"]:
            return None
    return packets


def _packet_index(source: Path, video: dict, audio: dict | None, fmt: dict) -> _Timeline | None:
    if not _indexed_mp4(video, fmt):
        return None
    packets = _verified_packets(source, video)
    if not packets:
        return None
    first = int(video["start_pts"])
    end = first + int(video["duration_ts"])
    base = Fraction(video["time_base"])
    frames = tuple((p["pts"] - first) * base for p in packets)
    info = _info(video, audio, first * base, (end - first) * base, frames)
    seekable = (first >= 0 and fmt.get("start_time") == "0.000000"
                and (audio is None or audio.get("start_pts") == 0))
    return _Timeline(info, video["index"], audio["index"] if audio else None, first * base,
                     frames, seekable)


def _read_timeline(source: Path) -> _Timeline:
    return _timeline(_identity(source))


@lru_cache(maxsize=8)
def _timeline(identity: tuple) -> _Timeline:
    source = identity[0]
    video, audio, fmt = _streams(identity)
    indexed = _packet_index(source, video, audio, fmt)
    if indexed is not None:
        return indexed

    records = _probe(
        source, "-select_streams", str(video["index"]), "-show_frames",
        "-show_entries", "frame=best_effort_timestamp,duration,pkt_duration",
    ).get("frames", [])
    if not records or any("best_effort_timestamp" not in frame for frame in records):
        raise ValueError("Source contains no usable presentation timestamps")

    time_base = Fraction(video["time_base"])
    origin = int(records[0]["best_effort_timestamp"]) * time_base
    frames = tuple(int(frame["best_effort_timestamp"]) * time_base - origin for frame in records)
    if any(b <= a for a, b in zip(frames, frames[1:])):
        raise ValueError("Source presentation timestamps must be strictly increasing")

    last_duration = records[-1].get("duration") or records[-1].get("pkt_duration")
    if last_duration:
        end = frames[-1] + int(last_duration) * time_base
    elif "duration_ts" in video:
        end = _stream_start(video, origin) + int(video["duration_ts"]) * time_base - origin
    else:
        rate = Fraction(video.get("avg_frame_rate", "0/1").replace("0/0", "0/1"))
        step = frames[-1] - frames[-2] if len(frames) > 1 else (1 / rate if rate else time_base)
        end = frames[-1] + step
    end = max(end, frames[-1] + time_base)

    info = _info(video, audio, origin, end, frames)
    return _Timeline(info, video["index"], audio["index"] if audio else None, origin, frames)


def probe(source: Path) -> SourceInfo:
    """Read the primary video's timeline relative to its first displayed frame."""
    return _read_timeline(source).info


@dataclass(frozen=True)
class _Cut:
    span: Span
    first_frame: int
    past_frame: int


def _cuts(timeline: _Timeline, spans: list[Span], variant: Variant, tail: Span | None = None) -> list[_Cut]:
    if variant not in ("highlight", "prefixed"):
        raise ValueError("Unknown export variant")
    if not spans:
        raise ValueError("At least one span is required")
    previous_end = 0
    cuts = []
    for span in spans:
        if not (
            type(span.start_ms) is int and type(span.end_ms) is int
            and previous_end <= span.start_ms < span.end_ms <= timeline.info.duration_ms
        ):
            raise ValueError(f"Invalid or overlapping source span {span}")
        first = bisect.bisect_left(timeline.frames, Fraction(span.start_ms, 1000))
        past = bisect.bisect_left(timeline.frames, Fraction(span.end_ms, 1000))
        if first == past:
            raise ValueError(f"Source span contains no displayed frame: {span}")
        cuts.append(_Cut(span, first, past))
        previous_end = span.end_ms
    if variant == "prefixed":
        tail = tail or Span(0, timeline.info.duration_ms)
        cuts.extend(_cuts(timeline, [tail], "highlight"))
    return cuts


def _video_filter(timeline: _Timeline, groups: list[list[_Cut]]) -> str:
    selectors = []
    elapsed_us = 0
    # The prefix repeats the source, so decode it through a second input. Merging
    # the two monotonic streams with interleave preserves variable frame timing.
    for input_index, group in enumerate(groups):
        ranges = []
        points = "PTS"
        selected = 0
        for cut in group:
            if timeline.seekable:
                # -copyts keeps the original clock after input seeking. Compare
                # absolute presentation times, not post-seek frame numbers.
                first = round(timeline.frames[cut.first_frame] * 1_000_000)
                last = round(timeline.frames[cut.past_frame - 1] * 1_000_000)
                ranges.append(f"between(pts,{first - 1},{last + 1})")
            else:
                ranges.append(f"between(n,{cut.first_frame},{cut.past_frame - 1})")
            shift = elapsed_us - cut.span.start_ms * 1000
            # Start the first retained picture at the splice and keep the remaining
            # pictures at their source-relative times against the audio.
            points = f"if(eq(N,{selected}),{elapsed_us},if(gte(N,{selected}),PTS+({shift}),{points}))"
            selected += cut.past_frame - cut.first_frame
            elapsed_us += (cut.span.end_ms - cut.span.start_ms) * 1000
        label = "video" if len(groups) == 1 else f"v{input_index}"
        origin = str(round(timeline.origin * 1_000_000)) if timeline.seekable else "STARTPTS"
        selectors.append(
            f"[{input_index}:{timeline.video_index}]settb=AVTB,setpts=PTS-{origin},"
            f"select='{'+'.join(ranges)}',setpts='{points}',"
            f"scale=ceil(iw/2)*2:ceil(ih/2)*2[{label}]"
        )
    if len(groups) > 1:
        selectors.append("[v0][v1]interleave=nb_inputs=2[video]")
    return ";".join(selectors)


def _last_packet_duration(timeline: _Timeline, cut: _Cut) -> int:
    # The encoder's nominal frame duration can extend past a non-frame-aligned
    # out point. The muxer derives all earlier durations from adjacent packets.
    if cut.past_frame - cut.first_frame == 1:
        return (cut.span.end_ms - cut.span.start_ms) * 1000
    return max(1, cut.span.end_ms * 1000 - round(timeline.frames[cut.past_frame - 1] * 1000000))


def _tail_filter(span: Span, fade_ms: int, has_audio: bool) -> str:
    """Apply a stored envelope only to the last kept highlight segment."""
    length = span.end_ms - span.start_ms
    if (type(fade_ms) is not int or not 0 <= fade_ms <= length
            or (fade_ms > 144 and fade_ms not in BED_RELEASES_MS)):
        raise ValueError("Invalid tail fade duration")
    if not fade_ms:
        return ""
    if not has_audio:
        raise ValueError("A tail fade requires an audio track")
    samples = _AUDIO_RATE // 1000
    return f",afade=t=out:ss={(length - fade_ms)*samples}:ns={fade_ms*samples}:curve=hsin"


def _audio_filter(timeline: _Timeline, groups: list[list[_Cut]], offsets: list[int],
                  ending: str = "") -> str:
    filters = []
    segments = []
    for index, (group, offset) in enumerate(zip(groups, offsets, strict=True)):
        origin = round(timeline.origin * _AUDIO_RATE) + offset * (_AUDIO_RATE // 1000)
        sources = "".join(f"[a{index}_{i}]" for i in range(len(group)))
        # Restore missing AAC packets on the source clock. Otherwise gaps below
        # the default 100 ms threshold accumulate differently after a seek.
        filters.append(
            f"[{index}:{timeline.audio_index}]asettb=1/{_AUDIO_RATE},asetpts=PTS-({origin}),"
            f"aresample={_AUDIO_RATE}:async=1:first_pts=0:min_hard_comp=0.001,apad,"
            f"asplit={len(group)}{sources}"
        )
        for i, cut in enumerate(group):
            start = (cut.span.start_ms - offset) * (_AUDIO_RATE // 1000)
            end = (cut.span.end_ms - offset) * (_AUDIO_RATE // 1000)
            label = f"[cut{index}_{i}]"
            release = ending if index == 0 and i == len(group)-1 else ""
            filters.append(f"[a{index}_{i}]atrim=start_sample={start}:end_sample={end},"
                           f"asetpts=PTS-STARTPTS{release}{label}")
            segments.append(label)
    filters.append(f"{''.join(segments)}concat=n={len(segments)}:v=0:a=1[audio]")
    return ";".join(filters)


def _verify_export(output: Path, cuts: list[_Cut], has_audio: bool) -> None:
    streams = _probe(output, "-show_streams")["streams"]
    expected = ["h264", "aac"] if has_audio else ["h264"]
    if [stream["codec_name"] for stream in streams] != expected:
        raise ValueError("Export is missing a required stream")
    frames = sum(cut.past_frame - cut.first_frame for cut in cuts)
    duration = sum(cut.span.end_ms - cut.span.start_ms for cut in cuts) / 1000
    if int(streams[0].get("nb_frames", 0)) != frames:
        raise ValueError("Exported frame count does not match the edit")
    for stream in streams:
        tolerance = 0.025 if stream["codec_type"] == "audio" else 0.002
        if (abs(float(stream.get("duration", -1)) - duration) > tolerance
                or abs(float(stream.get("start_time", -1))) > tolerance):
            raise ValueError("Exported timestamps do not match the edit")


def export(
    source: Path, spans: list[Span], variant: Variant, output: Path, *, prefer_nvenc: bool = True,
    tail: Span | None = None, attenuation_db: int = 0, tail_hold_ms: int = 0, tail_fade_ms: int = 0,
) -> Path:
    """Write a new MP4 and publish it only after all output streams decode."""
    if source.resolve() == output.resolve():
        raise ValueError("Output must differ from the source")
    timeline = _read_timeline(source)
    cuts = _cuts(timeline, spans, variant, tail)
    if type(tail_hold_ms) is not int or not (0 <= tail_hold_ms <= 120 or 160 <= tail_hold_ms <= 400):
        raise ValueError("Invalid picture hold duration")
    if tail_hold_ms:
        # Drop only the leaked pictures. The kept picture remains on screen
        # until the original audio boundary, including before a full episode.
        i = len(spans) - 1
        last = cuts[i]
        boundary = Fraction(last.span.end_ms - tail_hold_ms, 1000)
        past = bisect.bisect_left(timeline.frames, boundary)
        count = last.past_frame - past
        if tail_hold_ms > 120:
            if len(spans) != 1 or last.span.end_ms-last.span.start_ms < 6000 or not 5 <= count <= 12:
                raise ValueError("Invalid transition hold")
        elif not 1 <= count <= 3:
            raise ValueError("Invalid short picture hold")
        if (past <= last.first_frame
                or timeline.frames[past] - boundary >= Fraction(1, 1000)
                or boundary - timeline.frames[past - 1] > Fraction(80, 1000)):
            raise ValueError("Picture hold does not match a short frame-aligned tail")
        cuts[i] = _Cut(last.span, last.first_frame, past)
    groups = [cuts[:-1], cuts[-1:]] if variant == "prefixed" else [cuts]
    ending = _tail_filter(groups[0][-1].span, tail_fade_ms, timeline.info.has_audio)
    filters = [_video_filter(timeline, groups)]
    inputs = []
    offsets = []
    for group in groups:
        offset = 0
        if timeline.seekable:
            # Let the demuxer seek back to a keyframe. Keep one second of
            # preroll for audio resampling and lookahead for reordered video.
            offset = max(0, group[0].span.start_ms - 1000)
            if offset:
                inputs.extend(["-ss", f"{offset / 1000:.3f}"])
            seconds = (group[-1].span.end_ms - offset) / 1000 + float(timeline.origin) + 1
            inputs.extend(["-t", f"{seconds:.3f}"])
        offsets.append(offset)
        inputs.extend(["-i", str(source)])
    last_packet = sum(cut.past_frame - cut.first_frame for cut in cuts) - 1
    last_duration = _last_packet_duration(timeline, cuts[-1])
    packet_duration = f"setts=duration='if(eq(N,{last_packet}),{last_duration},DURATION)'"
    audio_args = []
    if timeline.info.has_audio:
        filters.append(_audio_filter(timeline, groups, offsets, ending))
        audio_args = ["-map", "[audio]", "-c:a", "aac"]
        if attenuation_db:
            filters.append(f"[audio]volume=-{int(attenuation_db)}dB[protected]")
            audio_args[1] = "[protected]"

    output.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=output.parent, prefix=".export-", suffix=".mp4")
    os.close(handle)
    temporary = Path(name)
    ffmpeg = ["-nostdin", "-hide_banner", "-loglevel", "error", "-xerror"]
    def encode(*encoder_args: str) -> None:
        _run(
            "ffmpeg", *ffmpeg, "-y", "-copyts", *inputs,
            "-filter_complex_threads", "2", "-filter_complex", ";".join(filters),
            "-map", "[video]", *encoder_args, "-pix_fmt", "yuv420p",
            "-fps_mode", "passthrough", "-enc_time_base:v", "1:1000000", "-bf", "0",
            "-bsf:v", packet_duration, "-video_track_timescale", "1000000",
            *audio_args, "-movflags", "+faststart", str(temporary),
        )

    try:
        if prefer_nvenc:
            try:
                encode("-c:v", "h264_nvenc", "-rc", "vbr", "-cq", "23", "-b:v", "0")
            except ValueError as error:
                logging.getLogger(__name__).warning("NVENC export failed, retrying with libx264: %s", error)
                encode("-c:v", "libx264")
        else:
            encode("-c:v", "libx264")
        _verify_export(temporary, cuts, timeline.info.has_audio)
        _run("ffmpeg", *ffmpeg, "-i", str(temporary), "-map", "0", "-f", "null", "-")
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    return output
