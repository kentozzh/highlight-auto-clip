"""Start the local clipping dashboard from PowerShell."""
import argparse
import asyncio
import getpass
import logging
import os
import socket
import sys
import webbrowser

import uvicorn


class DashboardServer(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started:
            url = f"http://{self.config.host}:{self.config.port}/"
            print(f"Dashboard: {url}  (Ctrl+C to stop)", flush=True)
            try:
                opened = await asyncio.to_thread(webbrowser.open, url)
            except (OSError, webbrowser.Error):
                opened = False
            if not opened:
                logging.getLogger("uvicorn.error").warning("Open %s in your browser.", url)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="hac")
    commands = parser.add_subparsers(dest="command", required=True)
    web = commands.add_parser("web", help="start the local dashboard and open it in your browser")
    web.add_argument("--port", type=int, default=8000, help="local port (default: 8000)")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        web.error("--port must be between 1 and 65535")

    host = "127.0.0.1"
    with socket.socket() as listener:
        # Reserve the port before the scheduler recovers jobs or starts workers.
        if os.name == "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((host, args.port))
        except OSError as exc:
            web.exit(1, f"Cannot listen on {host}:{args.port}: {exc}\n")

        if not os.getenv("DASHSCOPE_API_KEY"):
            if sys.stdin.isatty():
                key = getpass.getpass("DashScope API key: ").strip()
                if key:
                    os.environ["DASHSCOPE_API_KEY"] = key
            if not os.getenv("DASHSCOPE_API_KEY"):
                web.exit(1, "Set DASHSCOPE_API_KEY to start the dashboard.\n")

        server = DashboardServer(uvicorn.Config("clipper.web:app", host=host, port=args.port, workers=1))
        try:
            server.run(sockets=[listener])
        except KeyboardInterrupt:
            return 0
        return 0 if server.started else 1


if __name__ == "__main__":
    raise SystemExit(main())
