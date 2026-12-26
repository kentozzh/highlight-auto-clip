"""Report observable opening cues, without changing an edit or its quality score."""
import logging
import re
import subprocess
from pathlib import Path

from .media import Span, media_timeout
from .speech import _detector, _speech

_LOG = logging.getLogger(__name__)
_WINDOW = 3000
_LEAD = 1800


def _movement(times, changes, window):
    """Measure sustained picture changes on the playback clock, excluding cuts."""
    if not times or times[0] != 0 or any(not 0 < b - a <= 120 for a, b in zip(times, times[1:])):
        return {}
    # YDIF is the mean absolute luma difference on the 48 x 48 probe. Use
    # elapsed milliseconds so the same pan at 25 and 50 fps has a similar
    # threshold. An isolated flash or a cut cannot start a sustained run.
    runs = []
    early_cut = None
    lead_change = lead_peak = lead_end = 0
    for a, b, delta in zip(times, times[1:], changes[1:]):
        if b >= window:
            break
        if b <= _LEAD:
            lead_change += delta
            lead_peak = max(lead_peak, delta * 40 / (b - a))
            lead_end = b
        if delta >= 20:
            if b <= 120 and early_cut is None:
                early_cut = b
        elif delta * 40 >= .5 * (b - a):
            if runs and runs[-1][1] == a:
                runs[-1] = (runs[-1][0], b)
            else:
                runs.append((a, b))
    sustained = [(a, b) for a, b in runs if b - a >= 120]
    # Only call a prefix static when even the total change is tiny. Never
    # infer a hold from missing frames, sparse shot lists or silent audio.
    still_lead = (lead_end >= _LEAD - 120 and lead_change * 40 < .2 * lead_end
                  and lead_peak < 1 and (not sustained or sustained[0][0] >= _LEAD))
    return dict(first_motion_ms=sustained[0][0] if sustained else None,
                motion_ms=sum(b - a for a, b in sustained), early_cut_ms=early_cut,
                still_lead=still_lead)


def _picture(log: bytes, window: int, cues=None):
    times = [round(float(t) * 1000) for t in re.findall(rb"\bpts_time:([0-9.e+-]+)", log)]
    changes = [float(v) for v in re.findall(rb"lavfi.signalstats.YDIF=([0-9.e+-]+)", log)]
    if not times or len(changes) != len(times):
        return None, None
    black = 0
    match = re.search(rb"black_start:([0-9.e+-]+) black_end:([0-9.e+-]+)", log)
    if match and float(match[1]) == 0:
        end = round(float(match[2]) * 1000)
        # A black run that reaches EOF ends on the timestamp of the last picture.
        black = window if end >= times[-1] else min(end, window)
    # Only label very quiet pictures. A slow zoom, a moving face or a brief
    # action can still carry the entire hook even when nobody speaks.
    deltas = [d for t, d in zip(times, changes) if 0 < t < window]
    quiet = None
    if len(deltas) >= 10 and times[-1] >= window - 120:
        quiet = max(deltas) < 2 and sum(deltas) < .45 * len(deltas)
        if cues is not None:
            cues.update(_movement(times, changes, window))
    return black, quiet


def _probe(path, window, sound, *, cues=None):
    # One short decode. Filter metadata stays on stderr while stdout carries
    # mono PCM. A little right context helps recognize onsets just before 3s.
    command = [
        "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-xerror", "-threads", "2",
        "-t", f"{(window + 256) / 1000:.3f}", "-i", str(path), "-map", "0:V:0",
        "-an", "-vf", "setpts=PTS-STARTPTS,scale=48:48:flags=area,format=yuv420p,"
        "blackdetect=d=0:pix_th=0.035:pic_th=0.98,signalstats,"
        "metadata=mode=print:key=lavfi.signalstats.YDIF", "-f", "null", "-",
    ]
    pcm = ["-map", "0:a:0?", "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"]
    timeout = min(15, media_timeout())
    result = subprocess.run(command + (pcm if sound else []), capture_output=True, timeout=timeout)
    if result.returncode and sound and b"does not contain any stream" in result.stderr:
        result = subprocess.run(command, capture_output=True, timeout=timeout)
        sound = False
    result.check_returncode()
    black, quiet = _picture(result.stderr, window, cues)
    return black, quiet, result.stdout if sound else None


def _catalog(spans, evidence, window):
    """Map source times through every kept part of the first three seconds."""
    shots = getattr(evidence, "shots", ())
    turns = getattr(evidence, "turns", ())
    wait = None
    first = window if shots else None
    source = "shots" if shots else "unavailable"
    elapsed = 0
    for i, span in enumerate(spans):
        if elapsed >= window:
            break
        if i and spans[i - 1].end_ms != span.start_ms and (first is None or elapsed < first):
            first, source = elapsed, "edit"
        stop = min(span.end_ms, span.start_ms + window - elapsed)
        for point in shots:
            # A proxy cut can be displaced by a fraction of a second from
            # the actual first frame (e.g. 13 ms after an episode boundary).
            delta = elapsed + point - span.start_ms
            if span.start_ms < point < stop and 120 <= delta < first:
                first = delta
        for line, _, _ in turns:
            if line.start_ms < stop and span.start_ms < line.end_ms:
                delta = elapsed + max(0, line.start_ms - span.start_ms)
                if wait is None or delta < wait:
                    wait = delta
        elapsed += stop - span.start_ms
    return wait, first, source


def assess_opening(spans, evidence, *, preview: Path | None = None,
                   black_head_ms: int | None = None, voice_runs: list[Span] | None = None) -> dict:
    """Measure a rendered highlight, or estimate from the existing catalog if unavailable.

    Optional VAD runs use the edited playback clock. An empty list is a valid
    observation. Missing transcript data alone cannot establish silence.
    """
    window = min(_WINDOW, sum(s.end_ms - s.start_ms for s in spans))
    wait, first, shot_source = _catalog(spans, evidence, window)
    speech_source = "dialogue" if wait is not None else "unavailable"
    black_source = "qa" if black_head_ms is not None else "unavailable"
    quiet = None
    cues = {}
    speech_ms = None
    if preview is not None and window and (black_head_ms is None or voice_runs is None):
        try:
            black, quiet, audio = _probe(preview, window, voice_runs is None, cues=cues)
            if black_head_ms is None and black is not None:
                black_head_ms, black_source = black, "preview"
            if voice_runs is None:
                if audio is None:
                    wait, speech_source, speech_ms = None, "no_audio", 0
                elif len(audio) >= window * 64:
                    voice_runs = _speech(_detector(), audio, 0)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            _LOG.warning("Opening preview unavailable, retaining catalog estimates: %s", error)
    if voice_runs is not None:
        # Exclude right context and avoid double-counting overlapping runs.
        wait = None
        speech_ms = end = 0
        for v in sorted(voice_runs, key=lambda s: s.start_ms):
            a, b = max(end, v.start_ms), min(window, v.end_ms)
            if a < b:
                if wait is None:
                    wait = a
                speech_ms += b - a
                end = b
        speech_source = "vad"
    if black_head_ms is not None:
        black_head_ms = min(window, max(0, black_head_ms))
    risks = []
    if black_head_ms and black_head_ms >= 200:
        risks.append("开场有连续黑场")
    if window == _WINDOW and not risks:
        if quiet and wait is not None and wait >= _LEAD:
            risks.append("首句较晚，开场画面变化小")
        elif quiet and first == window and wait is None and speech_source in ("vad", "no_audio"):
            risks.append("前三秒画面变化小，未检测到人声")
        elif (cues.get("still_lead") and speech_source in ("vad", "no_audio")
              and (wait is None or wait >= _LEAD) and (first is None or first >= _LEAD)):
            risks.append("前1.8秒画面近乎静止，未检测到人声")
    return dict(window_ms=window, speech_wait_ms=wait, speech_source=speech_source,
                speech_ms=speech_ms, first_motion_ms=cues.get("first_motion_ms"),
                motion_ms=cues.get("motion_ms"), early_cut_ms=cues.get("early_cut_ms"),
                first_shot_ms=first, first_shot_source=shot_source,
                black_head_ms=black_head_ms, black_source=black_source,
                low_motion=quiet, risks=risks)
