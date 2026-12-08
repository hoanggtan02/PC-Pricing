"""So giá MÁY BỘ (PC lắp sẵn) theo CẤU HÌNH.

Máy bộ của mỗi shop là hàng riêng, không có mã chung, nên không dùng được bảng products/sources.
Ở đây mỗi máy được quy về một "chữ ký cấu hình": CPU / RAM / SSD / card rời / Windows,
rồi so máy TNC với máy đối thủ theo chữ ký đó.

Nguồn TNC: API getProduct.php (tìm LIKE theo tên, tối đa 200 mẫu mỗi lượt, không phân trang).
Để không sót mẫu, từ khóa nào trả đủ 200 mẫu sẽ được tách nhỏ bằng cách nối thêm 1 ký tự
("Máy bộ TNC" -> "Máy bộ TNC a" ... "Máy bộ TNC 9" -> ...), lặp đến khi mọi nhánh < 200.

Biến môi trường:
    TNC_PRODUCT_API_URL   mặc định https://www.tnc.com.vn/api/getProduct.php
    TNC_PRODUCT_API_KEY   khóa API (gửi qua header X-API-KEY)
"""

from __future__ import annotations

import os
import re
import string
from dataclasses import dataclass, field

TNC_API_URL_DEFAULT = "https://www.tnc.com.vn/api/getProduct.php"
TNC_API_CAP = 200
# Từ khóa gốc. "Máy bộ TNC" luôn chạm 200 nên sẽ tự tách; các nhóm có tên tiếng Việt được liệt kê
# sẵn để việc tách tiếp chỉ phải nối ký tự ASCII (mã CPU), không phụ thuộc collation của MySQL.
TNC_SEED_KEYWORDS = (
    "Máy bộ TNC Văn Phòng",
    "Máy bộ TNC Gaming",
    "Máy bộ TNC Workstation",
    "Máy bộ TNC Mini",
    "Máy bộ TNC x",
    "Máy bộ TNC",
)
_SPLIT_CHARS = string.ascii_lowercase + string.digits
_MAX_SPLIT_DEPTH = 4


# ---------------------------------------------------------------------------
# Tách cấu hình
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PcConfig:
    cpu: str | None          # vd "i5-14400", "r5-5600gt", "u7-265kf", "c5-120u"
    ram_gb: int | None       # tổng dung lượng RAM
    ssd_gb: int | None       # đã gom nhóm: 128/256/512/1024/2048...
    gpu: str | None          # card rời, vd "rtx3050", "rtx5070ti", "rx6500xt", "t400"; "vga" = có card nhưng không ghi model;
                             # None = đồ họa tích hợp
    windows: bool            # có kèm Windows bản quyền

    @property
    def key(self) -> str:
        """Chữ ký đầy đủ dùng để so trùng khớp."""
        return f"{self.cpu}|{self.ram_gb}|{self.ssd_gb}|{self.gpu or '-'}|{'win' if self.windows else 'dos'}"

    @property
    def complete(self) -> bool:
        return bool(self.cpu and self.ram_gb and self.ssd_gb)


def _ssd_bucket(gb: int) -> int:
    """240/250/256 -> 256; 480/500/512 -> 512; 960/1000/1024 -> 1024..."""
    for size in (128, 256, 512, 1024, 2048, 4096):
        if gb <= size * 1.0 and gb >= size * 0.9:
            return size
    return gb


def _to_gb(num: str, unit: str) -> int:
    n = float(num.replace(",", "."))
    return int(round(n * 1000)) if unit.lower().startswith("t") else int(round(n))


_CPU_PATTERNS = (
    # Intel Core Ultra 7 265KF / U7 265 / Ultra 5 225
    (re.compile(r"\b(?:core\s*)?ultra\s*([3579])\s*[- ]?\s*(\d{3}[a-z]{0,2})\b", re.I), "u{0}-{1}"),
    (re.compile(r"\bu([3579])\s*[- ]?\s*(\d{3}[a-z]{0,2})\b", re.I), "u{0}-{1}"),
    # Intel Core i5-14400F / I5 14400 / i5 12400
    (re.compile(r"\bi([3579])\s*[- ]?\s*(\d{4,5}[a-z]{0,2})\b", re.I), "i{0}-{1}"),
    # Intel Core 5 120U / Core 3 100U (thế hệ mới, không có chữ i)
    (re.compile(r"\bcore\s*([3579])\s+(\d{3}[a-z]{0,2})\b", re.I), "c{0}-{1}"),
    # AMD Ryzen 5 5600GT / R5 5600GT / R5-5500GT / Ryzen™ 5 3400G
    (re.compile(r"\bryzen\W{0,2}\s*([3579])\s*[- ]?\s*(\d{4}(?:x3d\d?|[a-z]{0,3}))\b", re.I), "r{0}-{1}"),
    (re.compile(r"\br([3579])\s*[- ]?\s*(\d{4}(?:x3d\d?|[a-z]{0,3}))\b", re.I), "r{0}-{1}"),
    # Intel Pentium / Celeron G6400, G4900
    (re.compile(r"\b(g\d{4}[a-z]?)\b", re.I), "{0}"),
    # Xeon E-2324G / W-2223
    (re.compile(r"\bxeon\s*([ew])\s*-?\s*(\d{4}[a-z]?)\b", re.I), "xeon-{0}{1}"),
    # Intel N97 / N100 / N150 (mini PC)
    (re.compile(r"\b(n\d{2,3})\b", re.I), "{0}"),
)

_GPU_RE = re.compile(
    r"\b(?:(rtx\s*pro|rtx|gtx|gt|rx|arc)\s*[- ]?\s*(\d{3,4})\s*(ti\s*super|ti|super|xtx|xt|gre|s)?"
    r"|(t\d{3,4}|a\d{3,4}|quadro\s*\w+)"
    # "VGA 3050 6GB", "VGA 4000 ADA". Chỉ nhận chữ hãng trước số, để "VGA A1000"/"VGA T400" rơi về nhánh trên.
    r"|vga\s*(?:(?:nvidia|geforce)\s*)?(\d{4})\s*(ti\s*super|ti|super|xt|ada)?)\b",
    re.I,
)
# Có card rời nhưng không ghi model, vd TNC "VGA 4GB"
_GPU_UNKNOWN_RE = re.compile(r"\bvga\s*\d{1,2}\s*gb?\b", re.I)


def _gpu_suffix(suf: str | None) -> str:
    suf = (suf or "").lower().replace(" ", "")
    return "super" if suf == "s" else suf  # "4070S", "1660S" = SUPER


def _cpu_of(text: str) -> str | None:
    for rx, fmt in _CPU_PATTERNS:
        m = rx.search(text)
        if m:
            return fmt.format(*(g.lower() for g in m.groups())).replace(" ", "")
    return None


def _ram_of(text: str) -> int | None:
    m = re.search(r"(\d)\s*x\s*(\d{1,3})\s*gb", text, re.I)
    if m:
        return int(m.group(1)) * int(m.group(2))
    m = re.search(r"\bram\s*:?\s*(?:(?:lp)?ddr\d\w*\s*)?(\d{1,3})\s*g(?:b)?\b", text, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"\|\s*(\d{1,3})\s*gb?\s*(?:(?:lp)?ddr\d\w*\s*)?\|", text, re.I)  # "HHPC CORE i5 12400F | 16G | RTX..."
    if m:
        return int(m.group(1))
    m = re.search(r"(\d{1,3})\s*gb\s*(?:ram|ddr)", text, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"-(\d{1,3})g-", text, re.I)  # mã TNC kiểu I510400-16G-500G-W11H
    return int(m.group(1)) if m else None


def _ssd_of(text: str) -> int | None:
    # Bỏ số < 100GB: mô tả hay có "16GB PCIe", "32GB NVMe"... không phải dung lượng SSD
    for rx in (r"ssd\s*:?\s*(\d+(?:[.,]\d+)?)\s*(gb|tb|g|t)\b",
               r"(\d+(?:[.,]\d+)?)\s*(gb|tb)\s*(?:ssd|nvme|pcie|m\.2)",
               r"-\d{1,3}g-(\d+)(g|t)\b",
               r"ssd\s*:?\s*(\d{3,4})()(?=\s*[/|)])"):  # "SSD 500/" quên ghi đơn vị -> GB
        for m in re.finditer(rx, text, re.I):
            gb = _to_gb(m.group(1), m.group(2) or "g")
            if gb >= 100:
                return _ssd_bucket(gb)
    return None


def _gpu_of(text: str) -> str | None:
    for m in _GPU_RE.finditer(text):
        if m.group(1):
            return f"{m.group(1).lower().replace(' ', '')}{m.group(2)}{_gpu_suffix(m.group(3))}"
        if m.group(4):
            return m.group(4).lower().replace(" ", "")
        if m.group(5):  # "VGA 3050 6GB" -> đoán NVIDIA RTX theo số
            num = m.group(5)
            return f"{'gtx' if num.startswith('16') else 'rtx'}{num}{_gpu_suffix(m.group(6))}"
    if _GPU_UNKNOWN_RE.search(text):
        return "vga"
    return None


def parse_config(title: str) -> PcConfig:
    """Tách cấu hình từ tên máy. Ưu tiên phần trong ngoặc (TNC, Phong Vũ ghi cấu hình ở đó)."""
    inner = " / ".join(re.findall(r"\(([^()]*\d[^()]*)\)", title))
    text = inner or title
    full = title
    windows = bool(re.search(r"\bwin(dows)?\b|\bw1[01][a-z]*\b|-w11", full, re.I)) and not re.search(
        r"free\s*dos|no\s*os|không\s*(kèm\s*)?(hđh|hệ điều hành|win)", full, re.I)
    return PcConfig(
        cpu=_cpu_of(text) or _cpu_of(full),
        ram_gb=_ram_of(text) or _ram_of(full),
        ssd_gb=_ssd_of(text) or _ssd_of(full),
        gpu=_gpu_of(text),
        windows=windows,
    )


# ---------------------------------------------------------------------------
# So khớp
# ---------------------------------------------------------------------------

@dataclass
class Match:
    level: str               # "exact" | "near" | "segment"
    diffs: list[str] = field(default_factory=list)


def compare(ours: PcConfig, theirs: PcConfig) -> Match | None:
    """exact: trùng cả 5 phần. near: cùng CPU + card rời, khác RAM/SSD/Windows.
    segment: cùng dòng CPU (i5, r5...) và cùng có/không card rời."""
    if not (ours.cpu and theirs.cpu):
        return None
    diffs = []
    if ours.ram_gb != theirs.ram_gb:
        diffs.append(f"RAM {ours.ram_gb or '?'}GB vs {theirs.ram_gb or '?'}GB")
    if ours.ssd_gb != theirs.ssd_gb:
        diffs.append(f"SSD {ours.ssd_gb or '?'}GB vs {theirs.ssd_gb or '?'}GB")
    if ours.windows != theirs.windows:
        diffs.append("TNC có Windows" if ours.windows else "Đối thủ có Windows")
    if ours.cpu == theirs.cpu and ours.gpu == theirs.gpu:
        return Match("exact" if not diffs else "near", diffs)
    if ours.cpu.split("-")[0] == theirs.cpu.split("-")[0] and bool(ours.gpu) == bool(theirs.gpu):
        return Match("segment", [f"CPU {ours.cpu} vs {theirs.cpu}"]
                     + ([f"VGA {ours.gpu} vs {theirs.gpu}"] if ours.gpu != theirs.gpu else []) + diffs)
    return None


_LEVEL_RANK = {"exact": 0, "near": 1, "segment": 2}


def best_match(ours: PcConfig, candidates: list[dict]) -> tuple[Match, dict] | None:
    """Máy đối thủ giống nhất: mức khớp cao nhất, rồi ít điểm khác nhất, rồi giá thấp nhất.
    Mỗi phần tử candidates cần có khóa "config" (PcConfig) và "price"."""
    best = None
    for c in candidates:
        m = compare(ours, c["config"])
        if not m:
            continue
        rank = (_LEVEL_RANK[m.level], len(m.diffs), c.get("price") or float("inf"))
        if best is None or rank < best[0]:
            best = (rank, m, c)
    return (best[1], best[2]) if best else None


# ---------------------------------------------------------------------------
# Lấy máy bộ TNC từ API
# ---------------------------------------------------------------------------

def _api_search(client, url: str, key: str, keyword: str) -> list[dict]:
    r = client.get(url, params={"keyword": keyword, "limit": TNC_API_CAP, "in_stock_first": 0},
                   headers={"X-API-KEY": key})
    r.raise_for_status()
    text = r.content.decode("utf-8-sig").strip()
    data = __import__("json").loads(text) if text else []
    if isinstance(data, dict):  # {"status":"error",...}
        raise RuntimeError(f"TNC API: {data.get('message')}")
    return data


def fetch_tnc_pcs(api_url: str | None = None, api_key: str | None = None) -> tuple[list[dict], list[str]]:
    """Trả về (danh sách máy bộ TNC không trùng, cảnh báo).
    Cảnh báo khi một từ khóa đã tách tới độ sâu tối đa mà vẫn chạm 200 (có thể sót mẫu)."""
    import httpx

    url = api_url or os.environ.get("TNC_PRODUCT_API_URL") or TNC_API_URL_DEFAULT
    key = api_key or os.environ.get("TNC_PRODUCT_API_KEY", "")
    if not key:
        raise RuntimeError("Thiếu TNC_PRODUCT_API_KEY")
    found: dict[str, dict] = {}
    warnings: list[str] = []
    with httpx.Client(timeout=30) as client:
        def walk(keyword: str, depth: int) -> None:
            rows = _api_search(client, url, key, keyword)
            for row in rows:
                if str(row.get("title") or "").lower().startswith("máy bộ tnc"):
                    found.setdefault(str(row["value"]), row)
            if len(rows) < TNC_API_CAP:
                return
            if depth >= _MAX_SPLIT_DEPTH:
                warnings.append(f"Từ khóa '{keyword}' vẫn trả {TNC_API_CAP} mẫu, có thể sót")
                return
            sep = " " if depth == 0 else ""
            for ch in _SPLIT_CHARS:
                walk(keyword + sep + ch, depth + 1)

        for seed in TNC_SEED_KEYWORDS:
            walk(seed, 0)
    return list(found.values()), warnings


def tnc_rows(raw: list[dict]) -> list[dict]:
    """Chuẩn hóa máy TNC: bỏ mẫu không tách được cấu hình; giá 0 = liên hệ (giữ lại, price=None)."""
    out = []
    for row in raw:
        title = re.sub(r"\s+", " ", str(row.get("title") or "")).strip()
        cfg = parse_config(title)
        if not cfg.complete:
            continue
        price = float(row.get("price") or 0)
        out.append({
            "shop": "Thành Nhân",
            "shop_id": str(row.get("value")),
            "name": title,
            "price": price or None,
            "stock": int(row.get("tton") or 0),
            "url": f"https://www.tnc.com.vn/{row.get('friendly_url')}.html" if row.get("friendly_url") else None,
            "config": cfg,
        })
    return out
