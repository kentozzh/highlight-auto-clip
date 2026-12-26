from clipper.editor import Proposal, _edit
from clipper.media import Span
from clipper.narrative import Narrative


def test_natural_end_and_dialogue_boundary():
    n = Narrative.model_validate(dict(duration_ms=60000, shots=[Span(0,32000),Span(32000,58500),Span(58500,60000)],
        characters=[], scenes=[dict(id="S", span=Span(32000,58500), event="reaction", evidence="looks away")],
        dialogue=[dict(speaker="A", text="why?", span=Span(32000,34000))]))
    proposal = Proposal(scene_ids=["S"], start_ms=32500, end_ms=58300, omissions=[])
    continuous, spans = _edit(proposal, n, n.scenes)
    assert spans == [continuous] == [Span(32000,58500)]

import subprocess

import pytest

from clipper.editor import Review, Slate, select_highlight


@pytest.fixture(scope="module")
def episode(tmp_path_factory):
    source = tmp_path_factory.mktemp("source") / "episode.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "color=red:s=32x32:r=2:d=32", "-f", "lavfi", "-i",
                    "color=blue:s=32x32:r=2:d=28", "-f", "lavfi", "-i",
                    "sine=frequency=300:duration=60", "-filter_complex",
                    "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-map",
                    "2:a", "-c:v", "libx264", "-c:a", "aac", str(source)], check=True)
    return source


@pytest.mark.parametrize("case", ["independent", "referent", "music", "backstory", "one", "cap", "equal", "continuous", "pruned", "duration", "short"])
def test_blind_audiovisual_screen(episode, tmp_path, case):
    spans = [Span(0,14000), Span(32000,58500), Span(16000,20000), Span(21000,25000)]
    scenes = [dict(id=str(i), span=s, event="hidden-event", evidence="hidden-evidence")
              for i,s in enumerate(spans)]
    narrative = Narrative.model_validate(dict(duration_ms=60000, shots=spans,
                                              characters=[], dialogue=[], scenes=scenes))
    screened = []

    class Viewer:
        def ask(self, prompt, media, schema):
            if schema is Slate:
                assert not media and "hidden-event" in prompt
                count = 1 if case == "one" else 4 if case == "cap" else 2
                proposals = [Proposal(scene_ids=[str(i)], **vars(span))
                             for i,span in enumerate(spans[:count])]
                if case == "duration":
                    proposals.reverse()
                if case in ("referent", "music", "backstory", "equal", "continuous", "pruned"):
                    proposals[-1].omissions = [Span(40000,43000)]
                return Slate(proposals=proposals)
            assert schema is Review and len(media) == 1 and media[0] != episode
            assert "hidden-" not in prompt
            path = str(media[0])
            pixel = subprocess.check_output(["ffmpeg", "-v", "error", "-i", path, "-frames:v", "1",
                                            "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
            blue = pixel[2] > pixel[0]
            duration = float(subprocess.check_output(["ffprobe", "-v", "error", "-select_streams",
                             "a:0", "-show_entries", "stream=duration", "-of", "csv=p=0", path]))
            screened.append((blue, round(duration,1)))
            shortened = blue and duration < 25
            return Review(broken_speech=False, misleading=False,
                          missing_referent=shortened and case == "referent",
                          abrupt_audio=shortened and case == "music",
                          requires_backstory=(not blue and case not in ("duration", "short")) or case == "backstory",
                          opening=5 if (shortened and case == "pruned" or
                                        blue and not shortened and case == "continuous" or
                                        not blue and case == "short") else 4,
                          ending=4, conflict=4, comment="observed reaction")

    decision = select_highlight(episode, narrative, Viewer(), tmp_path)
    if case == "pruned":
        assert decision.spans == [Span(32000,40000), Span(43000,58500)]
    else:
        assert decision.spans == [spans[0 if case in ("one","backstory","duration","short") else 1]]
    assert bool(decision.labels) == (case in ("one", "backstory"))
    if case == "duration":
        assert screened == [(True,26.5), (False,14)]
        return
    assert screened[0] == (False,14)
    if case != "one":
        assert screened[-1 if case != "cap" else 1] == (True,26.5)
    if case in ("referent", "music", "backstory", "equal", "continuous", "pruned"):
        assert screened[1] == (True,23.5)
        candidate = decision.candidates[1]
        assert candidate.pruned_review and candidate.continuous_review
        assert candidate.pruned_spans == [Span(32000,40000), Span(43000,58500)]
        assert candidate.review == (candidate.pruned_review if case == "pruned" else candidate.continuous_review)
    if case == "cap":
        assert len(decision.candidates) == len(screened) == 3

def test_preview_uses_short_scratch_for_long_job_directory(tmp_path, marked_episode):
    workdir = tmp_path / ("w" * max(1, 229 - len(str(tmp_path))))
    span = Span(0, 1000)
    narrative = Narrative(duration_ms=2100, shots=[span], characters=[], dialogue=[],
                          scenes=[{"id": "S", "span": span, "event": "reaction", "evidence": "turn"}])

    class ObservePreview:
        def ask(self, prompt, media, schema):
            if schema is Slate:
                return Slate(proposals=[Proposal(scene_ids=["S"], start_ms=0, end_ms=1000)])
            assert not media[0].is_relative_to(workdir)
            assert media[0].is_file()
            return Review(broken_speech=False, misleading=False, missing_referent=False,
                          abrupt_audio=False, requires_backstory=False, opening=4,
                          ending=4, conflict=4, comment="visible reaction")

    assert select_highlight(marked_episode, narrative, ObservePreview(), workdir).spans == [span]


def test_full_evidence_review_after_pruning(tmp_path, monkeypatch):
    evidence = Span(0, 10000)
    narrative = Narrative(duration_ms=10000, shots=[evidence], characters=[], dialogue=[],
                          scenes=[{"id": "S", "span": evidence, "event": "turn", "evidence": "reaction"}])
    screenings = []
    monkeypatch.setattr("clipper.editor.export", lambda source, spans, *args, **kwargs: screenings.append(spans))

    class Viewer:
        def ask(self, prompt, media, schema):
            if schema is Slate:
                return Slate(proposals=[Proposal(scene_ids=["S"], start_ms=1000, end_ms=9000,
                                                 omissions=[Span(3000, 5000)])])
            return Review(broken_speech=len(screenings) < 3, misleading=False, missing_referent=False,
                          abrupt_audio=False, requires_backstory=False, opening=4, ending=4, conflict=4,
                          comment=str(len(screenings)))

    result = select_highlight(tmp_path / "source", narrative, Viewer(), tmp_path)
    candidate, = result.candidates
    assert screenings == [[Span(1000, 3000), Span(5000, 9000)], [Span(1000, 9000)], [evidence]]
    assert [review.comment for review in (candidate.pruned_review, candidate.continuous_review,
                                          candidate.repaired_review)] == ["1", "2", "3"]
    assert result.spans == [evidence] and not result.labels
