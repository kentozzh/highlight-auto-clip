from http.client import HTTPResponse
from io import BytesIO
from unittest.mock import Mock
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from clipper import download, web
from clipper.exports import clip_filename, drama_title
from clipper.store import Store
from test_web import Viewer, finished


@pytest.mark.parametrize("name,title", [
    ("剧名第十一集.mp4", "剧名"), ("剧名 - EP02.mov", "剧名"),
    ("S01E12 - Drama.mp4", "Drama"), ("EP002.mp4", "未命名剧"),
    ("../../A:B? - 1.mp4", "A_B_"), ("CON.mp4", "_CON"),
])
def test_readable_names(name, title):
    assert drama_title(name) == title
    item = dict(first_episode=1, last_episode=2)
    assert clip_filename(title, 0, 2, item, 1, "highlight", multiple=False, dual=False) == f"{title}第0-1集.mp4"
    names = {clip_filename(title, 7, 4, item, rank, variant, multiple=True, dual=True)
             for rank in [1, 2] for variant in ["highlight", "prefixed"]}
    assert len(names) == 4
    assert f"{title}第7-8集（提交第7-10集）（高光2）（高光＋完整原片）.mp4" in names


def test_export_download_reuse_and_history(tmp_path, marked_episode):
    video = marked_episode.read_bytes()
    files = [("files", (f"重逢第{i}集.mp4", video)) for i in (8, 9)]
    options = {"variants": ["highlight", "prefixed"], "first_index": 8}
    app = web.create_app(tmp_path / "jobs", Viewer())
    with TestClient(app) as client:
        def submit(**changes):
            reply = client.post("/batches", files=files, data={**options, **changes})
            assert reply.status_code == 202, reply.text
            return reply.json()["batch_id"]

        batch = submit()
        state = finished(client, batch)
        assert state["ready_count"] == 2
        assert state["first_index"] == 8 and state["folder"] == "重逢"
        folder = tmp_path / "成片" / "重逢"
        assert len(list(folder.iterdir())) == 2
        for variant, output in state["highlights"][0]["outputs"].items():
            path = folder / output["filename"]
            assert path.name.startswith("重逢第8集（提交第8-9集）")
            assert path == app.state.store.ready_output(state["job_id"], variant, 1)
            reply = client.get(output["download_path"])
            assert path.name in unquote(reply.headers["Content-Disposition"])
            assert path.read_bytes() == reply.content
        assert submit() == batch
        second = submit(force=True)
        assert second != batch
        assert finished(client, second)["folder"] == "重逢（第2批）"
        assert client.get("/api/batches?limit=1").json()["batches"][0]["batch_id"] == second
        history = client.get("/api/batches?limit=1&offset=1").json()
        assert history["total"] == 2 and history["batches"][0]["created_at"]
        assert history["batches"][0]["batch_id"] == batch
        assert client.get("/api/batches?offset=-1").status_code == 422
        assert client.get(f"/batches/{batch}/view").status_code == 200
        assert client.get("/history").status_code == client.get("/batches").status_code == 200


def test_folder_isolation_and_stale_ranks(tmp_path):
    store = Store(tmp_path / "jobs")
    (store.finished_root / "剧").mkdir(parents=True)
    for _ in range(2):
        store.create_batch([("剧 EP01.mp4", BytesIO(b"video"))], {"highlight"}, 1)
    first, second = store.claim_next(), store.claim_next()
    assert (first.folder, second.folder) == ("剧（第2批）", "剧（第3批）")
    staged = first.workdir / "1-highlight.mp4"
    staged.write_bytes(b"clip")
    path = store.deliver(first, staged, dict(first_episode=1, last_episode=1), 1, "highlight", False)
    payload = dict(state="ready", path=str(path))
    with pytest.raises(ValueError):
        store.record(second.id, "export/1/highlight", payload)
    store.record(first.id, "export/1/highlight", payload)
    unrelated = path.with_name("其他.mp4")
    unrelated.write_bytes(b"keep")
    store.clear_ranked_outputs(first.id)
    assert not path.exists() and unrelated.read_bytes() == b"keep"
    path.write_bytes(b"not an export")
    staged.write_bytes(b"new clip")
    with pytest.raises(FileExistsError):
        store.deliver(first, staged, dict(first_episode=1, last_episode=1), 1, "highlight", False)
    assert path.read_bytes() == b"not an export"


def test_sheet_and_links(tmp_path, monkeypatch):
    received = []
    def run(job, store, model):
        received.extend(path.read_bytes() for path in job.sources)
        store.record(job.id, "result", {"state": "completed"})

    monkeypatch.setattr(web, "run_batch", run)
    with TestClient(web.create_app(tmp_path, object())) as client:
        def post(data, preview):
            return client.post("/batches/xlsx", files={"file": ("剧集.xlsx", data)}, data={"preview":preview})

        assert post(b"bad", True).status_code == 422
        book = load_workbook(BytesIO(client.get("/batches/xlsx/template").content))
        sheet = book.active
        sheet.append(["甲", 4, "https://example.com/04.mov"])
        sheet.append(["乙", 1, "https://example.com/01.mp4"])
        sheet.append(["甲", 3, "https://example.com/03.mp4"])
        body = BytesIO()
        book.save(body)
        preview = post(body.getvalue(), True).json()
        assert preview == {"series": [dict(title="甲", first_index=3, count=2), dict(title="乙", first_index=1, count=1)]}
        assert client.get("/api/batches").json()["total"] == 0
        options = {"variants":["highlight"], "first_index":0}
        def submit(*urls):
            return client.post("/batches/urls", json=dict(options, urls=urls))

        assert submit("http://127.0.0.1/test").status_code == 422
        assert submit("file:///local.mp4").status_code == 422
        assert submit("https://example.com/a", "https://example.com/a").status_code == 422

        def download_fixture(url, index, transfer):
            if index == 1:
                raise download.DownloadError(index, "下载失败", 502)
            yield url.path.encode()

        monkeypatch.setattr(download, "_download", download_fixture)
        response = post(body.getvalue(), False)
        assert response.status_code == 207, response.text
        good, bad = response.json()["series"]
        assert bad["code"] == 502
        result = finished(client, good["batch_id"])
        assert result["folder"] == "甲" and result["sources"] == ["甲 - EP03.mp4", "甲 - EP04.mov"]
        assert received == [b"/03.mp4", b"/04.mov"]
        assert not list((tmp_path / result["id"]).rglob("source*.mp4"))
        response = submit("https://example.com/Drama-EP0.mp4?token=redacted")
        assert response.status_code == 202
        result = finished(client, response.json()["id"])
        assert result["first_index"] == 0 and result["sources"] == ["Drama-EP0.mp4"]
        assert not list((tmp_path / result["id"]).rglob("source*.mp4"))
        assert client.get("/api/batches").json()["total"] == 2


def test_download_stream_redirects_and_limits(tmp_path, monkeypatch):
    video = b"\x00\x00\x00\x10ftypisom0000"
    replies = iter([
        b"HTTP/1.1 302 Found\r\nLocation: /movie.mp4\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: 16\r\n\r\n" + video,
        b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n" + video,
        b"HTTP/1.1 200 OK\r\n\r\n" + video,
    ])
    requests = []

    def connect(url, index):
        requests.append((url.path, index))
        sock = Mock()
        sock.makefile.return_value = BytesIO(next(replies))
        response = HTTPResponse(sock)
        response.begin()
        connection = Mock()
        connection.getresponse.return_value = response
        return connection

    monkeypatch.setattr(download, "_connect", connect)
    store = Store(tmp_path)
    urls = ["https://example.com/demo.mp4"]
    batch = store.create_batch(download.url_uploads(urls, 3), {"highlight"}, 1)
    assert store.claim_next().source.read_bytes() == video
    assert requests == [("/demo.mp4", 3), ("/movie.mp4", 3)]
    with pytest.raises(download.DownloadError, match="不完整"):
        store.create_batch(download.url_uploads(urls, 1), {"highlight"}, 1)
    monkeypatch.setattr(download, "MAX_EPISODE_BYTES", 10)
    with pytest.raises(download.DownloadError, match="单集大小"):
        store.create_batch(download.url_uploads(urls, 1), {"highlight"}, 1)
    assert [p.name for p in tmp_path.iterdir() if p.is_dir()] == [batch]


def test_legacy_ranked_batch_still_downloads_after_upgrade(tmp_path):
    store = Store(tmp_path)
    identifier = store.create_batch([("旧剧 EP1.mp4", BytesIO(b"source"))], {"highlight"}, 1)
    job = store.claim_next()
    path = job.workdir / "1-highlight.mp4"
    path.write_bytes(b"legacy")
    store.record(job.id, "decision", {"state":"ready", "data":{"highlights":[{"title":"旧结果"}]}})
    store.record(job.id, "export/1/highlight", {"state":"ready", "path":str(path)})
    store.record(job.id, "result", {"state":"completed"})
    with store._connect() as db:
        db.execute("DROP TABLE submissions")
    reopened = Store(tmp_path)
    previous = reopened.history(20, 0)["batches"][0]
    assert previous["folder"] is None and previous["created_at"] is None
    assert previous["batch_id"] == identifier and previous["state"] == "completed"
    assert reopened.ready_output(job.id, "highlight", 1) == path
    assert not store.finished_root.exists()
