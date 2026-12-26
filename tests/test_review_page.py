"""No network or service dependencies in local review packages."""
import hashlib
import json

import pytest

from scripts.review_page import build


def package(tmp_path):
    name = "独立版 #1.mp4"
    (tmp_path / name).write_bytes(b"local video")
    entry = dict(url=name, passed=True, sha256=hashlib.sha256(b"local video").hexdigest())
    row = dict(index=1, title="</script><script>alert(1)</script>",
               files={"highlight": entry.copy(), "prefixed": entry.copy()})
    return dict(count=1, file_count=2, files=[row])


def test_offline_payload_and_existing_page(tmp_path):
    data = package(tmp_path)
    (tmp_path / "manifest.json").write_text(json.dumps(data), encoding="utf8")
    html = build(tmp_path).read_text(encoding="utf8")
    assert data["files"][0]["title"] not in html
    assert "%20%231.mp4" in html and "__PAYLOAD__" not in html
    assert "http://" not in html and "https://" not in html
    with pytest.raises(FileExistsError):
        build(tmp_path)


@pytest.mark.parametrize("fault", ["truncated", "missing", "unverified", "outside", "changed"])
def test_fail_closed_without_partial_page(tmp_path, fault):
    data = package(tmp_path)
    files = data["files"][0]["files"]
    if fault == "truncated":
        data["count"] = 2
    elif fault == "missing":
        del files["highlight"]
    elif fault == "unverified":
        files["highlight"]["passed"] = False
    elif fault == "outside":
        files["prefixed"]["url"] = "../missing.mp4"
    else:
        files["highlight"]["sha256"] = "0" * 64
    (tmp_path / "manifest.json").write_text(json.dumps(data), encoding="utf8")
    with pytest.raises((OSError, ValueError)):
        build(tmp_path)
    assert not (tmp_path / "review.html").exists()


def test_offline_first_view_and_per_answer_context(tmp_path):
    from conftest import ffmpeg
    from playwright.sync_api import sync_playwright
    from scripts.review_feedback import report

    # Chromium can play VP9 without a platform H.264 decoder. No user media or network.
    video = tmp_path / "样片.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=blue:s=64x64:d=1.2:r=20", "-an", "-c:v", "libvpx-vp9",
           "-threads", "1", str(video))
    media = dict(url=video.name, passed=True, sha256=hashlib.sha256(video.read_bytes()).hexdigest(),
                 duration_ms=1200, prefix_boundary_ms=1200)
    rows = [dict(id="show", index=i, rank=i, title=f"剧情{i}", series="剧名", first_episode=i, last_episode=i,
                 labels=[], opening=4, ending=5, conflict=4, comment="评语", original_title="原标题",
                 files=dict(highlight=media, prefixed=media)) for i in (1, 2)]
    rows[0]["source_names"] = ["原片_11.mp4"]
    data = dict(count=2, file_count=4, files=rows)
    (tmp_path / "manifest.json").write_text(json.dumps(data), encoding="utf8")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(offline=True)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(build(tmp_path).as_uri())
        assert page.locator("#notes").is_hidden()
        assert page.locator("#export").is_disabled()
        page.locator('[data-choice="clear"]').click()
        page.locator("video").evaluate("v=>v.play()")
        page.wait_for_function("video.ended && watched.has(1)", timeout=5000)
        assert "未完整播放" in page.locator('[data-field="choice"]').inner_text()
        page.locator('[value="hooked"]').click()
        page.locator('[value="complete"]').click()
        page.locator("#mode").click()
        assert "批内第 1 集" in page.locator("#info").inner_text()
        assert "原片_11.mp4" in page.locator("#sources").inner_text()
        assert "剧情2" not in page.locator("#sel").inner_text()
        page.locator("#mode").click()
        page.locator('[value="abrupt"]').click()
        page.locator("#next").click()
        page.wait_for_function("video.readyState>=1")
        page.locator("video").evaluate("v=>{v.currentTime=v.duration-.2;return v.play()}")
        page.wait_for_function("video.ended", timeout=5000)
        page.locator('[data-field="opening"] [value="unsure"]').click()
        page.locator("#prefixed").click()
        page.locator("#highlight").click()
        page.locator('[value="smooth"]').click()
        page.locator("#mode").click()
        assert page.locator("#sources").is_hidden()
        assert "批内" not in page.locator("#info").inner_text()
        for width in (1280, 390):
            page.set_viewport_size({"width": width, "height": 850})
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        with page.expect_download() as download:
            page.locator("#export").click()
        records = json.loads(download.value.path().read_text(encoding="utf8"))
        assert records[0]["choice"] == "clear" and records[0]["saw_context"] is False
        assert records[1]["choice"] is records[1]["saw_context"] is None
        counts = report(data, [records])["questions"]
        assert counts["choice"]["incomplete_playback"] == 1
        assert counts["opening"]["first"]["hooked"] == 1
        assert counts["opening"]["incomplete_playback"] == 1
        assert counts["ending"]["first"]["complete"] == 1
        assert counts["audio"]["after_context"] == 2
        page.locator('[data-choice=""]').click()
        page.locator("#prev").click()
        page.locator('[data-choice=""]').click()
        assert page.locator("#export").is_disabled()
        assert not errors
        browser.close()
