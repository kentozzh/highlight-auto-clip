"""Lazy HTTP video sources for the same staging path as local uploads."""

import http.client
import ipaddress
import re
import socket
import ssl
import time
from collections.abc import Generator, Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import PurePosixPath

import httpx

from .model import Transfer

MAX_SERIES_EPISODES = 200
MAX_EPISODE_BYTES = 500_000_000
MAX_SERIES_BYTES = 50_000_000_000
MAX_URL_LENGTH = 8192
_MAX_REDIRECTS = 5
_MAX_ATTEMPTS = 3
_FAKE_IP_RANGE = ipaddress.IPv4Network("198.18.0.0/15")
_PUBLIC_OSS_BUCKET = re.compile(
    r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]\.oss-[a-z]{2}-[a-z]+(?:-[0-9]+)?\.aliyuncs\.com"
)


class DownloadError(Exception):
    def __init__(self, index: int, message: str, status: int = 422):
        self.status = status
        super().__init__(f"第 {index} 集{message}")


def parse_url(value: str, index: int) -> httpx.URL:
    try:
        url = httpx.URL(value)
        if (
            url.scheme in {"http", "https"}
            and url.raw_host
            and not url.userinfo
            and not url.fragment
            and b"%" not in url.raw_host
            and (url.port is None or 0 < url.port <= 65535)
            and len(str(url)) <= MAX_URL_LENGTH
        ):
            return url
    except (ValueError, httpx.InvalidURL):
        pass
    raise DownloadError(index, "地址无效，请提供 HTTP 或 HTTPS 视频直链。")


def _connect(url: httpx.URL, index: int) -> http.client.HTTPConnection:
    host = url.raw_host.decode("ascii")
    secure = url.scheme == "https"
    port = url.port or (443 if secure else 80)
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    # Clash TUN can map public OSS buckets to synthetic addresses. Only permit
    # this mapping for standard HTTPS endpoints authenticated below via TLS.
    allow_oss_mapping = secure and port == 443 and _PUBLIC_OSS_BUCKET.fullmatch(host) is not None
    # Connect to the checked numeric address, retaining the hostname for TLS and Host.
    for *_, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip in _FAKE_IP_RANGE:
            if allow_oss_mapping:
                continue
            raise DownloadError(index, "解析到代理虚拟地址，请检查代理的 DNS 设置或使用公网直链。")
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise DownloadError(index, "仅支持公网下载地址。")

    connection = http.client.HTTPConnection(host, port)
    for *_, address in addresses:
        try:
            sock = socket.create_connection((address[0], port), timeout=20)
        except OSError:
            continue
        try:
            if secure:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
            connection.sock = sock
            return connection
        except Exception:
            sock.close()
            raise
    raise OSError("connection failed")


@contextmanager
def _open_response(url: httpx.URL, index: int, transfer: Transfer) -> Iterator[http.client.HTTPResponse]:
    # Retry only before passing the response to staging. Once streaming starts,
    # a failure must abort the upload rather than append a second copy.
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        with ExitStack() as resources:
            try:
                connection = resources.enter_context(closing(_connect(url, index)))
                connection.request(
                    "GET",
                    url.raw_path.decode("ascii"),
                    headers={
                        "Host": url.netloc.decode("ascii"),
                        "Connection": "close",
                    },
                )
                response = resources.enter_context(connection.getresponse())
            except ssl.SSLCertVerificationError:
                raise
            except (OSError, http.client.RemoteDisconnected):
                if attempt == _MAX_ATTEMPTS:
                    raise
                transfer.disconnected()
            else:
                if response.status not in {502, 503, 504} or attempt == _MAX_ATTEMPTS:
                    yield response
                    return
        time.sleep(0.5 * attempt)


def _download(url: httpx.URL, index: int, transfer: Transfer) -> Generator[bytes, None, None]:
    deadline = time.monotonic() + 900
    try:
        for _ in range(_MAX_REDIRECTS + 1):
            with _open_response(url, index, transfer) as response:
                location = response.getheader("Location")
                if response.status in {301, 302, 303, 307, 308} and location:
                    url = parse_url(str(url.join(location)), index)
                    continue
                if response.status != 200:
                    raise DownloadError(index, f"下载失败（HTTP {response.status}）。", 502)
                if response.length is not None and response.length > MAX_EPISODE_BYTES:
                    raise DownloadError(index, "超过单集大小限制。", 413)
                # Reject login/error pages even when returned as a 200 video response.
                header = response.read(8)
                if header[4:] not in {b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"}:
                    raise DownloadError(index, "未返回 MP4 或 MOV 视频，请检查直链。")
                size = len(header)
                yield header
                while chunk := response.read1(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_EPISODE_BYTES:
                        raise DownloadError(index, "超过单集大小限制。", 413)
                    if time.monotonic() > deadline:
                        raise TimeoutError
                    yield chunk
                if response.length:
                    raise DownloadError(index, "下载不完整，请重试。", 502)
                return
        raise DownloadError(index, "重定向次数过多。", 502)
    except TimeoutError:
        raise DownloadError(index, "下载超时，请重试。", 504) from None
    except (OSError, http.client.HTTPException, ValueError, httpx.InvalidURL):
        raise DownloadError(index, "下载失败，请检查地址及有效期。", 502) from None


def url_uploads(
    urls: list[str],
    first_index: int,
    *,
    title: str | None = None,
) -> list[tuple[str, Iterator[bytes]]]:
    uploads = []
    seen = set()
    transfer = Transfer()
    total = 0

    def chunks(address, number):
        nonlocal total
        for block in transfer.meter(_download(address, number, transfer)):
            total += len(block)
            if total > MAX_SERIES_BYTES:
                raise DownloadError(number, "超过整剧大小限制。", 413)
            yield block

    for index, value in enumerate(urls, first_index):
        url = parse_url(value.strip(), index)
        if url in seen:
            raise DownloadError(index, "地址重复，请检查集序。")
        seen.add(url)
        name = PurePosixPath(url.path.replace("\\", "/")).name
        if not name.isprintable() or PurePosixPath(name).suffix.lower() not in {".mp4", ".mov"}:
            name = f"EP{index:02}.mp4"
        if title:
            safe_title = title.replace("/", "_").replace("\\", "_")
            name = f"{safe_title} - EP{index:02}{PurePosixPath(name).suffix}"
        uploads.append((name, chunks(url, index)))
    return uploads
