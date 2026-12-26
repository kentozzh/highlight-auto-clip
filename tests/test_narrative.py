import pytest
from conftest import ffmpeg
from clipper.narrative import analyze


class Recorded:
    def __init__(self, scenes, dialogue=()):
        self.scenes = scenes
        self.dialogue = dialogue

    def ask(self, prompt, media, schema):
        self.prompt = prompt
        self.media = media
        return schema.model_validate(dict(scenes=self.scenes, dialogue=self.dialogue,
                                          characters=[{"id":"C1", "description":"unidentified visitor"}]))


def scene(end=1000):
    return dict(id="S1", span=dict(start_ms=0,end_ms=end), event="recognizes the ring",
                evidence="The visitor stares at the ring.")


def test_silent_reaction_survives_scene_grouping(rotated_vfr):
    model = Recorded([scene()])
    narrative = analyze(rotated_vfr, model)
    assert narrative.dialogue == []
    assert narrative.scenes[0].event == "recognizes the ring"
    assert narrative.scenes[0].span.end_ms <= narrative.duration_ms
    assert model.media == [rotated_vfr]


def test_reverse_shots_and_subtitle_are_supplied(tmp_path):
    sub = tmp_path / "text.srt"
    sub.write_text("1\n00:00:00,100 --> 00:00:00,900\nI remember.\n", encoding="utf8")
    episode = tmp_path / "reverse.mp4"
    ffmpeg("-f","lavfi","-i","color=black:s=64x48:r=10:d=1",
           "-f","lavfi","-i","color=white:s=64x48:r=10:d=1",
           "-f","lavfi","-i","sine=duration=2","-i",str(sub),
           "-filter_complex","[0:v][1:v]concat=n=2:v=1:a=0[v]","-map","[v]",
           "-map","2:a","-map","3:s","-c:s","mov_text",str(episode))
    model = Recorded([scene(2000)], [dict(span=dict(start_ms=100,end_ms=900),
                                          speaker="C1",text="I remember.")])
    result = analyze(episode, model)
    assert [s.start_ms for s in result.shots] == [0,1000]
    assert len(result.scenes) == 1
    assert result.dialogue[0].speaker == "C1"
    assert result.dialogue[0].text == "I remember."
    assert "1000" in model.prompt and "I remember." in model.prompt
    assert model.media == [episode]


def test_no_story_on_black_screen(tmp_path):
    source = tmp_path / "black.mp4"
    ffmpeg("-f","lavfi","-i","color=black:s=64x48:d=1", str(source))
    with pytest.raises(ValueError, match="story"):
        analyze(source, Recorded([]))


def test_rejects_out_of_bounds_evidence(marked_episode):
    with pytest.raises(ValueError, match="span"):
        analyze(marked_episode, Recorded([scene(999999)]))


def test_correct_whole_groups_using_seconds_without_scaling_short_ms_events():
    from clipper.narrative import Story, normalize_units
    record = Story.model_validate(dict(characters=[], scenes=[scene(34), {
        **scene(240), "id": "S2", "span": {"start_ms": 34, "end_ms": 240}}],
        dialogue=[dict(span=dict(start_ms=100, end_ms=180), speaker="A", text="I"),
                  dict(span=dict(start_ms=235000, end_ms=239000), speaker="B", text="You")]))
    normalize_units(record, 240000)
    normalize_units(record, 240000)
    assert record.scenes[1].span.start_ms == 34000
    assert record.scenes[1].span.end_ms == 240000
    assert record.dialogue[0].span.start_ms == 100


def test_qwen_proxy_keeps_audio_and_validates_responses(marked_episode, monkeypatch, tmp_path):
    import base64
    import httpx
    from clipper import model as adapter
    from clipper.media import probe
    from clipper.narrative import Story
    from pydantic import ValidationError

    # Padding after the MP4 container simulates a high-bitrate source.
    source = tmp_path / "large.mp4"
    source.write_bytes(marked_episode.read_bytes() + bytes(160000))
    monkeypatch.setattr(adapter, "_INLINE_BYTES", 100000)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test")
    monkeypatch.setenv("QWEN_MODEL", "example")
    answers = iter(['{"characters":[],"scenes":[],"dialogue":[]}', '{}'])

    def respond(url, headers, content, timeout):
        from json import loads
        json = loads(b"".join(content))
        assert headers["Authorization"] == "Bearer test"
        assert headers["X-DashScope-DataInspection"] == '{"input":"disable","output":"disable"}'
        parts = json["messages"][0]["content"]
        proxy = tmp_path / "captured.mp4"
        proxy.write_bytes(base64.b64decode(parts[0]["video_url"]["url"].split(",")[1]))
        assert proxy.stat().st_size <= 100000 and probe(proxy).has_audio
        assert json["modalities"] == ["text"] and json["model"] == "example"
        return httpx.Response(200, request=httpx.Request("POST", url),
                              json={"choices":[{"message":{"content":next(answers)}}],
                                    "usage":{"total_tokens":4}})

    monkeypatch.setattr(adapter.httpx, "post", respond)
    model = adapter.QwenModel()
    assert model.ask("Analyze", [source], Story).scenes == []
    with pytest.raises(ValidationError):
        model.ask("Analyze", [source], Story)
    assert model.usage["total_tokens"] == 8
    assert model.usage["requests"] == 2


def test_multistream_analysis_uses_primary_picture_and_sound(tmp_path):
    import base64
    import json
    import subprocess
    from clipper.model import _video

    multi = tmp_path / "alternate.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=black:s=64x48:r=10:d=1",
           "-f", "lavfi", "-i", "color=white:s=64x48:r=10:d=1",
           "-f", "lavfi", "-i", "color=gray:s=128x96:r=10:d=2",
           "-f", "lavfi", "-i", "anullsrc=cl=mono:r=48000:d=2",
           "-f", "lavfi", "-i", "sine=duration=2,aformat=channel_layouts=stereo",
           "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
           "-map", "[v]", "-map", "2:v", "-map", "3:a", "-map", "4:a",
           "-disposition:v:0", "0", "-disposition:v:1", "default",
           "-disposition:a:0", "0", "-disposition:a:1", "default", str(multi))
    model = Recorded([scene()])
    narrative = analyze(multi, model)
    assert [s.start_ms for s in narrative.shots] == [0, 1000]
    assert "('start', 0)" in model.prompt
    data = _video(multi, tmp_path, 1, 7_000_000)["video_url"]["url"]
    captured = tmp_path / "upload.mp4"
    captured.write_bytes(base64.b64decode(data.split(",")[1]))
    streams = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_streams", "-of", "json", str(captured)]))["streams"]
    assert [s["codec_type"] for s in streams] == ["video", "audio"]
    captured_model = Recorded([scene()])
    remux = analyze(captured, captured_model)
    assert "('start', 0)" in captured_model.prompt
    assert [s.start_ms for s in remux.shots] == [0, 1000]


def test_delayed_video_subtitles_are_relative_and_clamped(tmp_path):
    from clipper.media import probe
    import json

    sub = tmp_path / "delayed.srt"
    sub.write_text("1\n00:00:00,100 --> 00:00:00,400\nPast\n\n"
                   "2\n00:00:00,800 --> 00:00:01,400\nStart\n\n"
                   "3\n00:00:02,500 --> 00:00:03,300\nEnd\n", encoding="utf8")
    source = tmp_path / "delayed.mp4"
    ffmpeg("-itsoffset", "1", "-f", "lavfi", "-i", "color=gray:s=64x48:r=10:d=2",
           "-f", "lavfi", "-i", "sine=duration=3", "-i", str(sub),
           "-map", "0:v", "-map", "1:a", "-map", "2:s", "-fps_mode", "passthrough",
           "-c:s", "mov_text", str(source))
    import base64
    from clipper.model import _video
    assert probe(source).video_start_ms == 1000
    data = _video(source, tmp_path, 1, 7_000_000)["video_url"]["url"]
    uploaded = tmp_path / "aligned.mp4"
    uploaded.write_bytes(base64.b64decode(data.split(",")[1]))
    uploaded_info = probe(uploaded)
    assert uploaded_info.video_start_ms == uploaded_info.audio_start_ms == 0
    assert uploaded_info.duration_ms == 2000
    model = Recorded([scene()])
    analyze(source, model)
    assert json.loads(model.prompt.split("Embedded subtitle data: ")[1]) == [
        {"start_ms":0, "end_ms":400, "text":"Start"},
        {"start_ms":1500, "end_ms":2000, "text":"End"}]


def test_qwen_model_defaults_to_verified_omni(monkeypatch):
    from clipper.model import QwenModel

    monkeypatch.setenv("DASHSCOPE_API_KEY", "test")
    monkeypatch.delenv("QWEN_MODEL", raising=False)
    assert QwenModel().model == "qwen3.8-omni-flash"


def test_renamed_matroska_is_encoded_for_inline_mp4(tmp_path, marked_episode):
    import base64
    from clipper.model import _video
    mkv = tmp_path / "source.mp4"
    ffmpeg("-i", str(marked_episode), "-c", "copy", "-f", "matroska", str(mkv))
    data = _video(mkv, tmp_path, 1, 7_000_000)["video_url"]["url"]
    assert base64.b64decode(data.split(",")[1])[4:8] == b"ftyp"


def test_simple_small_mp4_is_uploaded_byte_for_byte(marked_episode, tmp_path):
    import base64
    from clipper.model import _video
    data = _video(marked_episode, tmp_path, 1, 7_000_000)["video_url"]["url"]
    assert base64.b64decode(data.split(",")[1]) == marked_episode.read_bytes()


def test_small_transcode_that_grows_retries_with_compact_av(tmp_path):
    import base64
    from clipper.media import probe
    from clipper.model import _video

    source = tmp_path / "small.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=720x480:rate=30:duration=3",
           "-f", "lavfi", "-i", "sine=duration=3", "-c:v", "libx264", "-crf", "42",
           "-c:a", "aac", "-b:a", "32k", str(source))
    budget = 125000
    assert source.stat().st_size < budget
    url = _video(source, tmp_path, 0, budget)["video_url"]["url"]
    captured = tmp_path / "captured.mp4"
    captured.write_bytes(base64.b64decode(url.split(",")[1]))
    info = probe(captured)
    assert captured.stat().st_size <= budget
    assert info.has_audio and info.width == 512
    assert abs(info.duration_ms - 3000) <= 170


def test_unresolved_speakers_get_stable_anonymous_ids(marked_episode):
    labels = ["C1", "unlisted actor", "Voice1", "unlisted actor"]
    lines = [dict(span=dict(start_ms=i*100, end_ms=(i+1)*100), speaker=label, text=str(i))
             for i, label in enumerate(labels)]
    result = analyze(marked_episode, Recorded([scene()], lines))
    assert [line.speaker for line in result.dialogue] == ["C1", "Voice2", "Voice3", "Voice2"]
    assert [line.text for line in result.dialogue] == ["0", "1", "2", "3"]
    assert [c.description for c in result.characters[1:]] == ["identity unconfirmed"] * 2
