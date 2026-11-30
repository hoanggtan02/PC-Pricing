"""Pool nhiều proxy VN với tự động chuyển proxy khác khi proxy hiện tại hết hạn/lỗi.

Vì sao cần: PROXY_SERVER cũ chỉ khai báo MỘT proxy — hết hạn là mọi scraper cần proxy VN
(FPT Shop, Phong Vũ, TGĐĐ) chết theo cả lượt chạy. Module này đọc một DANH SÁCH proxy, và khi một
proxy bị lỗi kết nối (hết hạn/sập), tự đánh dấu "dead" trong lượt chạy này rồi chuyển sang proxy kế
tiếp còn sống — không cần sửa code scraper, không cần chờ người canh log rồi đổi tay.

NGUỒN proxy, theo thứ tự ưu tiên (xem _load_proxies()):
  1. TỰ ĐỘNG TẢI VÀ GỘP proxy VN MIỄN PHÍ từ CÁC nguồn độc lập (BẬT SẴN, không cần cấu hình gì thêm):
       a. ProxyScrape VN: text thuần "ip:port" mỗi dòng.
       b. Proxifly VN: danh sách proxy VN cập nhật liên tục hàng giờ trên GitHub (hàng trăm proxy).
       c. Geonode VN: API proxy VN với nhiều protocol (HTTP, HTTPS, SOCKS5).
       d. FineProxy / Databay VN (dự phòng).
     Gộp (union, dedupe theo "ip:port") và tự động HEALTH CHECK trực tiếp với FPT Shop / Thế Giới Di Động,
     chỉ giữ lại các proxy sống, phản hồi nhanh (<4.0s) để đưa vào pool cào.
  2. PROXY_SERVER đơn lẻ (tương thích ngược) — dự phòng khi tất cả nguồn tự tải đều lỗi/rỗng hoặc bị tắt.

  (Đã bỏ PROXY_LIST tĩnh — không dùng, luôn để trống trong thực tế. Nếu sau này cần dán tay một
  danh sách proxy trả phí, dùng lại _parse_proxy_list()/PROXY_SCRAPE_URL trỏ tới một endpoint tự
  host trả về đúng format text "ip:port" mỗi dòng, thay vì thêm lại biến môi trường riêng.)

Vì get_pool() cache theo process (lru_cache), việc "tự động tải mỗi lần cào" tự nhiên xảy ra:
mỗi lượt chạy scraper (mỗi job CI, mỗi lần chạy `python -m scraper...`) là MỘT process mới nên sẽ
tự gọi lại cả ba nguồn để lấy danh sách MỚI, không cần cache thủ công giữa các lượt chạy.

Cách dùng:
    from .proxy_pool import get_pool
    pool = get_pool()
    proxy = pool.current()          # {"server":..., "username":..., "password":...} | None
    ...
    pool.mark_dead(proxy)           # gọi khi request qua proxy này bị lỗi kết nối
    proxy = pool.current()          # lần đọc kế tiếp tự trả về proxy khác (nếu còn)
"""

from __future__ import annotations

import functools
import json
import os
from pathlib import Path
import re
import threading
import time

import httpx
from dotenv import load_dotenv

load_dotenv()

# Các chuỗi lỗi cho thấy PROXY chết (hết hạn/quota/sập/TREO) chứ không phải trang đích lỗi. Dùng để
# quyết định có nên mark_dead + rotate hay không (lỗi trang đích thì đổi proxy cũng vô ích).
#
# "Timeout" ĐƯỢC THÊM Ở ĐÂY (trước đây thiếu — bug thật): page.goto(..., wait_until="commit") chỉ
# cần nhận header đầu tiên của response, nên nếu nó timeout sau 30s thì gần như chắc chắn là PROXY
# bị treo/quá tải/hết quota (kết nối không bao giờ commit được), KHÔNG PHẢI trang đích chậm thật.
# Trước khi thêm "Timeout" vào đây: log ở sync_prices.py vẫn IN ra đúng là "[HẠ TẦNG/MẠNG]" (nhãn đó
# có check "Timeout" riêng), nhưng is_proxy_error() (dùng để quyết định mark_dead) lại KHÔNG nhận
# diện "Timeout" — nên proxy treo không bao giờ bị loại khỏi vòng quay, và MỌI source proxy tiếp
# theo trong lượt chạy (TGDD/FPT Shop/Phong Vũ) tiếp tục dùng lại đúng proxy đã treo đó, timeout lặp
# lại hàng loạt, mỗi cái tốn nguyên 30s chờ vô ích thay vì rotate ngay sang proxy sống.
#
# "ERR_TIMED_OUT" ĐƯỢC THÊM Ở ĐÂY (bug thật thứ 2, phát hiện 2026-08 từ log TGDD 100% fail): lỗi
# thực tế Chromium/Playwright ném ra khi proxy KHÔNG BAO GIỜ trả lời là "net::ERR_TIMED_OUT" —
# chuỗi này KHÔNG chứa chuỗi con "Timeout" (khác cách viết: "TIMED_OUT" viết hoa toàn bộ và tách
# chữ khác với "Timeout"). Vì is_proxy_error() dùng khớp CHUỖI CON đơn giản (không phân biệt hoa
# thường), "ERR_TIMED_OUT" lọt qua mọi marker cũ → is_proxy_error() luôn trả False cho lỗi này →
# mark_dead() KHÔNG BAO GIỜ được gọi → proxy chết bị dùng lại cho MỌI source còn lại trong hàng đợi,
# mỗi source ăn đủ 30s timeout rồi fail — đúng triệu chứng "100% fail liên tục, không thấy dòng
# 🔄 Đổi sang proxy nào" trong log thực tế của TGDD.
PROXY_ERROR_MARKERS = (
    "ERR_TUNNEL_CONNECTION_FAILED",
    "ERR_PROXY_CONNECTION_FAILED",
    "ERR_NO_SUPPORTED_PROXIES",
    "ERR_SOCKS_CONNECTION_FAILED",
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_REFUSED",
    "ERR_CONNECTION_CLOSED",
    "ERR_TIMED_OUT",          # net::ERR_TIMED_OUT — proxy không bao giờ trả lời (bug đã sửa)
    "ERR_EMPTY_RESPONSE",
    "407",  # Proxy Authentication Required — thường là hết hạn/sai quota
    "Timeout",  # page.goto/wait_for_selector treo — proxy không commit được kết nối
)


def is_proxy_error(exc_msg: str) -> bool:
    """True nếu thông báo lỗi cho thấy PROXY chết (nên rotate), không phải lỗi trang đích.

    So khớp KHÔNG phân biệt hoa/thường — tránh lặp lại đúng bug đã gặp (marker "Timeout" không
    khớp "ERR_TIMED_OUT" vì khác cách viết hoa/thường + khác chữ). Dùng .upper() cho cả 2 vế để
    marker nào thêm sau này cũng an toàn dù ai đó gõ hoa/thường khác nhau.
    """
    msg_upper = exc_msg.upper()
    return any(marker.upper() in msg_upper for marker in PROXY_ERROR_MARKERS)


# Proxy miễn phí chập chờn: một lần timeout chưa chắc là chết. Trước đây mark_dead() loại proxy
# VĨNH VIỄN ngay lần lỗi đầu tiên, nên với 5 worker dùng chung một proxy, cả pool 17–18 proxy cạn
# trong vài phút (log FPT Shop 24/11: 17/17 chết trong 8 phút) và mọi link còn lại bị "Hết proxy
# sống". Giờ:
#   - proxy chỉ bị tạm loại sau FAIL_THRESHOLD lần lỗi LIÊN TIẾP (một lần thành công reset bộ đếm);
#   - bị loại thì "nghỉ" REVIVE_AFTER_S giây rồi được thử lại, tối đa MAX_REVIVES lần mỗi lượt chạy;
#   - hết lượt hồi sinh mới tính là chết hẳn.
FAIL_THRESHOLD = int(os.environ.get("PROXY_FAIL_THRESHOLD", "3"))
REVIVE_AFTER_S = float(os.environ.get("PROXY_REVIVE_AFTER_S", "300"))
MAX_REVIVES = int(os.environ.get("PROXY_MAX_REVIVES", "2"))


class ProxyPool:
    """Danh sách proxy với con trỏ "proxy hiện tại", đếm lỗi liên tiếp và cho proxy bị tạm loại
    được thử lại sau một lúc (xem FAIL_THRESHOLD / REVIVE_AFTER_S / MAX_REVIVES).

    Thread-safe ở mức tối thiểu (Lock) vì nhiều worker asyncio / thread có thể cùng báo lỗi.
    `clock` chỉ để test truyền đồng hồ giả.
    """

    def __init__(self, proxies: list[dict], clock=time.monotonic):
        self._all = proxies
        self._fails: dict[int, int] = {}       # lỗi liên tiếp của từng proxy
        self._benched: dict[int, float] = {}   # proxy đang nghỉ -> thời điểm được thử lại
        self._revives: dict[int, int] = {}     # số lần đã hồi sinh
        self._dead: set[int] = set()           # chết hẳn (hết lượt hồi sinh)
        self._idx = 0
        self._lock = threading.Lock()
        self._clock = clock

    def _index_of(self, proxy: dict) -> int | None:
        for i, p in enumerate(self._all):
            if p == proxy:
                return i
        return None

    def _revive_due(self) -> None:
        """Đưa proxy đã nghỉ đủ lâu trở lại vòng quay. Gọi khi đang giữ lock."""
        now = self._clock()
        for i, until in list(self._benched.items()):
            if now >= until:
                del self._benched[i]
                self._fails[i] = 0
                self._revives[i] = self._revives.get(i, 0) + 1
                print(f"  ♻️  Thử lại proxy {self._all[i]['server']} sau khi nghỉ "
                      f"(lần {self._revives[i]}/{MAX_REVIVES})")

    def _usable(self, i: int) -> bool:
        return i not in self._dead and i not in self._benched

    def current(self) -> dict | None:
        """Proxy đang dùng, hoặc None nếu lúc này không có proxy nào dùng được."""
        with self._lock:
            if not self._all:
                return None
            self._revive_due()
            n = len(self._all)
            for step in range(n):
                i = (self._idx + step) % n
                if self._usable(i):
                    self._idx = i
                    return self._all[i]
            return None

    def next_proxy(self) -> dict | None:
        """Lấy proxy theo vòng tròn (Round-Robin) và nhảy con trỏ sang proxy kế tiếp.
        Dùng để phân phối đều danh sách proxy cho nhiều request/page khác nhau, tránh
        dồn tất cả request vào cùng 1 proxy làm nó bị quá tải hoặc Cloudflare chặn.
        """
        with self._lock:
            if not self._all:
                return None
            self._revive_due()
            n = len(self._all)
            for step in range(n):
                i = (self._idx + step) % n
                if self._usable(i):
                    self._idx = (i + 1) % n
                    return self._all[i]
            return None

    def mark_ok(self, proxy: dict | None) -> None:
        """Báo proxy vừa tải trang thành công — xoá bộ đếm lỗi liên tiếp."""
        if proxy is None:
            return
        with self._lock:
            i = self._index_of(proxy)
            if i is not None:
                self._fails[i] = 0

    def mark_dead(self, proxy: dict | None) -> None:
        """Báo một lần lỗi PROXY. Tên giữ nguyên để các scraper cũ không phải sửa, nhưng proxy chỉ
        bị tạm loại sau FAIL_THRESHOLD lần lỗi liên tiếp, và chỉ chết hẳn khi đã hết lượt hồi sinh."""
        if proxy is None:
            return
        with self._lock:
            i = self._index_of(proxy)
            if i is None or not self._usable(i):
                return
            self._fails[i] = self._fails.get(i, 0) + 1
            if self._fails[i] < FAIL_THRESHOLD:
                return
            self._idx = (i + 1) % len(self._all)  # lần sau bắt đầu từ proxy kế tiếp
            if self._revives.get(i, 0) >= MAX_REVIVES:
                self._dead.add(i)
                print(f"  ⚠️  PROXY chết hẳn sau {FAIL_THRESHOLD} lỗi liên tiếp: {proxy['server']} "
                      f"({self._status_locked()})")
            else:
                self._benched[i] = self._clock() + REVIVE_AFTER_S
                print(f"  ⏸️  PROXY lỗi {FAIL_THRESHOLD} lần liên tiếp, cho nghỉ {int(REVIVE_AFTER_S)}s: "
                      f"{proxy['server']} ({self._status_locked()})")

    def seconds_until_revive(self) -> float | None:
        """Số giây tới khi có proxy nghỉ xong, hoặc None nếu không còn proxy nào chờ hồi sinh."""
        with self._lock:
            if not self._benched:
                return None
            return max(0.0, min(self._benched.values()) - self._clock())

    def has_live_proxy(self) -> bool:
        with self._lock:
            return len(self._dead) < len(self._all)

    def _status_locked(self) -> str:
        usable = len(self._all) - len(self._dead) - len(self._benched)
        return (f"{usable}/{len(self._all)} proxy dùng được, {len(self._benched)} đang nghỉ, "
                f"{len(self._dead)} chết hẳn")

    def status(self) -> str:
        with self._lock:
            return self._status_locked()


_SPLIT_RE = re.compile(r"[;,\n\r]+")  # chấp nhận ";", ",", hoặc xuống dòng giữa các proxy


def _normalize_server(server: str) -> str:
    """Thêm scheme "http://" nếu thiếu — Playwright BẮT BUỘC proxy.server phải có scheme
    (vd "http://1.2.3.4:8080"); một IP:PORT trần dán thẳng từ nhà cung cấp sẽ bị Playwright từ
    chối nếu không có bước chuẩn hoá này."""
    return server if "://" in server else f"http://{server}"


def _parse_proxy_list(raw: str) -> list[dict]:
    proxies = []
    for entry in _SPLIT_RE.split(raw):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split("|")
        server = _normalize_server(parts[0].strip())
        if not server or server in ("http://", "https://"):
            continue
        cfg = {"server": server}
        if len(parts) > 1 and parts[1].strip():
            cfg["username"] = parts[1].strip()
        if len(parts) > 2 and parts[2].strip():
            cfg["password"] = parts[2].strip()
        proxies.append(cfg)
    return proxies



DEFAULT_PROXYSCRAPE_URL = (
    "https://api.proxyscrape.com/v4/free-proxy-list/get"
    "?request=display_proxies&proxy_format=ipport&format=text&country=vn"
)

DEFAULT_GEONODE_URL = (
    "https://proxylist.geonode.com/api/proxy-list"
    "?country=VN&limit=100&page=1&sort_by=lastChecked&sort_type=desc"
)

DEFAULT_PROXIFLY_URL = (
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/VN/data.txt"
)

DEFAULT_FINEPROXY_URL = "https://fineproxy.org/vi/wp-json/fineproxy/v1/free-proxies/vn"

DEFAULT_DATABAY_URL = "https://databay.com/api/v1/proxy-list?country=VN"

# monosans/proxy-list: ~2.000 proxy toàn cầu, cập nhật liên tục, có sẵn quốc gia. Thử 30/11/2026:
# 98 proxy VN, 7–20 cái tải được trang FPT/TGDD/Phong Vũ/Phúc Anh thật — nhiều hơn các nguồn cũ.
DEFAULT_MONOSANS_URL = "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies.json"


def _fetch_remote_proxy_list(url: str, timeout: float = 10.0) -> str:
    """Tải danh sách proxy thô (text) từ một API công khai. KHÔNG raise khi lỗi (mạng chập chờn /
    API rate-limit / timeout) — trả về chuỗi rỗng để caller lặng lẽ rơi xuống nguồn khác thay vì
    làm sập cả lượt chạy CI chỉ vì một API bên thứ ba tạm thời không phản hồi.
    """
    try:
        resp = httpx.get(url, timeout=timeout, follow_redirects=True)
        resp.raise_for_status()
        return resp.text
    except Exception as e:
        print(f"  ⚠️  Không tải được danh sách proxy tự động ({url}): {e}")
        return ""


def _parse_geonode_response(raw: str) -> list[dict]:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []

    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []

    proxies = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        ip, port = r.get("ip"), r.get("port")
        if not ip or not port:
            continue
        protocols = [p.lower() for p in (r.get("protocols") or [])]
        # Ưu tiên socks5 > https > http (Playwright hỗ trợ tốt socks5 & http/https)
        if "socks5" in protocols:
            scheme = "socks5"
        elif "https" in protocols:
            scheme = "https"
        elif "http" in protocols:
            scheme = "http"
        else:
            continue
        proxies.append({"server": f"{scheme}://{ip}:{port}"})
    return proxies


def _fetch_geonode_proxies(url: str, timeout: float = 10.0) -> list[dict]:
    raw = _fetch_remote_proxy_list(url, timeout=timeout)
    return _parse_geonode_response(raw) if raw else []


def _parse_proxifly_response(raw: str) -> list[dict]:
    proxies = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # Format trong file proxifly là socks5://ip:port hoặc http://ip:port
        server = _normalize_server(line)
        proxies.append({"server": server})
    return proxies


def _fetch_proxifly_proxies(url: str, timeout: float = 10.0) -> list[dict]:
    raw = _fetch_remote_proxy_list(url, timeout=timeout)
    return _parse_proxifly_response(raw) if raw else []


def _parse_fineproxy_response(raw: str) -> list[dict]:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []

    rows = data.get("rows") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []

    scored: list[tuple[float, dict]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        ip, port = r.get("ip"), r.get("port")
        protos = r.get("protos") or []
        if not ip or not port or "HTTP" not in protos:
            continue
        scored.append((r.get("score") or 0, {"server": _normalize_server(f"{ip}:{port}")}))
    scored.sort(key=lambda t: t[0], reverse=True)
    return [cfg for _, cfg in scored]


def _fetch_fineproxy_proxies(url: str, timeout: float = 10.0) -> list[dict]:
    """Tải + parse danh sách proxy VN từ FineProxy. Không raise — trả về [] khi lỗi (xem
    _fetch_remote_proxy_list / _parse_fineproxy_response)."""
    raw = _fetch_remote_proxy_list(url, timeout=timeout)
    return _parse_fineproxy_response(raw) if raw else []


def _databay_server(entry: dict) -> str | None:
    """Ghép server URI đúng scheme cho một proxy Databay. Playwright chỉ chấp nhận scheme
    http/https/socks5 cho proxy.server, và Databay không trả sẵn scheme — chỉ "protocol"
    ("Http"/"Socks5") + "ssl" (bool, chỉ áp dụng khi protocol là Http):
      - protocol "Socks5"                -> "socks5://ip:port"
      - protocol "Http" với ssl=true     -> "https://ip:port"  (proxy front-end có TLS)
      - protocol "Http" với ssl=false    -> "http://ip:port"
    Trả None nếu thiếu ip/port hoặc protocol lạ (không đoán bừa scheme — một scheme sai khiến
    Playwright launch lỗi ngay, hoặc tệ hơn là kết nối "thành công" qua sai giao thức)."""
    ip, port = entry.get("ip"), entry.get("port")
    if not ip or not port:
        return None
    protocol = str(entry.get("protocol") or "").strip().lower()
    if protocol == "socks5":
        scheme = "socks5"
    elif protocol == "http":
        scheme = "https" if entry.get("ssl") else "http"
    else:
        return None  # protocol chưa biết (vd "Socks4") — bỏ qua thay vì đoán
    return f"{scheme}://{ip}:{port}"


def _parse_databay_response(raw: str) -> list[dict]:
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []

    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []

    scored: list[tuple[float, dict]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        # Phòng hờ dù URL đã lọc country=VN — không tin tưởng mù quáng field lọc phía server.
        if str(r.get("iso") or "").upper() != "VN":
            continue
        server = _databay_server(r)
        if not server:
            continue
        # uptime (%) làm điểm xếp hạng, giống "score" của FineProxy — uptime cao hơn có xu hướng
        # sống lâu hơn trong một lượt chạy, nên ưu tiên đứng trước trong danh sách đã gộp.
        scored.append((r.get("uptime") or 0, {"server": server}))
    scored.sort(key=lambda t: t[0], reverse=True)
    return [cfg for _, cfg in scored]


def _fetch_databay_proxies(url: str, timeout: float = 10.0) -> list[dict]:
    """Tải + parse danh sách proxy VN từ Databay. Không raise — trả về [] khi lỗi (xem
    _fetch_remote_proxy_list / _parse_databay_response)."""
    raw = _fetch_remote_proxy_list(url, timeout=timeout)
    return _parse_databay_response(raw) if raw else []


def _parse_monosans_response(raw: str, country: str = "VN") -> list[dict]:
    """proxies.json của monosans: [{"protocol":"http|socks4|socks5","host","port",
    "geolocation":{"country":{"iso_code":"VN"}}}, ...]. Chỉ giữ proxy của `country`, và chỉ
    http/socks5 vì Playwright không hỗ trợ socks4."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    proxies = []
    for r in data:
        if not isinstance(r, dict):
            continue
        geo = (r.get("geolocation") or {}).get("country") or {}
        if str(geo.get("iso_code") or "").upper() != country:
            continue
        scheme = str(r.get("protocol") or "").lower()
        host, port = r.get("host"), r.get("port")
        if scheme not in ("http", "socks5") or not host or not port:
            continue
        proxies.append({"server": f"{scheme}://{host}:{port}"})
    return proxies


def _fetch_monosans_proxies(url: str, timeout: float = 20.0) -> list[dict]:
    raw = _fetch_remote_proxy_list(url, timeout=timeout)
    return _parse_monosans_response(raw) if raw else []


def _truthy_env(name: str, default: str = "1") -> bool:
    return os.environ.get(name, default).strip().lower() not in ("0", "false", "no", "")


HEALTH_TEST_URLS = (
    "https://fptshop.com.vn/",
    "https://www.thegioididong.com/",
)
HEALTH_MIN_BYTES = 30_000  # trang chủ thật nặng hàng trăm KB; trang chặn/lỗi chỉ vài KB


def _proxy_client(p: dict, timeout: float) -> httpx.Client:
    auth = (p["username"], p.get("password", "")) if p.get("username") else None
    return httpx.Client(proxy=httpx.Proxy(p["server"], auth=auth), timeout=timeout, follow_redirects=True)


def _fetches_real_page(p: dict, url: str, timeout: float) -> bool:
    """True nếu tải được trang thật qua proxy: HTTP 200 và ít nhất HEALTH_MIN_BYTES byte.
    Đọc dần rồi dừng khi đủ byte, không tải hết trang."""
    try:
        with _proxy_client(p, timeout) as client:
            with client.stream("GET", url, headers={"User-Agent": _HEALTH_UA}) as resp:
                if resp.status_code != 200:
                    return False
                got = 0
                for chunk in resp.iter_bytes():
                    got += len(chunk)
                    if got >= HEALTH_MIN_BYTES:
                        return True
                return False
    except Exception:
        return False


_HEALTH_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def _health_check_proxies(proxies: list[dict], timeout: float = 8.0, max_workers: int = 60) -> list[dict]:
    """Giữ lại proxy tải được TRANG THẬT của FPT Shop hoặc TGDĐ (HTTP 200, đủ dung lượng).

    Trước đây chấp nhận mọi mã HTTP, kể cả 403/429: proxy bị site chặn vẫn được coi là "sống",
    nên 18 proxy qua kiểm tra mà chỉ 3–4 cái tải được trang thật (thử 30/11/2026). Không còn
    proxy nào đạt thì trả [] (trước đây trả lại cả danh sách gốc, nghĩa là đổ hàng trăm proxy
    chết vào pool)."""
    if not proxies:
        return []

    import concurrent.futures

    def check_one(p: dict) -> dict | None:
        for url in HEALTH_TEST_URLS:
            if _fetches_real_page(p, url, timeout):
                return p
        return None

    live = []
    print(f"  🔍 Đang kiểm tra {len(proxies)} proxy bằng trang thật FPT Shop / TGDĐ...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        for res in executor.map(check_one, proxies):
            if res:
                live.append(res)

    print(f"  ⚡ {len(live)}/{len(proxies)} proxy tải được trang thật (<{timeout:.0f}s).")
    return live


CACHE_DIR = Path(__file__).resolve().parent.parent / ".cache"
CACHE_FILE = CACHE_DIR / "live_proxies.json"
CACHE_TTL_SECONDS = 45 * 60  # Cache sống trong 45 phút


def _read_cached_proxies() -> list[dict] | None:
    """Đọc danh sách proxy đã kiểm tra sống từ file cache nếu còn trong hạn (45 phút).
    Giúp các danh mục cào liên tiếp (hoặc các process python chạy kế tiếp) KHÔNG phải
    tải lại 400+ proxy và health-check lại từ đầu, tiết kiệm 5-15s mỗi lần chạy.
    """
    try:
        if not CACHE_FILE.exists():
            return None
        mtime = CACHE_FILE.stat().st_mtime
        age = time.time() - mtime
        if age > CACHE_TTL_SECONDS:
            return None  # Cache đã quá hạn

        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        proxies = data.get("proxies") if isinstance(data, dict) else None
        if isinstance(proxies, list) and len(proxies) >= 3:
            minutes_left = int((CACHE_TTL_SECONDS - age) / 60)
            print(f"  ⚡ Dùng lại {len(proxies)} proxy VN từ cache ({int(age / 60)} phút trước, còn hạn {minutes_left}p) — KHÔNG cần quét lại!")
            return proxies
    except Exception as e:
        print(f"  ⚠️  Lỗi đọc cache proxy: {e}")
    return None


def _save_cached_proxies(proxies: list[dict]) -> None:
    """Lưu danh sách proxy còn sống vào file cache để các danh mục/tiến trình sau dùng ngay."""
    if not proxies or len(proxies) < 3:
        return
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": time.time(),
            "count": len(proxies),
            "proxies": proxies,
        }
        CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  💾 Đã lưu {len(proxies)} proxy VN còn sống vào cache ({CACHE_FILE.name}) cho các danh mục tiếp theo.")
    except Exception as e:
        print(f"  ⚠️  Không lưu được cache proxy: {e}")


def _load_proxies() -> list[dict]:
    """Xem thứ tự ưu tiên nguồn proxy ở docstring đầu file:
    1. Kiểm tra File Cache (nếu còn hạn 45 phút -> DÙNG NGAY trong 0.01s).
    2. Nếu cache rỗng/hết hạn -> Gộp tự động ProxyScrape + Proxifly + Geonode -> Test song song -> Lưu cache.
    3. Dự phòng PROXY_SERVER đơn lẻ từ .env.
    """
    # Bước 1: Thử dùng cache nếu có
    if _truthy_env("PROXY_CACHE_ENABLED"):
        cached = _read_cached_proxies()
        if cached:
            return cached

    # Bước 2: Tự động tải từ các nguồn và kiểm tra
    if _truthy_env("PROXY_AUTO_FETCH"):
        merged: list[dict] = []
        seen_servers: set[str] = set()

        def _add_all(proxies: list[dict]) -> int:
            added = 0
            for p in proxies:
                if p["server"] not in seen_servers:
                    seen_servers.add(p["server"])
                    merged.append(p)
                    added += 1
            return added

        # Nguồn 1: ProxyScrape — text thuần "ip:port" mỗi dòng.
        ps_url = os.environ.get("PROXY_SCRAPE_URL", "").strip() or DEFAULT_PROXYSCRAPE_URL
        raw_ps = _fetch_remote_proxy_list(ps_url)
        n_ps = _add_all(_parse_proxy_list(raw_ps) if raw_ps else [])
        print(f"  ℹ️  ProxyScrape: {n_ps} proxy VN.")

        # Nguồn 2: Proxifly VN — danh sách proxy VN cập nhật liên tục hàng giờ trên GitHub (hàng trăm proxy VN)
        if _truthy_env("PROXY_PROXIFLY_FETCH"):
            pf_url = os.environ.get("PROXY_PROXIFLY_URL", "").strip() or DEFAULT_PROXIFLY_URL
            n_pf = _add_all(_fetch_proxifly_proxies(pf_url))
            print(f"  ℹ️  Proxifly VN: {n_pf} proxy VN mới (không trùng ProxyScrape).")

        # Nguồn 3: Geonode VN — API proxy theo quốc gia VN kèm thông tin protocol
        if _truthy_env("PROXY_GEONODE_FETCH"):
            gn_url = os.environ.get("PROXY_GEONODE_URL", "").strip() or DEFAULT_GEONODE_URL
            n_gn = _add_all(_fetch_geonode_proxies(gn_url))
            print(f"  ℹ️  Geonode VN: {n_gn} proxy VN mới.")

        # Nguồn 4: FineProxy VN — JSON {"rows":[{"ip","port","protos",...}]}
        if _truthy_env("PROXY_FINEPROXY_FETCH"):
            fp_url = os.environ.get("PROXY_FINEPROXY_URL", "").strip() or DEFAULT_FINEPROXY_URL
            n_fp = _add_all(_fetch_fineproxy_proxies(fp_url))
            print(f"  ℹ️  FineProxy: {n_fp} proxy VN mới.")

        # Nguồn 5: Databay VN — JSON {"data":[{"ip","port","protocol","ssl","iso",...}]}
        if _truthy_env("PROXY_DATABAY_FETCH"):
            db_url = os.environ.get("PROXY_DATABAY_URL", "").strip() or DEFAULT_DATABAY_URL
            n_db = _add_all(_fetch_databay_proxies(db_url))
            print(f"  ℹ️  Databay: {n_db} proxy VN mới.")

        # Nguồn 6: monosans/proxy-list — JSON toàn cầu có quốc gia, lọc VN
        if _truthy_env("PROXY_MONOSANS_FETCH"):
            ms_url = os.environ.get("PROXY_MONOSANS_URL", "").strip() or DEFAULT_MONOSANS_URL
            n_ms = _add_all(_fetch_monosans_proxies(ms_url))
            print(f"  ℹ️  monosans VN: {n_ms} proxy VN mới.")

        if merged:
            print(f"  ℹ️  Đã tải tổng {len(merged)} proxy (miễn phí, tự động, gộp các nguồn).")
            live_proxies = _health_check_proxies(merged)
            if live_proxies:
                _save_cached_proxies(live_proxies)
                return live_proxies
            print("  ⚠️  Không proxy nào tải được trang thật — thử PROXY_SERVER (nếu có cấu hình).")
        else:
            print("  ⚠️  Danh sách proxy tự động rỗng/lỗi (tất cả các nguồn) — thử PROXY_SERVER (nếu có cấu hình).")

    # Tương thích ngược: PROXY_SERVER đơn lẻ -> danh sách 1 proxy.
    server = os.environ.get("PROXY_SERVER", "").strip()
    if not server:
        return []
    cfg = {"server": _normalize_server(server)}
    user = os.environ.get("PROXY_USERNAME", "").strip()
    pwd = os.environ.get("PROXY_PASSWORD", "").strip()
    if user:
        cfg["username"] = user
        cfg["password"] = pwd
    return [cfg]


@functools.lru_cache(maxsize=1)
def get_pool() -> ProxyPool:
    """Pool dùng chung cho cả lượt chạy (một process). lru_cache đảm bảo mọi scraper/worker
    trong cùng process CHIA SẺ cùng một trạng thái "proxy nào đã chết" — proxy hết hạn ở
    discover_fptshop sẽ không bị dùng lại ở discover_phongvu trong cùng lượt chạy.

    Vì cache theo PROCESS (không phải theo ngày/theo file), việc tự động tải proxy mới xảy ra
    tự nhiên mỗi khi có một process Python mới chạy (mỗi job CI, mỗi lần gọi
    `python -m scraper.sync_prices` / `python -m scraper.discover_*`)."""
    return ProxyPool(_load_proxies())