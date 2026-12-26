import socket
import webbrowser
from urllib.request import urlopen

import pytest
import uvicorn

from clipper import web


def test_web_opens_served_dashboard_on_requested_port(tmp_path, monkeypatch):
    from clipper.cli import main

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    pages = {}

    def open_page(url):
        with urlopen(url, timeout=5) as response:
            pages[url] = response.read().decode()
        return True

    async def stop_after_startup(server):
        server.should_exit = True

    monkeypatch.setattr(web, "app", web.create_app(tmp_path, object()))
    monkeypatch.setenv("DASHSCOPE_API_KEY", "offline-test")
    monkeypatch.setattr(webbrowser, "open", open_page)
    monkeypatch.setattr(uvicorn.Server, "main_loop", stop_after_startup)
    assert main(["web", "--port", str(port)]) == 0
    assert "高光剪辑台" in pages[f"http://127.0.0.1:{port}/"]


@pytest.mark.parametrize("port", ["0", "65536", "abc"])
def test_invalid_port_exits_before_startup(port):
    from clipper.cli import main

    with pytest.raises(SystemExit) as error:
        main(["web", "--port", port])
    assert error.value.code == 2
