"""最小 HTTP 客户端：带 ETag / Last-Modified 条件请求，只用标准库。

缓存的目的不是省流量，而是让重复运行（本地调试、CI 重试）不会因为
源站的限流而失败；命中 304 时直接返回上次的 body。
"""

from __future__ import annotations

import ipaddress
import json
import pathlib
import socket
import urllib.error
import urllib.parse
import urllib.request

from .config import ROOT

CACHE_DIR = ROOT / "data" / "cache"
UA = "digest-bot/1.0 (+https://github.com/wangdali2233/digest-source)"
MAX_BYTES = 2_000_000


def _is_blocked_ip(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_url(url: str) -> str:
    """只允许公网 http(s) URL，阻断 file:// 与内网/本机地址（基础 SSRF 防护）。"""
    parts = urllib.parse.urlsplit((url or "").strip())
    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"不允许的 URL scheme: {scheme!r}")
    host = parts.hostname
    if not host:
        raise ValueError("URL 缺少主机名")
    host_l = host.lower()
    if host_l in {"localhost"} or host_l.endswith(".localhost") or host_l.endswith(".local"):
        raise ValueError(f"不允许的主机名: {host}")
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"无法解析主机名: {host}") from exc
    for info in infos:
        ip = info[4][0]
        if _is_blocked_ip(ip):
            raise ValueError(f"不允许访问内网/本机地址: {host} -> {ip}")
    return url


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _cache_path(key: str) -> pathlib.Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in key)[:120]
    return CACHE_DIR / f"{safe}.json"


def get(
    url: str,
    cache_key: str | None = None,
    timeout: int = 25,
    ua: str | None = None,
    max_bytes: int = MAX_BYTES,
) -> bytes:
    validate_url(url)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    cached: dict = {}
    if cache_key:
        path = _cache_path(cache_key)
        if path.exists():
            try:
                cached = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cached = {}

    headers = {"User-Agent": ua or UA, "Accept-Encoding": "identity"}
    if cached.get("etag"):
        headers["If-None-Match"] = cached["etag"]
    if cached.get("modified"):
        headers["If-Modified-Since"] = cached["modified"]

    req = urllib.request.Request(url, headers=headers)
    try:
        opener = urllib.request.build_opener(_SafeRedirect)
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError(f"响应超过大小上限 {max_bytes} bytes: {url}")
            if cache_key:
                _cache_path(cache_key).write_text(
                    json.dumps(
                        {
                            "etag": resp.headers.get("ETag"),
                            "modified": resp.headers.get("Last-Modified"),
                            "body": body.decode("utf-8", "replace"),
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
            return body
    except urllib.error.HTTPError as exc:
        if exc.code == 304 and cached.get("body"):
            return cached["body"].encode("utf-8")
        raise
