"""Map the upload clock to original files. Missing episodes split the clock into runs."""
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory

from pydantic import BaseModel

from .audio_joins import audio_join_mode, outgoing_filter
from .media import (
    Span, _cuts, _last_packet_duration, _read_timeline, _run, _tail_filter, _verify_export, container_start_ms,
    export, fast_probe,
)
from .narrative import _subtitles


class Track(BaseModel):
    number: int
    start: int
    end: int
    origin: int
    audio: bool
    width: int
    height: int


class Timeline(BaseModel):
    tracks: list[Track]
    ends: list[int]
    subtitles: list[dict]
    issues: list[str]

    def runs(self) -> list[Span]:
        runs = []
        last = -1
        for track in self.tracks:
            contiguous = runs and last + 1 == track.number and runs[-1].end_ms == track.start
            start = runs.pop().start_ms if contiguous else track.start
            runs.append(Span(start, track.end))
            last = track.number
        return runs

    def windows(self, size: int):
        for run in self.runs():
            for start in range(run.start_ms, run.end_ms, size):
                yield Span(start, min(start + size, run.end_ms))

    def pieces(self, span: Span) -> list[tuple[Track, Span]]:
        if not any(r.start_ms <= span.start_ms < span.end_ms <= r.end_ms for r in self.runs()):
            raise ValueError("剪辑区间超出原片或跨越缺失剧集")
        return [(t, Span(max(0, span.start_ms - t.start), min(span.end_ms, t.end) - t.start))
                for t in self.tracks if span.start_ms < t.end and span.end_ms > t.start]


def index_sources(sources: list[Path]) -> Timeline:
    timeline = Timeline(tracks=[], ends=[], subtitles=[], issues=[])
    offset = 0
    for i, source in enumerate(sources, 1):
        try:
            info = fast_probe(source)
            cues = _subtitles(source, info.video_start_ms, info.duration_ms)
        except (OSError, ValueError, TimeoutExpired) as exc:
            timeline.issues.append(f"第 {i} 集无法读取，已隔离（{str(exc)[:180]}）")
        else:
            w, h = info.width, info.height
            if info.rotation % 180:
                w, h = h, w
            timeline.tracks.append(Track(number=i, start=offset, end=offset + info.duration_ms,
                                         origin=info.video_start_ms, audio=info.has_audio,
                                         width=w + w % 2, height=h + h % 2))
            timeline.subtitles.extend({**c, "start_ms": offset + c["start_ms"],
                                        "end_ms": offset + c["end_ms"]} for c in cues)
            offset += info.duration_ms
        timeline.ends.append(offset)
    return timeline


def render(sources: list[Path], timeline: Timeline, span: Span, dest: Path, *,
           variant: str = "highlight", proxy: bool = False, tail_fade_ms: int = 0) -> Path:
    """Create one analysis proxy or one final cut. No batch-sized intermediate."""
    return _render_parts(sources, timeline.pieces(span), dest, variant, proxy, set(), tail_fade_ms=tail_fade_ms)


def render_edit(sources: list[Path], timeline: Timeline, spans: list[Span], dest: Path, *,
                variant: str = "highlight", audio_joins: str | None = None, attenuation_db: int = 0,
                tail_fade_ms: int = 0) -> Path:
    """Render ordered global intervals with a single encode and verification."""
    mode = audio_join_mode(audio_joins)
    if not spans:
        raise ValueError("At least one span is required")
    ordered = []
    for span in spans:
        if (type(span.start_ms) is not int or type(span.end_ms) is not int
                or not 0 <= span.start_ms < span.end_ms
                or (ordered and span.start_ms < ordered[-1].end_ms)):
            raise ValueError(f"Invalid or overlapping edit span {span}")
        if ordered and span.start_ms == ordered[-1].end_ms:
            # No material was deleted. Do not retime a frame or dip the audio.
            span = Span(ordered.pop().start_ms, span.end_ms)
        ordered.append(span)
    if len(ordered) == 1 and not attenuation_db:
        return render(sources, timeline, ordered[0], dest, variant=variant, tail_fade_ms=tail_fade_ms)

    # Even the skipped material must belong to a continuous, readable run.
    timeline.pieces(Span(ordered[0].start_ms, ordered[-1].end_ms))
    parts, joins = [], set()
    for span in ordered:
        if parts:
            joins.add(len(parts))
        parts.extend(timeline.pieces(span))
    return _render_parts(sources, parts, dest, variant, False, joins, mode, attenuation_db, tail_fade_ms)


def _render_parts(sources: list[Path], parts: list[tuple[Track, Span]], dest: Path,
                  variant: str, proxy: bool, joins: set[int], mode: str = "legacy", attenuation_db: int = 0,
                  tail_fade_ms: int = 0) -> Path:
    if variant not in ("highlight", "prefixed"):
        raise ValueError("Unknown export variant")
    if dest.resolve() in {path.resolve() for path in sources}:
        raise ValueError("Output must differ from the sources")
    if proxy and tail_fade_ms:
        raise ValueError("Analysis proxies must keep their original audio")
    first = parts[0][0]
    if not proxy and (len(parts) == 1 or (not first.audio and all(t == first for t, _ in parts))):
        return export(sources[first.number - 1], [local for _, local in parts], variant, dest,
                      attenuation_db=attenuation_db, tail_fade_ms=tail_fade_ms)
    last_highlight = len(parts) - 1
    ending = _tail_filter(parts[-1][1], tail_fade_ms, parts[-1][0].audio)
    if variant == "prefixed":
        parts.append((first, Span(0, first.end - first.start)))
    duration = sum(s.end_ms - s.start_ms for _, s in parts)
    w, h = first.width, first.height
    compact = proxy and duration >= 10_000
    if compact:
        factor = min(1, 512 / max(w, h))
        w, h = (max(2, 2 * round(v * factor / 2)) for v in (w, h))
    inputs, graph, cuts = [], [], []
    elapsed_ms = 0
    for i, (track, cut) in enumerate(parts):
        source = sources[track.number - 1]
        start_ms = track.origin + cut.start_ms
        length_ms = cut.end_ms - cut.start_ms
        # Input -ss is relative to the container, filters use absolute PTS.
        # Keep accurate seeking enabled: otherwise -t starts at the preceding
        # keyframe and a long GOP can truncate the end of this episode.
        origin = container_start_ms(source)
        relative_ms = max(0, start_ms - origin) if origin is not None else max(start_ms, cut.start_ms)
        seek_ms = max(0, relative_ms - 1000) if origin is not None else 0
        if seek_ms:
            inputs.extend(["-ss", f"{seek_ms / 1000:.3f}"])
        read_ms = length_ms + relative_ms - seek_ms + 1000
        inputs.extend(["-t", f"{read_ms / 1000:.3f}", "-threads", "2", "-i", str(source)])
        if proxy:
            start_sample = start_ms * 48
            select = (f"trim=start={start_ms / 1000:.3f}:end={(start_ms + length_ms) / 1000:.3f},"
                      "setpts=PTS-STARTPTS")
        else:
            index = _read_timeline(source)
            selected, = _cuts(index, [cut], "highlight")
            cuts.append(selected)
            start_sample = round(index.origin * 48000) + cut.start_ms * 48
            first_pts = round((index.origin + index.frames[selected.first_frame]) * 1_000_000)
            last_pts = round((index.origin + index.frames[selected.past_frame - 1]) * 1_000_000)
            shift = (elapsed_ms - cut.start_ms) * 1000 - round(index.origin * 1_000_000)
            # A non-aligned in point advances only the first picture. Keep all
            # following pictures on the audio clock, including across joins.
            select = (f"settb=AVTB,trim=start_pts={first_pts - 1}:end_pts={last_pts + 2},"
                      f"setpts='if(eq(N,0),{elapsed_ms * 1000},PTS+({shift}))'")
            last_duration = _last_packet_duration(index, selected)
        graph.append(
            f"[{i}:V:0]{select},"
            f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2:reset_sar=1,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p[v{i}]"
        )
        # Keep preroll through apad. A cut at the very end of a picture track
        # can be entirely after its last AAC packet; it still needs silence.
        preroll = (relative_ms - seek_ms) * 48 if track.audio else 0
        sound = (f"[{i}:a:0]asettb=1/48000,asetpts=PTS-({start_sample - preroll}),"
                 "aresample=48000:async=1:first_pts=0:min_hard_comp=0.001,"
                 "aformat=channel_layouts=stereo,apad" if track.audio else "anullsrc=r=48000:cl=stereo")
        # Jump de-clicking is independent of the optional clip release.
        # Neither applies to the appended full episode.
        fade = min(8, length_ms // 2) * 48
        envelope = ending if i == last_highlight else ""
        if track.audio and fade >= 5 * 48:
            if i in joins:
                envelope += f",afade=t=in:ss=0:ns={fade}"
            if i + 1 in joins:
                if mode == "adaptive":
                    envelope += outgoing_filter(sources, parts[i], parts[i+1])
                envelope += f",afade=t=out:ss={length_ms * 48 - fade}:ns={fade}"
        graph.append(f"{sound},atrim=start_sample={preroll}:end_sample={preroll + length_ms * 48},"
                     f"asetpts=PTS-STARTPTS{envelope}[a{i}]")
        elapsed_ms += length_ms
    video = "[v]"
    encoder = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
    if proxy:
        labels = "".join(f"[v{i}][a{i}]" for i in range(len(parts)))
        graph.append(f"{labels}concat=n={len(parts)}:v=1:a=1[v][audio]")
    else:
        # The AV concat filter pads to the longest stream at each join. Build
        # the two tracks separately to avoid accumulating frame-rounding errors.
        videos = "".join(f"[v{i}]" for i in range(len(parts)))
        audios = "".join(f"[a{i}]" for i in range(len(parts)))
        graph.append(f"{videos}interleave=nb_inputs={len(parts)}[v]")
        level = f",volume=-{int(attenuation_db)}dB" if attenuation_db else ""
        graph.append(f"{audios}concat=n={len(parts)}:v=0:a=1{level}[audio]")
        last_packet = sum(c.past_frame - c.first_frame for c in cuts) - 1
        encoder.extend(["-bf", "0", "-video_track_timescale", "1000000", "-bsf:v",
                        f"setts=duration='if(eq(N,{last_packet}),{last_duration},DURATION)'"])
    if compact:
        graph.append("[v]fps=6[proxy]")
        video = "[proxy]"
        rate = min(850_000, int(7_000_000 * 8 * .78 * 1000 / duration) - 48_000)
        # Frame-threaded VBV rate control can move scores across the scene
        # detector threshold when two jobs share the CPU. Keep each small
        # proxy deterministic and parallelize at window level instead.
        encoder = ["-c:v", "libx264", "-threads:v", "1", "-preset", "veryfast", "-b:v", str(rate),
                   "-maxrate", str(rate), "-bufsize", str(rate), "-ac", "1", "-b:a", "48k"]
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as folder:
        path = Path(folder) / "clip.mp4"
        _run("ffmpeg", "-v", "error", "-xerror", "-nostdin", "-copyts", *inputs,
             "-filter_complex_threads", "2", "-filter_complex", ";".join(graph),
             "-map", video, "-map", "[audio]", "-fps_mode", "passthrough",
             "-enc_time_base:v", "1:1000000", *encoder, "-c:a", "aac", "-t", f"{duration/1000:.3f}",
             "-movflags", "+faststart", str(path))
        if not proxy:
            _verify_export(path, cuts, has_audio=True)
            _run("ffmpeg", "-v", "error", "-xerror", "-nostdin", "-i", str(path), "-map", "0", "-f", "null", "-")
        path.replace(dest)
    return dest
