"""Tải trang các shop chặn IP nước ngoài thông qua trạm chuyển tiếp PHP trên server công ty ở VN
(pricing/api/vn-relay.php, đưa lên bằng FTP). Thay cho proxy miễn phí hay cạn.

Bật khi có đủ 2 biến môi trường (GitHub Secrets):
    VN_RELAY_URL   vd https://www.thanhnhan.co/pricing/api/vn-relay.php
    VN_RELAY_KEY   trùng RELAY_KEY trong pricing/.env trên server

Cách làm: gắn page route vào context Playwright. Với các tên miền trong RELAY_HOSTS:
  * request "document" (trang HTML chính) -> gửi nhờ server tải, rồi trả lại cho trình duyệt (fulfill);
  * các request khác tới cùng tên miền (ảnh, font, API phụ...) -> chặn, vì giá đã có sẵn trong HTML
    và mỗi request qua server đều tốn tài nguyên của website công ty. VN_RELAY_ALL=1 để chuyển tiếp hết.
Tên miền khác (CDN js/css...) đi thẳng như bình thường.

Giới hạn VN_RELAY_MAX_CONCURRENCY (mặc định 2) request đồng thời qua server cho mỗi process.
"""

from __future__ import annotations

import asyncio
import os
from urllib.parse import urlsplit

RELAY_HOSTS = ("fptshop.com.vn", "phongvu.vn", "thegioididong.com", "phucanh.vn", "ankhang.vn")
RELAY_TIMEOUT_S = 40
# Chỉ những header này được server chuyển tiếp (xem RELAY_PASS_HEADERS trong vn-relay.php)
_PASS_HEADERS = ("accept", "accept-language", "content-type", "user-agent", "cookie", "referer",
                 "origin", "x-requested-with")

_sem: asyncio.Semaphore | None = None
_client = None


def relay_url() -> str:
    return os.environ.get("VN_RELAY_URL", "").strip()


def relay_key() -> str:
    return os.environ.get("VN_RELAY_KEY", "").strip()


def enabled() -> bool:
    return bool(relay_url() and relay_key())


def is_relay_host(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in RELAY_HOSTS)


def _relay_all() -> bool:
    return os.environ.get("VN_RELAY_ALL", "").strip().lower() in ("1", "true", "yes")


def _semaphore() -> asyncio.Semaphore:
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(max(1, int(os.environ.get("VN_RELAY_MAX_CONCURRENCY", "2"))))
    return _sem


def _http():
    global _client
    if _client is None:
        import httpx
        _client = httpx.AsyncClient(timeout=RELAY_TIMEOUT_S, http2=False)
    return _client


async def fetch(url: str, method: str = "GET", headers: dict | None = None, body: str | None = None):
    """Nhờ server tải `url`. Trả về (status, content_type, set_cookies, bytes).
    Ném RuntimeError khi trạm chuyển tiếp lỗi (sai khóa, host không cho phép, shop không phản hồi...)."""
    payload = {
        "url": url,
        "method": method,
        "headers": {k: v for k, v in (headers or {}).items() if k.lower() in _PASS_HEADERS},
    }
    if body is not None:
        payload["body"] = body
    async with _semaphore():
        r = await _http().post(relay_url(), json=payload,
                               headers={"X-RELAY-KEY": relay_key(), "Accept-Encoding": "gzip"})
    err = r.headers.get("x-relay-error")
    if err:
        raise RuntimeError(f"VN relay: {err} (HTTP {r.status_code})")
    return (r.status_code, r.headers.get("content-type", "text/html; charset=utf-8"),
            r.headers.get_list("set-cookie"), r.content)


async def _handle(route, request) -> None:
    if not is_relay_host(request.url):
        await route.continue_()
        return
    if request.resource_type != "document" and not _relay_all():
        await route.abort()
        return
    try:
        status, ctype, cookies, content = await fetch(
            request.url, request.method, await request.all_headers(), request.post_data)
    except Exception as e:
        print(f"  ⚠️  VN relay lỗi: {str(e)[:120]}")
        await route.abort("failed")
        return
    headers = {"content-type": ctype}
    if cookies:
        headers["set-cookie"] = "\n".join(cookies)
    await route.fulfill(status=status, headers=headers, body=content)


async def install(context) -> None:
    """Gắn route chuyển tiếp vào một Playwright BrowserContext."""
    await context.route("**/*", _handle)


async def ping() -> str | None:
    """Kiểm tra server chuyển tiếp. Trả None nếu ổn, ngược lại là thông báo lỗi."""
    try:
        r = await _http().get(relay_url(), params={"ping": "1"}, headers={"X-RELAY-KEY": relay_key()})
        if r.status_code == 200 and r.json().get("ok"):
            return None
        return r.headers.get("x-relay-error") or f"HTTP {r.status_code}"
    except Exception as e:
        return str(e)[:120]
