import socket
from pathlib import Path
from threading import Event, Thread

import uvicorn
from playwright.sync_api import expect, sync_playwright

from clipper import web


def _view_result(page, batch):
    page.goto(f"http://127.0.0.1/batches/{batch}/view")
    expect(page.locator("#results article h3")).to_have_count(1)


def _open_ranked_batches(browser, batches):
    assets = Path(web.__file__).parent / "static"

    def respond(route):
        name = route.request.url.rsplit("/", 1)[-1]
        if name in batches:
            items, timings = batches[name]
            return route.fulfill(json=dict(sources=["show.mp4"], highlights=items, counts={"completed": 1},
                                           state="completed", highlight_count=len(items), timings=timings))
        if name == "view":
            return route.fulfill(path=assets / "index.html")
        if name in {"app.js", "upload.js", "style.css", "tokens.css", "base.css"}:
            return route.fulfill(path=assets / name)
        route.abort()

    page = browser.new_page(viewport={"width": 390, "height": 820})
    page.route("**/*", respond)
    _view_result(page, next(iter(batches)))
    return page


def test_usage_panel_distinguishes_wall_time_requests_and_overlap():
    usage = dict(
        analysis=dict(requests=4, total_tokens=12002, response_ms=24450, retries=1,
                      timeouts=1, analysis_read_timeouts=1, shortened_reads=1),
        ranking=dict(requests=1, total_tokens=500, response_ms=850),
        review=dict(requests=2, total_tokens=1345, response_ms=4100, media_prepare_ms=1800,
                    media_prepared=1, media_cache_hits=1, rate_limits=1, timeouts=2, private="do not display"),
    )
    current = dict(wall_seconds=20.5, analysis_wall_seconds=13, selection_wall_seconds=6.5,
                   publish_wall_seconds=1, review_cache_hits=3, model_usage=usage,
                   bound_exchanges=2, grounded_order=dict(previous_rank=6, rank=2),
                   audio_faults=dict(positions={"end":1}, sources={"speech":1}),
                   focused_repairs=1, skipped_repairs=dict(cut_into_next_line=1),
                   omitted_quotes=[dict(event_id="W0-S3")],
                   model_cost=dict(estimated_cny=0.01347, metered_requests=6, requests=7,
                                   phase_cny={"review": 0.0022}),
                   screenings=dict(accepted=1, rejected=1, reasons={"event_mismatch": 1, "abrupt_audio": 1}),
                   exports={"highlight": dict(ready=2, reused=1, failed=0, seconds=0.05),
                            "prefixed": dict(ready=1, reused=0, failed=1, seconds=0.95)},
                   prefetch=dict(scheduled=4, used=2, discarded=1, failures=1, overlap_seconds=2.3,
                                 media_prepared=2, media_failures=1, media_seconds=1.25))
    reports = {"legacy": ([], dict(wall_seconds=5.2)), "current": ([], current),
               "cache": ([], dict(wall_seconds=0.25, model_usage={}, review_cache_hits=1)),
               "missing": ([], dict(model_usage={"analysis": {"requests": 1}}))}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = _open_ranked_batches(browser, reports)
        panels = page.locator("#results article")
        expect(panels.locator(".usage")).to_have_count(0)
        _view_result(page, "current")
        info = panels.filter(has_text="current").locator(".usage")
        summary = info.locator("summary")
        expect(summary).to_contain_text("本次耗时与用量")
        expect(summary).to_contain_text("7 次模型请求")
        expect(summary).to_contain_text("13,847 Token")
        expect(summary).to_contain_text("已上报用量约 ¥0.0135")
        elapsed = info.get_by_text("剧情分析 13.0 秒 · 选片与复核 6.5 秒 · 导出 1.0 秒")
        expect(elapsed).to_be_hidden()
        summary.click()
        expect(elapsed).to_be_visible()
        expect(info).to_contain_text("剧情分析 · 4 次请求 · 12,002 Token · 累计响应 24.45 秒 · 重试 1 次")
        expect(info).to_contain_text("成片复核 · 2 次请求 · 1,345 Token · 累计响应 4.10 秒")
        expect(info).to_contain_text("限流 1 次 · 超时 2 次")
        expect(info).to_contain_text("复用复核结果 3 次")
        expect(info).to_contain_text("提前准备送审视频 2 条 · 准备失败 1 条 · 累计 1.25 秒")
        expect(info).to_contain_text("有 2 个提名标明起因和回应的对白位置")
        expect(info).to_contain_text("有对白佐证的问答从候选第 6 位提前到第 2 位")
        expect(info).to_contain_text("有 1 次试剪的引文在相邻集")
        expect(info).to_contain_text("完整用量 6 / 7 次请求")
        expect(info).to_contain_text("本次新试剪通过 1 份 · 未通过 1 份")
        expect(info).to_contain_text("事件不符 1 份 · 音频突断 1 份")
        expect(info).to_contain_text("其中剧情读取超时 1 次 · 缩短重试等待上限 1 次")
        expect(info).to_contain_text("音频突断定位 · 片尾 1 次 · 讲话 1 次")
        expect(info).to_contain_text("只调整问题一端的复剪方案 1 次")
        expect(info).to_contain_text("将截断下一句，跳过复剪 1 次")
        expect(info).to_contain_text("独立高光 · 可用 2 份 · 复用 1 份")
        expect(info).to_contain_text("高光＋完整原片 · 可用 1 份 · 失败 1 份")
        expect(info).to_contain_text("准备媒体 1 次 · 耗时 1.80 秒 · 复用媒体 1 次")
        expect(info).to_contain_text("预取 4 条 · 使用 2 条 · 丢弃 1 条 · 失败 1 条 · 重叠 2.30 秒")
        expect(info).to_contain_text("不含历史调用")
        expect(info).to_contain_text("重叠时长不能直接折算为节省时间")
        expect(info).not_to_contain_text("do not display")
        _view_result(page, "cache")
        cached = panels.filter(has_text="cache").locator(".usage")
        cached.locator("summary").click()
        expect(cached.get_by_text("复用复核结果 1 次")).to_be_visible()
        _view_result(page, "missing")
        missing = panels.filter(has_text="missing").locator(".usage")
        missing.locator("summary").click()
        expect(missing).to_contain_text("剧情分析 · 1 次请求")
        expect(missing).not_to_contain_text("0 Token")
        expect(missing).not_to_contain_text("¥")
        expect(page.locator("#results")).not_to_contain_text("NaN")
        expect(page.locator("#results")).not_to_contain_text("undefined")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()


def test_opening_cues_restored_context_and_title_evidence():
    base = dict(first_episode=1, last_episode=1, outputs={})
    items = [
        dict(base, title="递出文件", restored_ms=1280, restored_reason="same_turn",
             labels=["标题待核对", "建议复看"],
             title_check=dict(original="<b>任命的真相</b>", changed=True, needs_review=False,
                              reasons=["请核对旧标题。"], risk_codes=["spoiler"],
                              rewrite_reason="成片中递出了文件，未揭示最终人选。"),
             opening_check=dict(window_ms=3000, speech_source="vad", speech_ms=1888, speech_wait_ms=896,
                                first_motion_ms=400, motion_ms=1340, early_cut_ms=80)),
        dict(base, title="顾客倒地抗议", restored_ms=2070, restored_reason="previous_request",
             title_check=dict(original="顾客假摔", changed=True, needs_review=False, risk_codes=["intent"]),
             opening_check=dict(window_ms=3000, speech_source="vad", speech_ms=0, speech_wait_ms=None,
                                first_motion_ms=0, motion_ms=2567)),
        dict(base, title="静态开场", restored_ms=300, restored_reason="unknown",
             title_check=dict(changed=False, needs_review=True, reasons=["身份需核对"], rewrite_reason="未采用"),
             opening_check=dict(window_ms=3000, speech_ms=2100, motion_ms=0)),
        dict(base, title="旧结果", restored_ms=0, restored_reason="same_turn",
             opening_check=dict(speech_source="vad", speech_wait_ms=None)),
    ]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = _open_ranked_batches(browser, {"observed": (items, {})})
        rows = page.locator(".row")
        first, second, third = (rows.nth(i) for i in range(3))
        expect(first).to_contain_text("首段人声 0.90 秒")
        expect(first).to_contain_text("开场 3 秒 · 人声覆盖 1.89 秒 · 画面变化累计 1.34 秒（首次在 0.40 秒）")
        expect(first).to_contain_text("补回开场前句 1.28 秒")
        expect(first.get_by_text("开场 80 毫秒处画面突变，建议复看是否有闪帧。")).to_be_visible()
        expect(first).to_contain_text("建议复看")
        expect(first).not_to_contain_text("标题待核对")
        expect(first).not_to_contain_text("请核对旧标题")
        reason = first.get_by_text("改写依据 · 成片中递出了文件，未揭示最终人选。")
        expect(reason).to_be_hidden()
        first.locator("summary").click()
        expect(reason).to_be_visible()
        expect(first.get_by_text("原标题 · <b>任命的真相</b>")).to_be_visible()
        expect(first.locator("b")).to_have_count(0)
        expect(second).to_contain_text("补回前置要求 2.07 秒")
        expect(second).to_contain_text("未检出人声 · 画面变化累计 2.57 秒")
        expect(second.locator(".review")).to_have_count(0)
        second.locator("summary").click()
        expect(second.get_by_text("改写依据 · 保留片中可见动作，去掉未经证实的动机或指控。")).to_be_visible()
        expect(third).to_contain_text("未检出持续画面变化")
        expect(third).to_contain_text("身份需核对")
        expect(third).not_to_contain_text("未采用")
        expect(rows.nth(3)).to_contain_text("开场未检出人声")
        expect(page.get_by_text("补回")).to_have_count(2)
        expect(page.locator("#results")).not_to_contain_text("NaN")
        expect(page.locator("#results")).not_to_contain_text("undefined")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()


def test_opening_edits_separate_removed_dialogue_from_silent_setup():
    common = dict(first_episode=1, last_episode=1, quality_score=80, duration_ms=30000, outputs={})
    items = [
        dict(common, title="复合遭拒", pacing_removed_ms=3337, omissions=[
            dict(reason="previous_scene", start_ms=2009956, end_ms=2012333),
            dict(reason="hold", start_ms=2019800, end_ms=2020760)]),
        dict(common, title="进店争执", pacing_removed_ms=2840, omissions=[
            dict(reason="setup", start_ms=667167, end_ms=670007)]),
        dict(common, title="连续版", pacing_fallback=True),
    ]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = _open_ranked_batches(browser, {"openings": (items, {})})
        rows = page.locator(".row")
        expect(rows.nth(0)).to_contain_text("缩短 3.34 秒 · 移除上一场尾句 2.38 秒、停留画面 0.96 秒")
        expect(rows.nth(0).get_by_text("开头已裁去上一场对白，请复听首句是否完整、衔接是否自然。")).to_be_visible()
        expect(rows.nth(1)).to_contain_text("缩短 2.84 秒 · 精简同镜头开场")
        expect(rows.nth(2)).to_contain_text("已回退至连续剪辑")
        expect(page.get_by_text("上一场对白")).to_have_count(1)
        expect(page.locator("#results")).not_to_contain_text("NaN")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()


def test_contender_results_are_optional_and_warnings_stay_private():
    item = dict(title="拒绝签字", first_episode=1, last_episode=1, event_ids=["W0-S1"], outputs={})
    replacement = dict(title=item["title"], removed_title="<b>通知</b>", event_ids=item["event_ids"],
                       previous_score=60, score=85)
    reports = {
        "legacy": {},
        "skipped": {"contenders": dict(attempts=0, budget=2, replacements=[], warnings=[])},
        "kept": {"contenders": dict(attempts=1, budget=2, replacements=[], warnings=[])},
        "changed": {"contenders": dict(attempts=2, budget=2, replacements=[replacement], warnings=["private error"])},
    }

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = _open_ranked_batches(browser, {name: ([item], timing) for name, timing in reports.items()})
        expect(page.locator("#results")).not_to_contain_text("额外复核")
        _view_result(page, "skipped")
        expect(page.locator("#results")).not_to_contain_text("额外复核")
        _view_result(page, "kept")
        expect(page.get_by_text("额外复核 1 条（上限 2 条） · 替换 0 条")).to_be_visible()
        _view_result(page, "changed")
        details = page.locator(".contenders")
        summary = details.locator("summary")
        expect(summary).to_contain_text("额外复核 2 条（上限 2 条） · 替换 1 条 · 部分复核未完成")
        change = details.get_by_text("第 1 条 · 《拒绝签字》替换《<b>通知</b>》 · 排序分 60 → 85")
        expect(change).to_be_hidden()
        summary.click()
        expect(change).to_be_visible()
        expect(details.locator("b")).to_have_count(0)
        expect(details.get_by_text("额外复核遇到异常")).to_be_visible()
        expect(page.locator("#results")).not_to_contain_text("private error")
        browser.close()


def test_import_order_and_server_history(tmp_path, monkeypatch):
    def run(job, store, model):
        store.record(job.id, "result", {"state": "completed"})

    monkeypatch.setattr(web, "run_batch", run)
    app = web.create_app(tmp_path / "jobs", object())
    with socket.socket() as sock, sync_playwright() as playwright:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            base = "http://127.0.0.1:" + str(sock.getsockname()[1])
            page.goto(base)
            page.locator("#files").set_input_files([
                {"name": f"重逢 EP{i}.mp4", "mimeType":"video/mp4", "buffer":bytes([i])}
                for i in [10, 2, 3]])
            rows = page.locator("#selection li")
            expect(rows.nth(0)).to_contain_text("EP2")
            expect(rows.nth(2)).to_contain_text("EP10")
            rows.nth(1).get_by_text("上移").click()
            page.locator("#first-index").fill("5")
            page.get_by_label("期望高光数量").fill("3")
            page.get_by_label("高光＋完整原片").check()
            expect(page.locator("#output-count")).to_contain_text("6 份")
            page.screenshot(path=tmp_path / "desktop.png", full_page=True)
            page.get_by_text("下载地址", exact=True).click()
            page.locator("#url-file").set_input_files({"name": "urls.txt", "mimeType":"text/plain",
                "buffer":b"https://example.com/2.mp4\n\nhttps://example.com/1.mp4"})
            rows.nth(0).get_by_text("下移").click()
            expect(page.locator("#episode-urls")).to_have_value("https://example.com/1.mp4\nhttps://example.com/2.mp4")
            page.locator("#episode-urls").fill("invalid")
            expect(page.locator("#submit-button")).to_be_disabled()
            page.locator("#xlsx-mode").click()
            expect(page.locator("#index-field")).to_be_hidden()
            from io import BytesIO
            from openpyxl import load_workbook
            book = load_workbook(BytesIO(page.request.get(base + "/batches/xlsx/template").body()))
            book.active.append(["剧名", 9, "https://example.com/9.mp4"])
            content = BytesIO()
            book.save(content)
            page.locator("#xlsx-file").set_input_files({"name":"demo.xlsx","mimeType":"application/octet-stream",
                                                       "buffer":content.getvalue()})
            expect(rows.nth(0)).to_contain_text("剧名 · 第 9 集")
            page.locator("#local-mode").click()
            expect(rows.nth(0)).to_contain_text("第 5 集")
            expect(rows.nth(0)).to_contain_text("EP3")
            page.set_viewport_size({"width":390, "height":844})
            page.screenshot(path=tmp_path / "mobile.png", full_page=True)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.locator("#submit-button").click()
            page.wait_for_url("**/batches/*/view")
            expect(page.locator("article")).to_contain_text("重逢 · 第 5–7 集")
            result_url = page.url
            data = page.request.get(result_url.removesuffix("/view")).json()
            assert data["sources"] == ["重逢 EP3.mp4", "重逢 EP2.mp4", "重逢 EP10.mp4"]
            assert data["highlight_count"] == 3 and len(data["variants"]) == 2
            page.evaluate("id => localStorage.setItem('clipper.batchIds', JSON.stringify([id]))", data["id"])
            requests = []
            page.on("request", lambda request: requests.append(request.url))
            page.get_by_role("link", name="提交新任务").click()
            expect(page.locator("#batch")).to_be_visible()
            page.reload()
            expect(page.locator("#results")).to_be_hidden()
            expect(page.locator("#results article")).to_have_count(0)
            assert result_url.removesuffix("/view") not in requests
            page.evaluate("localStorage.clear()")
            page.get_by_role("link", name="整剧记录").click()
            expect(page.locator("#records")).to_contain_text("第 5–7 集")
            page.get_by_role("link", name="剪辑记录").click()
            expect(page.locator("#records")).to_contain_text("耗时未记录")
            page.get_by_role("link", name="任务详情").click()
            expect(page).to_have_url(result_url)
            browser.close()
        finally:
            server.should_exit = True
            thread.join(15)


def test_ranked_downloads_and_refresh(tmp_path, monkeypatch):
    release = Event()

    def run(job, store, model):
        assert job.highlight_count == 2
        store.record(job.id, "decision", {"state": "ready", "data": {"highlights": [
            {"title": "转折", "first_episode": 2, "last_episode": 2, "labels": ["建议复看"],
             "quality_score": 82, "start_ms": 1300, "end_ms": 27300, "tail_trim_ms": 73,
             "opening_check": {"speech_source": "vad", "speech_wait_ms": 2240, "window_ms": 3000,
                               "risks": ["开场较静，建议复看"]},
             "review": {"beats": {"conflict": "escalation", "ending": "cliffhanger",
                                  "open_question": "谁让他进场的？"}},
             "ranking_detail": {"conflict": 5, "ending": 4},
             "title_check": {"changed": False, "needs_review": True, "reasons": ["请核对身份"]},
             "duration_ms": 24800, "pacing_removed_ms": 1200, "omissions": [{"reason": "hold"}]},
            {"title": "相遇", "first_episode": 1, "last_episode": 2},
        ]}})
        for rank, source in enumerate(reversed(job.sources), 1):
            if store.ready_output(job.id, "highlight", rank):
                continue
            if rank == 2 and not release.wait(30):
                raise TimeoutError("test did not release the second export")
            path = job.workdir / f"{rank}.mp4"
            path.write_bytes(source.read_bytes())
            store.record(job.id, f"export/{rank}/highlight", {"state": "ready", "path": str(path)})
        store.record(job.id, "result", {"state": "completed", "timings": {"wall_seconds": 12.53,
                                                                        "dialogue_repairs": [{"lines": 38}]}})

    monkeypatch.setattr(web, "run_batch", run)
    app = web.create_app(tmp_path, object())
    with socket.socket() as sock, sync_playwright() as playwright:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            page.goto("http://127.0.0.1:" + str(sock.getsockname()[1]))
            page.locator("#files").set_input_files([
                {"name": "same.mp4", "mimeType": "video/mp4", "buffer": content}
                for content in [b"first video", b"second video"]])
            page.get_by_label("独立高光").uncheck()
            expect(page.get_by_role("button", name="开始剪辑")).to_be_disabled()
            page.get_by_label("独立高光").check()
            page.get_by_label("期望高光数量").fill("0")
            expect(page.get_by_role("button", name="开始剪辑")).to_be_disabled()
            page.get_by_label("期望高光数量").fill("2")
            page.get_by_role("button", name="开始剪辑").click()
            rows = page.locator(".row")
            expect(rows).to_have_count(2)
            expect(rows.nth(0)).to_contain_text("1. 转折")
            expect(rows.nth(0)).to_contain_text("建议复看")
            expect(rows.nth(0)).to_contain_text("排序分 82 · 24.8 秒 · 片尾已收紧 73 毫秒")
            expect(rows.nth(0)).to_contain_text("缩短 1.20 秒 · 停留画面")
            expect(rows.nth(0)).to_contain_text("首段人声 2.24 秒")
            expect(rows.nth(0)).to_contain_text("开场较静，建议复看")
            expect(rows.nth(0)).to_contain_text("冲突升级 5/5 · 留下悬念 4/5")
            expect(rows.nth(0)).to_contain_text("请核对身份")
            expect(rows.nth(1)).to_contain_text("2. 相遇")
            expect(rows.nth(1)).to_contain_text("第 1 集 same.mp4 至 第 2 集 same.mp4")
            expect(rows.nth(1).locator("a")).to_have_count(0)
            with page.expect_download() as download:
                rows.nth(0).get_by_role("link").click()
            assert download.value.path().read_bytes() == b"second video"
            page.reload()
            expect(page.locator("#results article")).to_have_count(1)
            expect(page.locator("#results article")).to_contain_text("处理中")
            link = rows.nth(0).get_by_role("link")
            link.focus()
            release.set()
            expect(page.locator("#results article")).to_contain_text("已完成")
            expect(page.locator("#results article")).to_contain_text("已校正 38 句对白时间")
            expect(link).to_be_focused()
            rows.nth(0).locator("summary").click()
            expect(page.get_by_text("悬念 · 谁让他进场的？")).to_be_visible()
            page.reload()
            expect(page.locator("#results article")).to_contain_text("已完成")
            with page.expect_download() as restored:
                rows.nth(1).get_by_role("link").click()
            assert restored.value.path().read_bytes() == b"first video"
            next(tmp_path.glob("*/*/work/2.mp4")).unlink()
            page.reload()
            panel = page.locator("#results article")
            expect(panel).to_contain_text("部分完成")
            expect(panel).to_contain_text("可下载 1 / 2 个文件")
            retry = panel.get_by_role("button", name="重试失败项")
            expect(retry).to_have_count(0)
            expect(panel).to_contain_text("原始素材副本已清理")
            expect(panel).to_contain_text("请重新提交素材")
            expect(panel).to_contain_text("本次处理 12.5 秒")
            browser.close()
        finally:
            release.set()
            server.should_exit = True
            thread.join(15)
