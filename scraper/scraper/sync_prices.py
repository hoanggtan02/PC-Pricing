"""Script cào giá đồng bộ theo link đã có trong Database (Mode B).
Cách dùng:
    python -m scraper.sync_prices                          # cào tất cả active sources, ghi vào Supabase
    python -m scraper.sync_prices --dry                     # cào và in ra, không ghi vào DB
    python -m scraper.sync_prices --competitor "GearVN"     # chỉ cào MỘT cửa hàng (job song song)
    python -m scraper.sync_prices --category "Mainboard"    # chỉ cào MỘT danh mục
    python -m scraper.sync_prices --skip-refresh             # không refresh cache cuối (dành cho job riêng)
    python -m scraper.sync_prices --failures-file out.tsv   # ghi danh sách link cào lỗi ra file TSV
"""

from __future__ import annotations

import os
import argparse
import asyncio
from collections import Counter
import random
import re
import sys
import json
from playwright.async_api import async_playwright, Page

# Windows console encoding fix
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from .config import is_old_listing_name
from .db import deactivate_source, deactivate_all_sources, update_source_used, get_client, insert_price, fetch_active_sources
from .proxy_pool import get_pool, is_proxy_error
from . import vn_relay
from .stock import is_out_of_stock

CONCURRENCY_LIMIT = 5  

PER_COMPETITOR_CONCURRENCY = {
    "CellphoneS": 4,
    "Thành Nhân": 8,    
    "An Phát PC": 4,
    "Phúc Anh": 1,  # Đặt concurrency = 1 cho Phúc Anh để cào tuần tự, tránh Cloudflare Rate-Limit (HTTP 429)
    "An Khang": 2,  # Đặt concurrency = 2 cho An Khang để tránh Server Disconnect
    "Wifi.com.vn": 2,  # httpx + Googlebot UA — giới hạn 2 request song song để tránh Server Disconnect
    "Laptop World": 4,  # SSR tĩnh phản hồi nhanh
    "Xgear": 4,  # httpx, không cần trình duyệt
}

# robots.txt của shop yêu cầu nghỉ chừng này giây giữa hai lượt mở trang (Crawl-delay). Tính chung cho
# mọi worker. An Phát: "Crawl-delay: 5" (xem 29/12/2026). Xgear không ghi trong robots.txt, nhưng lượt
# 27/12/2026 mở ~116 link liên tục thì bị 403, nên tự giãn 2 giây (853 link ~ 30 phút).
CRAWL_DELAY_S = {"An Phát PC": 5.0, "Xgear": 2.0}

# Shop phải đi chậm thì mỗi lượt chỉ làm mới chừng này link CŨ NHẤT. Dashboard giữ giá 36 giờ:
# 900 link x 4 lượt/ngày phủ hết ~2.300 link của An Phát trong chưa tới 1 ngày.
MAX_LINKS_PER_RUN = {"An Phát PC": 900}

# Chừng này link liên tiếp bị shop chặn (403/429/trang chặn) thì ngưng shop đó trong lượt này. Trước đây
# job An Phát mở hết 2.298 link dù bị chặn từ link đầu, chạy tới trần 4 giờ (27-28/12/2026).
BLOCK_STOP_AFTER = 20

MIN_VALID_PRICE = 500
DISCONTINUED_PATTERN = r"\b(?:ngừng|ngưng|ngung)\s+kinh\s+doanh\b"

# ── Phát hiện trang có khả năng bị CHẶN BOT (Cloudflare challenge/WAF) thay vì "đổi cấu trúc" ──
# BUG THỰC TẾ (An Phát, phát hiện 2026-08): hàng loạt "Không tìm thấy giá trên trang" với html
# CHỈ 0–6.5KB — quá nhỏ so với một trang sản phẩm THẬT (mọi trang trong hệ thống đều nặng
# menu/tracker, xem ghi chú ở discover_anphat.py — "An Phát giữ các kết nối mạng luôn mở do
# tracker"). Kích thước này khớp với một trang CHALLENGE/CHẶN BOT điển hình (Cloudflare "Just a
# moment", trang lỗi rút gọn…) hơn là "trang sản phẩm đã đổi cấu trúc". Nếu cứ báo lỗi PARSE ngay
# ở trường hợp này là bỏ lỡ cơ hội — nhiều khi chỉ cần CHỜ LÂU HƠN hoặc thử lại là qua được.
#
# MIN_HTML_LEN_SUSPECT_BLOCK là một ngưỡng heuristic (không tuyệt đối) — điều chỉnh nếu phát hiện
# một site nào đó có trang sản phẩm THẬT nhỏ hơn mức này (hiếm, vì mọi trang trong hệ thống đều
# nặng menu+tracker theo ghi chú của các discover_*.py).
MIN_HTML_LEN_SUSPECT_BLOCK = 15000
_BLOCK_PAGE_SIGNS = re.compile(
    r"just a moment|attention required|access denied|are you a human|"
    r"checking your browser|cloudflare|forbidden|một chút nữa|xin chờ|"
    r"verify you are human|bot detected|too many requests|rate limit|"
    r"request unsuccessful|incapsula",
    re.IGNORECASE,
)


def _looks_blocked(html: str) -> bool:
    """True nếu trang trông giống trang CHẶN BOT/chưa tải xong hơn là trang sản phẩm thật — xem
    ghi chú ở MIN_HTML_LEN_SUSPECT_BLOCK. Dùng để quyết định có đáng thử lại với thời gian chờ dài
    hơn trước khi báo lỗi PARSE hẳn hay không."""
    if not html:
        return True
    if len(html) < MIN_HTML_LEN_SUSPECT_BLOCK:
        return True
    return bool(_BLOCK_PAGE_SIGNS.search(html[:8000]))


def _concurrency_for(competitor: str | None) -> int:
    """Số worker song song cho lượt chạy này. Khi lượt chạy CHỈ lo MỘT competitor (job matrix
    theo cửa hàng, xem sync.yml) và competitor đó có override riêng, dùng giá trị thấp hơn.
    Mọi trường hợp khác (nhiều competitor trong hàng đợi, hoặc competitor không có override)
    giữ nguyên CONCURRENCY_LIMIT — không đổi hành vi của các cửa hàng khác."""
    if competitor and competitor in PER_COMPETITOR_CONCURRENCY:
        return PER_COMPETITOR_CONCURRENCY[competitor]
    return CONCURRENCY_LIMIT


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# Chỉ bật Proxy Việt Nam cho đúng 4 cửa hàng THỰC SỰ chặn IP nước ngoài (Phúc Anh, FPT Shop, Phong Vũ, Thế Giới Di Động).
# Các cửa hàng còn lại (Thành Nhân, Memoryzone, Tin Học Ngôi Sao, HACOM, CellphoneS, An Phát, GearVN, An Khang...)
# sẽ chạy TRỰC TIẾP (Direct) để tiết kiệm chi phí proxy, tăng tốc độ và tránh tốn dung lượng proxy không cần thiết.
# Hỗ trợ tùy chỉnh qua env var nếu muốn: PROXY_COMPETITORS="Phúc Anh,FPT Shop" hoặc PROXY_ALL=1
_env_proxy_all = os.getenv("PROXY_ALL", "").strip().lower() in ("1", "true", "yes")
_env_proxy_comps = os.getenv("PROXY_COMPETITORS", "").strip()

if _env_proxy_all:
    PROXY_COMPETITORS = {"*"}  # mọi cửa hàng; được thay bằng tên thật sau khi SELECTORS khai báo
elif _env_proxy_comps:
    PROXY_COMPETITORS = {c.strip() for c in _env_proxy_comps.split(",") if c.strip()}
else:
    # Các shop chặn IP nước ngoài. An Khang thêm 30/11/2026: từ runner GitHub (Mỹ) chỉ nhận trang
    # ~45KB không có giá, từ IP VN thì trang đầy đủ — 0 giá từ 15/10 tới 30/11/2026.
    PROXY_COMPETITORS = {"Phúc Anh", "FPT Shop", "Phong Vũ", "Thế Giới Di Động", "An Khang"}

GOTO_TIMEOUT_MS = {
    "default": 30000,
    "proxy": 15000,
}

SELECTORS = {
    "CellphoneS": [".product__price--show", ".sale-price", "[itemprop='price']"],
    "GearVN": [".product-price", ".pro-price", ".price-current"],
    "Thành Nhân": [".new-price", ".deal-price-value", ".product-price"],
    # Ô giá chính nằm trong .product-info-container; khối "sản phẩm đã xem" (JS) cũng có
    # .js-pro-total-price của SP khác (2026-12: màn Samsung G5 bị ghi giá 25.999.000đ của Asus S16).
    "An Phát PC": [".product-info-container .js-pro-total-price", ".p-price", ".d-pro-price", ".price-current"],
    "Phong Vũ": [".css-1755xpx", ".product-price", ".price-current", "span[class*='price']"],
    "Hà Nội Computer": [".dpro-p-price", ".price-current", ".product-price"],
    "Memoryzone": [".product-price", ".price-current"],
    "FPT Shop": [".l3-semibold", ".h3-semibold", "span[style*='linear-gradient']", ".pc\\:h4-bold", "[class*='text-2xl']", ".b1-semibold", ".fpt-price", ".price-current"],
    "Thế Giới Di Động": [".box-price-present", ".price-current"],
    "Tin Học Ngôi Sao": [".pdPrice span", ".pdPrice", "[itemprop='price']"],
    "Phúc Anh": [".pd-special-price", ".sale-price", ".pd-price", ".p-price2", ".price-current", ".p-price"],
    "An Khang": [".pd-table-2021 .pro-price", ".p-detail-right .pro-price", ".pro-price", ".detail-price", ".product-price", ".pd-price", ".giakuyenmai", ".special-price"],
    "Vũ Hoàng Telecom": [".summary .price ins .woocommerce-Price-amount", ".summary .price .woocommerce-Price-amount", ".summary p.price", ".price", ".az-price ins", ".az-price"],
    "Wifi.com.vn": [".pd-deal-price", ".pd-price", ".p-price", ".price-detail", ".detail-price", ".price"],
    "Laptop World": [".js-this-product"],
}

# PROXY_ALL=1: trước đây dùng SELECTORS trước khi khai báo -> NameError lúc import.
if PROXY_COMPETITORS == {"*"}:
    PROXY_COMPETITORS = set(SELECTORS.keys())

_AVAILABILITY_OUT = {"outofstock", "soldout", "discontinued", "preorder", "presale"}
_AVAILABILITY_IN = {
    "instock", "limitedavailability", "onlineonly", "backorder",
}


def _availability_to_in_stock(availability_raw) -> bool | None:
    """Map giá trị offers.availability (URL schema.org như "https://schema.org/OutOfStock", hoặc
    chuỗi trần "OutOfStock") sang in_stock. Trả None nếu thiếu/không nhận diện được — caller khi
    đó suy in_stock từ giá như quy ước cũ (KHÔNG coi None là hết hàng, tránh gắn cờ sai khi site
    dùng giá trị availability lạ hoặc không khai báo field này)."""
    if not availability_raw:
        return None
    val = str(availability_raw).rstrip("/").rsplit("/", 1)[-1].strip().lower()
    if val in _AVAILABILITY_OUT:
        return False
    if val in _AVAILABILITY_IN:
        return True
    return None


def clean_price(text: str) -> int | None:
    if not text:
        return None
    digits = re.sub(r"[^\d]", "", text)
    return int(digits) if digits else None


def _price_value_to_int(price_raw) -> int | None:

    if price_raw is None:
        return None
    try:
        return int(round(float(price_raw)))
    except (TypeError, ValueError):
        return clean_price(str(price_raw))


_FPTSHOP_PRICE_RE = re.compile(r"^[0-9]{1,3}(?:\.[0-9]{3}){1,3}\s*đ?$")


async def _fptshop_price_and_stock(page: Page) -> tuple[int | None, bool | None]:
    """Đọc giá + tín hiệu hết hàng riêng cho FPT Shop. LUÔN cố lấy giá kể cả khi hết hàng — trang
    không ẩn giá khi hết hàng, hỗ trợ cả Flash Sale / Online Title banner. Trả về (price, in_stock):
      - price: giá VND tìm được (kể cả khi hết hàng/flash sale), hoặc None nếu không tìm thấy.
      - in_stock: False nếu phát hiện banner/tín hiệu hết hàng trên trang; None nếu không có tín hiệu.
    """
    price: int | None = None
    try:
        selectors = [
            'span[style*="linear-gradient"]',
            '.l3-semibold',
            '.h3-semibold',
            '.pc\\:h4-bold',
            '[class*="text-2xl"][class*="font-semibold"]',
            '[class*="text-textOnWhitePrimary"]',
            '.b1-semibold',
            '.fpt-price',
            '.price-current'
        ]

        # 1. Tìm trong container giá sản phẩm chính / Flash sale trước
        containers = page.locator('.product-pricing, [class*="pricing-type"], [class*="product-pricing"]')
        if await containers.count() > 0:
            for c_idx in range(await containers.count()):
                c_box = containers.nth(c_idx)
                for sel in selectors:
                    loc = c_box.locator(sel)
                    for i in range(await loc.count()):
                        el = loc.nth(i)
                        cls = await el.get_attribute("class") or ""
                        if "line-through" in cls:
                            continue
                        txt = (await el.inner_text()).strip()
                        if "/tháng" in txt or "tháng" in txt:
                            continue
                        if _FPTSHOP_PRICE_RE.match(txt):
                            p = clean_price(txt)
                            if p and p > 100000:
                                price = p
                                break
                    if price:
                        break
                if price:
                    break

        # 2. Fallback tìm toàn trang nếu container không khớp
        if not price:
            for sel in selectors:
                loc = page.locator(sel)
                for i in range(await loc.count()):
                    el = loc.nth(i)
                    cls = await el.get_attribute("class") or ""
                    if "line-through" in cls:
                        continue
                    txt = (await el.inner_text()).strip()
                    if "/tháng" in txt or "tháng" in txt:
                        continue
                    if _FPTSHOP_PRICE_RE.match(txt):
                        p = clean_price(txt)
                        if p and p > 100000:
                            price = p
                            break
                if price:
                    break
    except Exception:
        pass

    in_stock: bool | None = None
    try:
        body_text = await page.locator("body").inner_text()
        if is_out_of_stock(body_text):
            in_stock = False
    except Exception:
        pass

    return price, in_stock


async def _phucanh_out_of_stock(page: Page) -> bool | None:

    try:
        loc = page.locator("#stock-list")
        if await loc.count() == 0:
            return None
        text = (await loc.first.inner_text()).strip()
        if not text:
            return None
        return is_out_of_stock(text)
    except Exception:
        return None


async def _hacom_out_of_stock(page: Page) -> bool | None:
    """Tín hiệu hết hàng riêng của HACOM (Hà Nội Computer):
    1. Thẻ/nút mua chứa 'ĐĂNG KÝ MUA' hoặc 'Nhận thông báo khi có hàng'
    2. Meta `product:price:amount` hoặc JSON-LD trả về 0.
    """
    try:
        oos = await page.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll('button, a, .btn, .product-buy, .pro-detail-btn'));
                const has_dk_btn = els.some(e => /đăng ký mua|nhận thông báo khi có hàng/i.test((e.textContent || '')));
                if (has_dk_btn) return true;
                
                const meta = document.querySelector('meta[property="product:price:amount"], meta[name="product:price:amount"]');
                if (meta) {
                    const content = meta.getAttribute('content');
                    if (content === '0' || content === '0.00') return true;
                }
                return false;
            }"""
        )
        return bool(oos)
    except Exception:
        return None


async def _ankhang_out_of_stock(page: Page) -> bool | None:
    """Tín hiệu hết hàng riêng cho An Khang Computer:
    1. Có nút '.now_cart' ('MUA NGAY') -> còn hàng (return False).
    2. Hoặc có '.btn-contact-shop' mà KHÔNG CÓ '.now_cart' -> hết hàng (return True).
    """
    try:
        oos = await page.evaluate(
            """() => {
                const hasBuyNow = !!document.querySelector('.now_cart, .add_cart, .btn-buy-now');
                if (hasBuyNow) return false;
                const hasContact = !!document.querySelector('.btn-contact-shop');
                const text = document.body.textContent || '';
                if (hasContact || /tạm hết hàng|hết hàng|ngừng kinh doanh/i.test(text)) return true;
                return false;
            }"""
        )
        return bool(oos)
    except Exception:
        return None


async def _laptopworld_out_of_stock(page: Page) -> bool | None:
    """Tín hiệu hết hàng riêng cho Laptop World:
    1. Nhãn 'Tình trạng: Hết hàng' / 'Tình trạng: Liên hệ' trong span.product-info b.red
    2. Ô giá chính .js-this-product có text 'Liên hệ' hoặc data-price = 0
    3. Toàn trang có chữ 'Hết hàng' trong khối thông tin sản phẩm
    """
    try:
        oos = await page.evaluate(
            """() => {
                const norm = (s) => (s || '').normalize('NFC').toLowerCase().trim();
                
                // 1. Kiểm tra nhãn tình trạng: <span class="product-info"> Tình trạng: <b class="red">Hết hàng / Liên hệ</b>
                const infoSpans = Array.from(document.querySelectorAll('.product-info, .list-top-dt p, .list-top-dt span'));
                for (const el of infoSpans) {
                    const txt = norm(el.textContent);
                    if (txt.includes('tình trạng')) {
                        if (txt.includes('hết hàng') || txt.includes('tạm hết hàng') || txt.includes('liên hệ')) {
                            return true;
                        }
                    }
                }

                // 2. Kiểm tra ô giá chính
                const priceEl = document.querySelector('.js-this-product');
                if (priceEl) {
                    const pText = norm(priceEl.textContent);
                    const dPrice = priceEl.getAttribute('data-price');
                    if (pText.includes('liên hệ') || pText.includes('hết hàng') || dPrice === '0') {
                        return true;
                    }
                }

                return false;
            }"""
        )
        return bool(oos)
    except Exception:
        return None


def extract_labeled_price(text: str) -> int | None:
    """Lấy giá ngay sau nhãn giá chính, không lấy giá sản phẩm gợi ý."""
    patterns = (
        r"giá\s+(?:mua\s+online|khuyến\s+mãi|bán|ưu\s+đãi)\s*:?\s*([\d.,]+)\s*(?:đ|vnđ|vnd)",
        r"(?:giá\s+hiện\s+tại|giá\s+sản\s+phẩm)\s*:?\s*([\d.,]+)\s*(?:đ|vnđ|vnd)",
        r"giá\s+tại\s+[^\n₫đ]{0,40}[\s\S]{0,20}?([\d.,]{7,})\s*(?:₫|đ|vnđ|vnd)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if not match:
            continue
        price = clean_price(match.group(1))
        if price and price > 1_000:
            return price
    return None



# ── Chặn giá vô lý trước khi ghi DB ───────────────────────────────────────────────────────────
# Giá cào được mà lệch quá xa giá các cửa hàng KHÁC của cùng SKU gần như chắc chắn là đọc nhầm số
# (voucher "Giảm ngay 1.000.000đ" trên GearVN, giá sản phẩm trên trang chủ khi link An Phát bị gỡ...).
# Phát hiện 2026-12 khi rà toàn bộ dữ liệu: các chênh lệch THẬT giữa các shop đều nằm trong 0,4x–2,5x.
PRICE_SANITY_LOW, PRICE_SANITY_HIGH = 0.2, 5.0
_REF_PRICES: dict[str, dict[str, float]] = {}  # sku -> {competitor: giá}


def load_reference_prices(client) -> None:
    """Nạp giá hiện tại (>0) của mọi cửa hàng từ latest_prices_cache để làm mốc so sánh."""
    _REF_PRICES.clear()
    start = 0
    while True:
        rows = (client.table("latest_prices_cache").select("sku,competitor,price")
                .gt("price", 0).range(start, start + 999).execute().data) or []
        for r in rows:
            _REF_PRICES.setdefault(r["sku"], {})[r["competitor"]] = float(r["price"])
        if len(rows) < 1000:
            break
        start += 1000


def price_is_implausible(sku: str, competitor: str, price: int) -> float | None:
    """Trả về giá mốc (trung vị các cửa hàng khác) nếu `price` lệch quá xa, ngược lại None."""
    # Áp dụng cả cho giá TNC: web TNC từng nhập sai (286.000.869đ cho màn 2,9 triệu, 3.290.000đ cho
    # laptop 33 triệu) — không ghi để dashboard không hiện số sai; dòng ⛔ trong log báo cần sửa web.
    if not price or price <= 0:
        return None
    others = sorted(v for c, v in _REF_PRICES.get(sku, {}).items() if c != competitor)
    # Với giá TNC cần ít nhất 2 đối thủ làm mốc: 1 đối thủ có thể chính nó đọc sai (GearVN 1.000.000đ).
    if not others or (competitor == "Thành Nhân" and len(others) < 2):
        return None
    n = len(others)
    ref = others[n // 2] if n % 2 else (others[n // 2 - 1] + others[n // 2]) / 2
    if price < ref * PRICE_SANITY_LOW or price > ref * PRICE_SANITY_HIGH:
        return ref
    return None


def _insert_checked(client, sku, competitor, price, in_stock=True, is_used=False) -> None:
    ref = price_is_implausible(sku, competitor, price)
    if ref is not None:
        print(f"  ⛔ {competitor} - {sku}: giá {price:,} lệch quá xa giá các shop khác (~{int(ref):,}) "
              f"→ coi là đọc nhầm, KHÔNG ghi")
        return
    insert_price(client, sku, competitor, price, in_stock, is_used)


def _redirected_to_home(orig_url: str, final_url: str | None) -> bool:
    """True khi link sản phẩm bị chuyển về TRANG CHỦ (sản phẩm đã gỡ).
    Ví dụ An Phát (2026-12): trang gỡ chuyển về anphatpc.com.vn/ và code đọc nhầm giá 25.999.000đ
    của một sản phẩm nổi bật trên trang chủ."""
    if not final_url:
        return False
    from urllib.parse import urlparse
    home = {"", "/", "/index.html", "/index.php"}
    return urlparse(final_url).path.rstrip("/") in {h.rstrip("/") for h in home} and         urlparse(orig_url).path.rstrip("/") not in {h.rstrip("/") for h in home}


async def extract_price_generic(page: Page, competitor: str) -> tuple[int | None, bool | None]:

    # 0. FPT Shop: chiến lược riêng, chạy TRƯỚC — xem docstring + comment ở _fptshop_price_and_stock().
    if competitor == "FPT Shop":
        price, in_stock = await _fptshop_price_and_stock(page)
        if price is not None:
            return price, in_stock
        # Không tìm được giá qua chiến lược riêng (trang đổi cấu trúc?) — rơi xuống các chiến
        # lược chung bên dưới như lưới an toàn, KHÔNG return ở đây.

    # 0a. Phúc Anh: kiểm tra khối showroom (#stock-list) TRƯỚC KHI đọc giá — xem docstring +
    # comment ở _phucanh_out_of_stock(). "Liên hệ <hotline>" thay cho showroom thật = hết hàng
    # thật, kể cả khi .p-price2 vẫn còn hiển thị một con số.
    if competitor == "Phúc Anh":
        try:
            oos = await _phucanh_out_of_stock(page)
            if oos:
                print(f"  [Phúc Anh] #stock-list không có showroom thật ('Liên hệ ...') → HẾT HÀNG")
                return 0, False
        except Exception:
            pass  # lỗi đọc khối tồn kho — tiếp tục các strategies bên dưới, không bỏ qua giá hợp lệ

    # 0b. An Phát PC: kiểm tra container kho theo vùng TRƯỚC KHI đọc giá.
    # Đồng bộ 100% với logic check_stock trong discover_anphat.py (Mode A):
    # Đếm số link showroom <a> trong #js-in-stock. Nếu render xong mà có 0 link → HẾT HÀNG.
    if competitor == "An Phát PC":
        try:
            # Poll tối đa ~4.5 giây (9 lần x 500ms) để chờ block showroom render (ở Mode B ta không muốn chờ quá lâu)
            prev_links = -2
            rendered = False
            for _ in range(9):
                # Chạy JS đếm số lượng link a[href] bên trong #js-in-stock
                n = await page.evaluate("""() => {
                    const ins = document.querySelector('#js-in-stock');
                    return ins ? ins.querySelectorAll('a[href]').length : -1;
                }""")
                if n != -1 and n == prev_links:
                    rendered = True
                    break
                prev_links = n
                await page.wait_for_timeout(500)
            
            if rendered and prev_links == 0:
                print(f"  [An Phát] #js-in-stock có 0 showroom → HẾT HÀNG")
                return 0, False
        except Exception as e:
            pass  # Nếu lỗi, tiếp tục strategies bên dưới để không bỏ qua giá trị hợp lệ

    # 0c. Hà Nội Computer (HACOM): kiểm tra nút mua TRƯỚC KHI đọc giá — xem docstring +
    # comment ở _hacom_out_of_stock(). Giá vẫn hiển thị bình thường khi hết hàng (khác Phúc
    # Anh/An Phát, nơi khối showroom/tồn kho biến mất), nên tín hiệu OOS chỉ đáng tin qua nút
    # mua, không thể suy từ ô giá như các competitor khác.
    if competitor == "Hà Nội Computer":
        try:
            oos = await _hacom_out_of_stock(page)
            if oos:
                print(f"  [Hà Nội Computer] Phát hiện nút 'ĐĂNG KÝ MUA/Nhận thông báo' → HẾT HÀNG")
                return 0, False
        except Exception:
            pass  # lỗi đọc nút mua — tiếp tục các strategies bên dưới, không bỏ qua giá hợp lệ

    # 0d. An Khang Computer: kiểm tra tình trạng "Liên hệ" / nút btn-contact-shop và lấy giá khuyến mại
    if competitor == "An Khang":
        try:
            oos = await _ankhang_out_of_stock(page)
            if oos:
                print(f"  [An Khang] Phát hiện 'Tình trạng: Liên hệ' / nút liên hệ → HẾT HÀNG")
                return 0, False
        except Exception:
            pass

        try:
            pro_el = page.locator(".pd-table-2021 .pro-price, .p-detail-right .pro-price, .pro-price").first
            if await pro_el.count() > 0 and await pro_el.is_visible():
                txt = await pro_el.inner_text()
                p = clean_price(txt)
                if p and p > 1000:
                    return p, True
        except Exception:
            pass

    # 0e. Laptop World: kiểm tra tình trạng "Hết hàng" / "Liên hệ" trong thông tin sản phẩm và ô giá
    if competitor == "Laptop World":
        try:
            oos = await _laptopworld_out_of_stock(page)
            if oos:
                print(f"  [Laptop World] Phát hiện 'Tình trạng: Hết hàng' / 'Liên hệ' → HẾT HÀNG")
                return 0, False
        except Exception:
            pass

    html = await page.content()
    availability_stock: bool | None = None

    try:
        scripts = await page.locator("script[type='application/ld+json']").all_inner_texts()
        for script_text in scripts:
            try:
                data = json.loads(script_text)
                for node in data if isinstance(data, list) else [data]:
                    if not isinstance(node, dict):
                        continue
                    if node.get("@type") == "Product" or "offers" in node:
                        offers = node.get("offers")
                        price_raw = None
                        offer_obj = None
                        if isinstance(offers, dict) and offers.get("price") is not None:
                            price_raw, offer_obj = offers["price"], offers
                        elif isinstance(offers, list) and len(offers) > 0:
                            price_raw, offer_obj = offers[0].get("price"), offers[0]
                        # Đọc availability CÙNG LÚC với price — cùng object, không tốn thêm truy
                        # vấn nào. Ghi lại NGAY CẢ KHI price_raw rỗng, phòng trường hợp node có
                        # availability nhưng lại thiếu price hợp lệ (hiếm, nhưng an toàn hơn).
                        if offer_obj is not None:
                            mapped = _availability_to_in_stock(offer_obj.get("availability"))
                            if mapped is not None:
                                availability_stock = mapped
                        if price_raw is not None:
                            p = _price_value_to_int(price_raw)
                            if p is not None:  # tin tuyệt đối — kể cả 0
                                return p, availability_stock
            except Exception:
                continue
    except Exception:
        pass

    # 2. Thử lấy từ meta tags (og:price, product:price)
    try:
        for meta_name in ["product:price:amount", "og:price:amount", "price"]:
            meta_el = page.locator(f"meta[property='{meta_name}'], meta[name='{meta_name}']")
            if await meta_el.count() > 0:
                content = await meta_el.first.get_attribute("content")
                # _price_value_to_int (không phải clean_price trần): content chuẩn Open Graph là
                # SỐ THẬP PHÂN ("20990000.00" nghĩa là 20990000, KHÔNG PHẢI 2099000000) — cùng lớp
                # bug "x10" đã sửa ở strategy 1 JSON-LD, xem _price_value_to_int().
                p = _price_value_to_int(content)
                if p and p > 1000:
                    return p, availability_stock
    except Exception:
        pass

    # 3. Lấy theo CSS Selector đặc thù của competitor (ô giá chính của TRANG SẢN PHẨM ĐANG XEM).
    selectors = SELECTORS.get(competitor, [".price-current", ".product-price", "[itemprop='price']"])
    for sel in selectors:
        try:
            locator = page.locator(sel)
            if await locator.count() > 0:
                # Lấy phần tử hiển thị đầu tiên
                for i in range(await locator.count()):
                    el = locator.nth(i)
                    if await el.is_visible():
                        # Ví dụ An Phát: <b class="js-pro-total-price" data-price="34990000">.
                        raw_price = await el.get_attribute("data-price")
                        p = clean_price(raw_price or "")
                        if p and p > 1000:
                            return p, availability_stock
                        txt = await el.inner_text()
                        p = clean_price(txt)
                        if p and p > 1000:
                            return p, availability_stock
                        # "Liên hệ"/hết hàng NGAY TRONG ô giá chính — tín hiệu THẬT, không phải
                        # "chưa tìm thấy". DỪNG NGAY, trả 0 kèm in_stock=False DỨT KHOÁT (quy ước
                        # price=0 -> in_stock=False dùng xuyên suốt hệ thống, xem stock_from_price()).
                        # KHÔNG rơi xuống strategy 4 (regex quét toàn trang) — nếu không sẽ vớ nhầm
                        # giá của SẢN PHẨM KHÁC hiển thị trên cùng trang (sản phẩm liên quan/tương
                        # tự/combo kèm theo).
                        if txt and is_out_of_stock(txt):
                            return 0, False
        except Exception:
            continue

    # 4. Thử tìm regex generic trên HTML — CHỈ còn chạy tới đây khi ô giá chính (strategy 3)
    # KHÔNG hề khớp/không đọc được gì (không phải trường hợp "Liên hệ" đã bắt ở trên). Nhiều site
    # đổi class giá nhưng vẫn giữ nhãn văn bản (HACOM/TNC/An Phát), hoặc dùng câu UI cố định thay
    # cho nhãn (TGDD/ĐMX: "Giá tại <Tỉnh/Thành>" — xem extract_labeled_price()).
    # Thử body đã render trước, rồi đến HTML thô từ SSR.
    try:
        price = extract_labeled_price(await page.locator("body").inner_text())
        if price:
            return price, availability_stock
    except Exception:
        pass

    price = extract_labeled_price(html)
    if price:
        return price, availability_stock

    match = re.search(r'property="product:price:amount"\s+content="(\d+)"', html)
    if match:
        return int(match.group(1)), availability_stock

    return None, availability_stock


def _price_wait_selector(competitor: str) -> str:
    """Selector CSS gộp (OR) để wait_for_selector — bất kỳ selector giá nào của competitor này
    xuất hiện là coi như khối giá đã render xong, không cần đợi mù theo thời gian cố định.

    FPT Shop: giữ nguyên selector cũ trong SELECTORS chỉ cho MỤC ĐÍCH CHỜ (khối giá gần như chắc
    chắn không khớp — xem ghi chú ở SELECTORS/_fptshop_price_and_stock()); do đó ta CHỜ THÊM class
    "text-textOnWhitePrimary" thật sự dùng để đọc giá, để không đợi timeout vô ích rồi mới đọc."""
    if competitor == "FPT Shop":
        return ", ".join(SELECTORS[competitor] + ['[class*="text-textOnWhitePrimary"]'])
    sels = SELECTORS.get(competitor, [".price-current", ".product-price", "[itemprop='price']"])
    return ", ".join(sels)


async def _wait_price_rendered(page: Page, competitor: str, timeout: int) -> None:
    """Chờ tới khi MỘT trong các selector giá của competitor XUẤT HIỆN TRONG DOM (state='attached'),
    thay vì chờ cố định hoặc chờ 'visible' (mặc định của wait_for_selector).

    QUAN TRỌNG: dùng state='attached', KHÔNG dùng mặc định 'visible'. 'visible' bắt Playwright tính
    xong toàn bộ layout/paint mới coi là sẵn sàng — trang An Phát có menu danh mục khổng lồ (hàng
    trăm link ẩn/hiện) nên layout rất nặng, trong khi giá đã nằm sẵn trong HTML TĨNH ngay từ đầu
    (server-rendered, không cần đợi JS). Chờ 'visible' ở đây chỉ tốn thời gian oan, không tăng độ
    chính xác — 'attached' (element tồn tại trong DOM) là đủ vì ta chỉ đọc text/data-attribute,
    không cần element hiển thị trên màn hình.

    LƯU Ý — TGDD: selector CSS trong SELECTORS chỉ là dự phòng (class bị băm, có thể không bao giờ
    khớp). Nếu selector không xuất hiện trong `timeout`, hàm này im lặng bỏ qua (không raise) —
    extract_price_generic() vẫn tìm được giá qua regex "Giá tại ..." ở strategy 4 vì giá TGDD là
    SSR (đã nằm sẵn trong HTML ngay khi tải trang, không phụ thuộc việc chờ selector này).
    """
    try:
        await page.wait_for_selector(_price_wait_selector(competitor), timeout=timeout, state="attached")
    except Exception:
        # Selector không xuất hiện trong thời gian chờ — có thể trang thật sự không có khối giá đó
        # (competitor đổi cấu trúc) hoặc JSON-LD/meta mới là nguồn giá (không cần selector CSS).
        # Không raise ở đây: để extract_price_generic tự thử các chiến lược dự phòng khác.
        pass


# Các competitor "nặng" (tracker/JS chạy lâu, hoặc dễ bị dồn tải khi nhiều worker cào song song)
# cần thêm thời gian chờ render + thêm lượt đọc lại so với mặc định. Xem ghi chú ở scrape_source().
#
# "Thành Nhân" ĐƯỢC THÊM VÀO ĐÂY (2026-08, cùng đợt sửa với PER_COMPETITOR_CONCURRENCY ở trên):
# đã xác nhận các trang bị fail "Không tìm thấy giá trên trang" hàng loạt (SKU Lexar dài đuôi) VẪN
# CÓ offers.price hợp lệ trong JSON-LD — tức đây không phải lỗi thiếu giá thật, mà nhiều khả năng
# là JSON-LD/DOM chưa kịp render xong lúc page.content() được gọi. Trang sản phẩm TNC rất nặng
# (mega-menu khổng lồ + hàng trăm sản phẩm "Hot Deal" chèn cuối trang) nên cần nhiều thời gian hơn
# mức mặc định (10s + 1 lần đọc lại) để chắc chắn JSON-LD đã attach vào DOM, đặc biệt khi bị dồn
# tải bởi nhiều tab chạy song song trên cùng runner CI.
SLOW_COMPETITORS = {"An Phát PC", "Thành Nhân"}


def _record_failure(
    failures: list[dict], competitor: str, sku: str, url: str | None, reason: str
) -> None:
    """Ghi lại MỘT link cào lỗi (để tổng hợp thành báo cáo cuối lượt chạy / job CI).
    `reason` nên ngắn gọn, một dòng — sẽ bị làm sạch tab/newline trước khi ghi ra file TSV."""
    failures.append(
        {"competitor": competitor, "sku": sku, "url": url or "", "reason": reason}
    )


_BLOCKED_REASON = re.compile(r"NGHI BOT-BLOCK|bị chặn bot|HTTP (?:403|429)\b")


class BlockGuard:
    """Đếm số link liên tiếp bị chặn của từng shop; đủ BLOCK_STOP_AFTER thì ngưng shop đó."""

    def __init__(self, limit: int = BLOCK_STOP_AFTER):
        self.limit = limit
        self.streak: dict[str, int] = {}
        self.stopped: set[str] = set()
        self._shown: set[str] = set()

    def record(self, competitor: str, success: bool, reason: str = "") -> bool:
        """Ghi nhận kết quả một link. True đúng một lần, lúc shop vừa bị ngưng."""
        if success or not _BLOCKED_REASON.search(reason):
            self.streak[competitor] = 0
            return False
        self.streak[competitor] = self.streak.get(competitor, 0) + 1
        if self.streak[competitor] >= self.limit and competitor not in self.stopped:
            self.stopped.add(competitor)
            return True
        return False

    def show_page(self, competitor: str, html: str, headers=None) -> None:
        """In nội dung trang chặn một lần cho mỗi shop, để biết họ chặn kiểu gì."""
        if competitor in self._shown:
            return
        self._shown.add(competitor)
        text = re.sub(r"(?is)<(script|style)\b.*?</\1>|<[^>]+>", " ", html or "")
        text = re.sub(r"\s+", " ", text).strip()
        info = {k: headers[k] for k in ("server", "cf-mitigated", "retry-after") if headers and k in headers}
        print(f"  🔎 Trang {competitor} trả về khi bị chặn {info or ''}: {text[:300]!r}")


_BLOCK_GUARD = BlockGuard()


class _Pacer:
    """Giãn cách các lượt mở trang của một shop theo CRAWL_DELAY_S, chung cho mọi worker."""

    def __init__(self):
        self._next: dict[str, float] = {}

    async def wait(self, competitor: str) -> None:
        delay = CRAWL_DELAY_S.get(competitor)
        if not delay:
            return
        now = asyncio.get_running_loop().time()
        at = max(now, self._next.get(competitor, 0.0))
        self._next[competitor] = at + delay
        if at > now:
            await asyncio.sleep(at - now)


def _oldest_first(client, sources: list[dict]) -> list[dict]:
    """Với shop có MAX_LINKS_PER_RUN: chỉ giữ các link lâu chưa có giá mới nhất."""
    out = [s for s in sources if s["competitor"] not in MAX_LINKS_PER_RUN]
    for name in sorted({s["competitor"] for s in sources} & set(MAX_LINKS_PER_RUN)):
        mine = [s for s in sources if s["competitor"] == name]
        seen: dict[str, str] = {}
        start = 0
        while True:
            rows = (client.table("latest_prices_cache").select("sku,scraped_at").eq("competitor", name)
                    .order("sku").range(start, start + 999).execute().data) or []
            seen.update((r["sku"], r["scraped_at"]) for r in rows)
            if len(rows) < 1000:
                break
            start += 1000
        mine.sort(key=lambda s: seen.get(s["product_sku"], ""))  # chưa có giá -> làm trước
        out += mine[:MAX_LINKS_PER_RUN[name]]
        print(f"{name}: làm mới {min(len(mine), MAX_LINKS_PER_RUN[name])}/{len(mine)} link cũ nhất trong lượt này")
    return out


# ──────────────────────────────────────────────────────────────────────────────
# Adapter httpx riêng cho các site bị Cloudflare Turnstile chặn Playwright
# (ví dụ: Wifi.com.vn) — dùng Googlebot UA để bypass, không cần browser
# ──────────────────────────────────────────────────────────────────────────────
_GOOGLEBOT_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
_HTTPX_COMPETITORS = {"Wifi.com.vn"}  # Các site dùng httpx thay Playwright

# Site có JSON-LD schema.org đầy đủ trong HTML trang sản phẩm (giá + còn hàng từng biến thể) — đọc
# bằng httpx, không cần trình duyệt. Xgear: Magento từ 12/2026 (trước đó là Haravan, đọc <url>.json).
_JSONLD_COMPETITORS = {"Xgear"}
_BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


async def _scrape_jsonld_source(
    competitor: str, sku: str, url: str, client,
    dry_run: bool, failures: list[dict] | None,
    results: dict | None = None,
) -> bool:
    import httpx
    from .discover_xgear import pick_price, variants_from_html

    try:
        async with httpx.AsyncClient(headers={"User-Agent": _BROWSER_UA}, timeout=20,
                                     follow_redirects=True) as hclient:
            resp = await hclient.get(url)
        if resp.status_code != 200:
            reason = f"HTTP {resp.status_code}" + (" (sản phẩm đã gỡ?)" if resp.status_code == 404 else "")
            if resp.status_code in (403, 429):
                _BLOCK_GUARD.show_page(competitor, resp.text, resp.headers)
            print(f"  ❌ {competitor} - {sku}: {reason} ({url})")
            if failures is not None:
                _record_failure(failures, competitor, sku, url, reason)
            return False
        variants = variants_from_html(resp.text)
        if variants is None:
            reason = "Trang không có dữ liệu sản phẩm (JSON-LD)"
            print(f"  ❌ {competitor} - {sku}: {reason} ({url})")
            if failures is not None:
                _record_failure(failures, competitor, sku, url, reason)
            return False
        price, in_stock = pick_price(variants)
        if price is None:  # mọi biến thể giá 0 = liên hệ
            price, in_stock = 0, False
        flag = "" if in_stock else "  [Liên hệ/hết hàng]"
        print(f"  ✅ {competitor} - {sku}: {price:,} VND{flag}")
        if results is not None:
            results["last_price"] = price
        if not dry_run:
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, _insert_checked, client, sku, competitor, price, in_stock, False)
        return True
    except Exception as e:
        msg = str(e).splitlines()[0][:80] if str(e) else type(e).__name__
        print(f"  ❌ {competitor} - {sku}: Lỗi đọc trang [{msg}]")
        if failures is not None:
            _record_failure(failures, competitor, sku, url, f"[jsonld] {msg}")
        return False

_PRICE_PATTERN = re.compile(r"\d{1,3}(?:[.,]\d{3})+")


def _extract_price_from_text(text: str | None) -> int | None:
    """Extract giá VND từ chuỗi text (ví dụ '2.530.000 đ' → 2530000).
    Lấy số đầu tiên có dạng N.NNN hoặc N,NNN (ít nhất 6 chữ số để loại giá giả).
    """
    if not text:
        return None
    m = _PRICE_PATTERN.search(text)
    if not m:
        return None
    raw = re.sub(r"[.,]", "", m.group())
    val = int(raw)
    return val if val >= MIN_VALID_PRICE else None


async def _scrape_httpx_source(
    competitor: str, sku: str, url: str, client,
    dry_run: bool, failures: list[dict] | None,
    results: dict | None = None,
) -> bool:
    """Cào giá bằng httpx + BeautifulSoup (không dùng Playwright).
    Dùng cho các site Cloudflare Turnstile chặn Playwright nhưng cho Googlebot UA qua.
    """
    import httpx
    from bs4 import BeautifulSoup

    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": _GOOGLEBOT_UA},
            timeout=15,
            follow_redirects=True,
        ) as hclient:
            resp = await hclient.get(url)

        if resp.status_code != 200:
            reason = f"HTTP {resp.status_code}"
            print(f"  ❌ {competitor} - {sku}: {reason} ({url})")
            if failures is not None:
                _record_failure(failures, competitor, sku, url, reason)
            return False

        html = resp.text
        # Check challenge page của Cloudflare — KHÔNG dùng _looks_blocked vì regex đó
        # có "cloudflare" sẽ match nhầm các script GTM/analytics hợp lệ trong html.
        # Chỉ check: html quá nhỏ (< 5KB) hoặc có dấu hiệu challenge page rõ ràng.
        is_challenge = (
            len(html) < 5000 or
            bool(re.search(r"just a moment|checking your browser|verify you are human|turnstile", html[:3000], re.IGNORECASE))
        )
        if is_challenge:
            reason = f"Trang bị chặn bot/challenge (html={len(html)} ký tự)"
            print(f"  🔁 {competitor} - {sku}: {reason} ({url})")
            if failures is not None:
                _record_failure(failures, competitor, sku, url, reason)
            return False

        soup = BeautifulSoup(html, "html.parser")

        # Lấy giá — thử từng selector theo thứ tự ưu tiên
        selectors_for = SELECTORS.get(competitor, [])
        price_text = None
        for sel in selectors_for:
            el = soup.select_one(sel)
            if el:
                price_text = el.get_text(strip=True)
                if _extract_price_from_text(price_text) is not None:
                    break

        price = _extract_price_from_text(price_text)

        # Kiểm tra discontinued
        body_text = soup.get_text(" ", strip=True)
        title_tag = soup.find("title")
        title = title_tag.get_text(strip=True) if title_tag else ""
        is_discontinued = bool(
            re.search(DISCONTINUED_PATTERN, title, re.IGNORECASE) or
            re.search(DISCONTINUED_PATTERN, body_text, re.IGNORECASE)
        )
        if is_discontinued:
            print(f"  [DISCONTINUED] {competitor} - {sku}: đối thủ ngừng kinh doanh, tắt source")
            if not dry_run:
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, deactivate_source, client, sku, competitor)
                await loop.run_in_executor(None, _insert_checked, client, sku, competitor, 0, False, False)
            return True

        in_stock = price is not None and price > 0
        if price is not None:
            flag = "" if in_stock else "  [Liên hệ/hết hàng]"
            print(f"  ✅ {competitor} - {sku}: {price:,} VND{flag}")
            if results is not None:
                results["last_price"] = price
            if not dry_run:
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, _insert_checked, client, sku, competitor, price, in_stock, False)
            return True
        else:
            reason = f"Không tìm thấy giá trên trang (html={len(html)} ký tự)"
            print(f"  ❌ {competitor} - {sku}: {reason} ({url})")
            if failures is not None:
                _record_failure(failures, competitor, sku, url, reason)
            return False

    except Exception as e:
        msg = str(e).splitlines()[0][:80]
        print(f"  ❌ {competitor} - {sku}: Lỗi httpx [{msg}]")
        if failures is not None:
            _record_failure(failures, competitor, sku, url, f"[httpx] {msg}")
        return False


async def scrape_source(
    context, source: dict, dry_run: bool, client, proxy: dict | None = None,
    failures: list[dict] | None = None,
    results: dict | None = None,
) -> bool:
    """Trả về True nếu lấy được giá. `proxy` (nếu có) là proxy hiện tại của `context`, dùng để
    biết nên mark_dead khi lỗi là lỗi PROXY (xem is_proxy_error) chứ không phải lỗi trang đích.
    `failures` (nếu có) là danh sách dùng chung để gom lại các link cào lỗi trong lượt chạy."""
    competitor = source["competitor"]
    url = source["url"]
    sku = source["product_sku"]
    
    if not url or url == "#" or "javascript" in url:
        print(f"  ! Skip {competitor} - {sku}: URL không hợp lệ ({url})")
        if failures is not None:
            _record_failure(failures, competitor, sku, url, "URL không hợp lệ")
        return False

    # Site có JSON-LD trong HTML — đọc thẳng, không cần trình duyệt
    if competitor in _JSONLD_COMPETITORS:
        return await _scrape_jsonld_source(
            competitor, sku, url, client, dry_run, failures, results
        )

    # Các site Cloudflare Turnstile — dùng httpx + Googlebot UA thay vì Playwright
    if competitor in _HTTPX_COMPETITORS:
        return await _scrape_httpx_source(
            competitor, sku, url, client, dry_run, failures, results
        )

    page = await context.new_page()
    # Chặn tài nguyên không cần thiết để tăng tốc
    await page.route("**/*", lambda route: route.abort() if route.request.resource_type in {"image", "media", "font"} else route.fallback())

    try:
        if competitor == "Phúc Anh":
            # Phúc Anh áp dụng Cloudflare Rate Limiting nghiêm ngặt.
            # Nghỉ 1.5s - 2.5s giữa các request để không kích hoạt HTTP 429 Access Denied.
            await asyncio.sleep(random.uniform(1.5, 2.5))

        print(f"  → Đang cào {competitor} - {sku}...")
        # Navigate với timeout riêng cho site cần proxy VN — 15s thay vì 30s mặc định. Khi một
        # proxy đã chết/treo (không commit được response), mỗi request qua nó chắc chắn ăn đủ
        # timeout rồi mới fail; rút ngắn timeout không đổi kết quả (vẫn fail) nhưng giảm ~50% thời
        # gian lãng phí trước khi worker rảnh ra để dùng proxy khác (xem GOTO_TIMEOUT_MS ở đầu file).
        goto_timeout = GOTO_TIMEOUT_MS["proxy"] if proxy is not None else GOTO_TIMEOUT_MS["default"]
        resp = await page.goto(url, wait_until="commit", timeout=goto_timeout)

        # Kiểm tra nếu bị Cloudflare 429 / Access Denied
        title = await page.title()
        if (resp and resp.status == 429) or "access denied" in title.lower() or "cloudflare" in title.lower():
            print(f"  ⚠️  [Phúc Anh/Cloudflare] Bị 429 Rate-Limit, nghỉ 3.5s và thử lại {sku}...")
            await asyncio.sleep(3.5)
            resp = await page.goto(url, wait_until="commit", timeout=goto_timeout)
            title = await page.title()

        # Chờ ĐÚNG theo tín hiệu khối giá đã render (không phải chờ cố định) — xem _wait_price_rendered.
        # Site "nặng" (SLOW_COMPETITORS) được cấp thêm thời gian: khi CI chạy nhiều tab song song, các
        # site có tracker nặng/dễ bị dồn tải cần lâu hơn để JS render xong giá so với chạy đơn lẻ
        # trên máy local.
        is_slow = competitor in SLOW_COMPETITORS
        await _wait_price_rendered(page, competitor, timeout=20000 if is_slow else 10000)
        
        title = await page.title()
        # Kiểm tra thêm thẻ h1 vì nhiều site (Hacom, CellphoneS...) ghi rõ
        # "(Tray)", "(Chính hãng không vỏ hộp)"... trong h1 nhưng KHÔNG đưa
        # vào <title> của trang — chỉ dùng page.title() sẽ bỏ sót các trường hợp này.
        h1_text = ""
        try:
            h1_el = page.locator("h1").first
            if await h1_el.count() > 0:
                h1_text = (await h1_el.inner_text(timeout=2000)).strip()
        except Exception:
            pass

        # Kiểm tra ngừng kinh doanh sản phẩm (đối thủ hoặc TNC)
        body_text = ""
        try:
            body_text = await page.locator("body").inner_text()
        except Exception:
            pass

        # Link bị chuyển về trang chủ = sản phẩm đã gỡ: tắt link, KHÔNG đọc giá (giá trên trang chủ
        # là của sản phẩm khác).
        if _redirected_to_home(url, page.url):
            print(f"  [REMOVED] {competitor} - {sku}: link chuyển về trang chủ, tắt source link này")
            if not dry_run:
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, deactivate_source, client, sku, competitor)
            if failures is not None:
                _record_failure(failures, competitor, sku, url, "Link chuyển về trang chủ (sản phẩm đã gỡ)")
            return False

        discontinued_pattern = DISCONTINUED_PATTERN

        # QUAN TRỌNG — TNC: chỉ kiểm tra phần tử .new-price để phát hiện "Ngừng Kinh Doanh",
        # KHÔNG dùng body_text. Lý do: các trang TNC chứa khu vực "Sản phẩm liên quan / Hot Deal"
        # ở cuối trang — khu vực này CÓ THỂ chứa "Ngừng Kinh Doanh" của sản phẩm KHÁC, không phải
        # sản phẩm đang xem. Nếu dùng body_text sẽ dẫn đến false positive: deactivate nhầm sản phẩm
        # đang bán bình thường vì một sản phẩm liên quan đã ngừng.
        if competitor == "Thành Nhân":
            price_zone_text = ""
            try:
                price_el = page.locator(".new-price")
                if await price_el.count() > 0:
                    price_zone_text = (await price_el.first.inner_text()).strip()
            except Exception:
                pass
            is_discontinued = (
                re.search(discontinued_pattern, title, re.IGNORECASE) is not None or
                re.search(discontinued_pattern, h1_text, re.IGNORECASE) is not None or
                re.search(discontinued_pattern, price_zone_text, re.IGNORECASE) is not None
            )
        else:
            is_discontinued = (
                re.search(discontinued_pattern, title, re.IGNORECASE) is not None or
                re.search(discontinued_pattern, h1_text, re.IGNORECASE) is not None or
                re.search(discontinued_pattern, body_text, re.IGNORECASE) is not None
            )

        if is_discontinued:
            if competitor == "Thành Nhân":
                print(f"  [DISCONTINUED] Thành Nhân - {sku}: ngừng kinh doanh, tắt toàn bộ sources của SKU này")
                if not dry_run:
                    loop = asyncio.get_event_loop()
                    await loop.run_in_executor(None, deactivate_all_sources, client, sku)
                if failures is not None:
                    _record_failure(failures, competitor, sku, url, "TNC ngừng kinh doanh sản phẩm này")
                return False
            else:
                print(f"  [DISCONTINUED] {competitor} - {sku}: đối thủ ngừng kinh doanh, tự động tắt source link này")
                if not dry_run:
                    loop = asyncio.get_event_loop()
                    await loop.run_in_executor(None, deactivate_source, client, sku, competitor)
                    # Ghi nhận giá = 0, in_stock = False vào DB
                    await loop.run_in_executor(None, _insert_checked, client, sku, competitor, 0, False, False)
                return True

        is_used = is_old_listing_name(title) or is_old_listing_name(h1_text)
        if is_used:
            detected_in = "title" if is_old_listing_name(title) else "h1"
            label = title[:80] if is_old_listing_name(title) else h1_text[:80]
            print(f"  [USED] {competitor} - {sku}: phát hiện hàng cũ/demo ({detected_in}: {label})")
        if not dry_run:
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, update_source_used, client, sku, competitor, is_used)

        price, availability_stock = await extract_price_generic(page, competitor)

        extra_reads = 3 if is_slow else 1
        for _ in range(extra_reads):
            if price is not None:
                break
            await page.wait_for_timeout(1500 if is_slow else 1200)
            price, availability_stock = await extract_price_generic(page, competitor)

        if price is None:
            try:
                stale_html = await page.content()
            except Exception:
                stale_html = ""
            if _looks_blocked(stale_html):
                print(
                    f"  🔁 {competitor} - {sku}: nghi trang bị chặn bot/chưa tải xong "
                    f"(html={len(stale_html)} ký tự) — thử lại với chờ lâu hơn..."
                )
                if competitor == "Phúc Anh":
                    await asyncio.sleep(4.0)
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=25000)
                except Exception:
                    pass  # timeout domcontentloaded vẫn có thể đã tải được phần lớn nội dung
                await page.wait_for_timeout(3000)
                price, availability_stock = await extract_price_generic(page, competitor)

        if price is not None:
            if 0 < price < MIN_VALID_PRICE:
                print(
                    f"  ⚠️  {competitor} - {sku}: giá {price:,} VND < {MIN_VALID_PRICE}đ "
                    f"— coi là dữ liệu rác, ghi nhận HẾT HÀNG thay vì giá này"
                )
                price = 0
                availability_stock = False
            if proxy is not None:
                get_pool().mark_ok(proxy)  # xoá bộ đếm lỗi liên tiếp của proxy này
            in_stock = False if (price is None or price <= 0) else (availability_stock if availability_stock is not None else True)
            flag = "" if in_stock else "  [Liên hệ/hết hàng — không ghi nhầm giá SP khác]"
            print(f"  ✅ {competitor} - {sku}: {price:,} VND{flag}")
            if results is not None:
                results["last_price"] = price
            if not dry_run:
                # Ghi giá vào DB
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, _insert_checked, client, sku, competitor, price, in_stock, is_used)
            return True
        else:
            try:
                html_len = len(await page.content())
            except Exception:
                html_len = -1
            suspect_block = html_len == -1 or html_len < MIN_HTML_LEN_SUSPECT_BLOCK
            if suspect_block and html_len > 0:
                _BLOCK_GUARD.show_page(competitor, await page.content())
            tag = "[NGHI BOT-BLOCK] " if suspect_block else ""
            print(
                f"  ❌ {competitor} - {sku}: {tag}Không tìm thấy giá trên trang "
                f"(html={html_len} ký tự) ({url})"
            )
            if failures is not None:
                _record_failure(
                    failures, competitor, sku, url,
                    f"{tag}Không tìm thấy giá trên trang (html={html_len} ký tự)",
                )
            return False
            
    except Exception as e:
        msg = str(e).splitlines()[0][:80]
        # Phân biệt rõ lỗi HẠ TẦNG (proxy/tunnel/mạng) với lỗi PARSE (trang đổi cấu trúc) — trước
        # đây cả hai đều in chung một dòng "Lỗi cào" nên rất khó nhận ra hàng loạt lỗi chỉ vì proxy
        # sập, chứ không phải vì URL/selector có vấn đề.
        infra = any(tag in msg for tag in (
            "ERR_TUNNEL_CONNECTION_FAILED", "ERR_PROXY_CONNECTION_FAILED",
            "ERR_CONNECTION_REFUSED", "ERR_CONNECTION_RESET", "ERR_NAME_NOT_RESOLVED",
            "ERR_TIMED_OUT", "Timeout", "net::ERR_",
        ))
        label = "HẠ TẦNG/MẠNG" if infra else "PARSE"
        print(f"  ❌ {competitor} - {sku}: Lỗi cào [{label}] ({msg})")
        if failures is not None:
            _record_failure(failures, competitor, sku, url, f"[{label}] {msg}")
        # Lỗi PROXY thật (hết hạn/sập) -> đánh dấu chết trong pool. worker() sẽ phát hiện qua
        # pool.current() đổi khác context["proxy_obj"] hiện tại và tự REBUILD context proxy mới
        # cho các source proxy TIẾP THEO trong hàng đợi — không cần dừng cả job để đổi tay.
        if proxy is not None and is_proxy_error(msg):
            get_pool().mark_dead(proxy)
            # Tự động thử lại với proxy mới nếu lỗi là do proxy chết
            # (caller worker() sẽ phát hiện proxy_obj đổi và rebuild context cho SOURCE TIẾP THEO;
            #  ở đây ta retry NGAY TRONG source này để không mất dữ liệu chỉ vì proxy sập)
            next_proxy = get_pool().current()
            if next_proxy and next_proxy != proxy:
                print(f"  🔄 {competitor} - {sku}: Proxy {proxy['server']} lỗi, thử lại với {next_proxy['server']}...")
                try:
                    from .proxy_pool import get_pool as _gp
                    # Mở page mới qua proxy mới trực tiếp — không cần context đầy đủ
                    retry_page = await context.browser.new_context(
                        user_agent=USER_AGENT,
                        viewport={"width": 1280, "height": 800},
                        proxy=next_proxy,
                    )
                    retry_pg = await retry_page.new_page()
                    await retry_pg.route("**/*", lambda route: route.abort() if route.request.resource_type in {"image", "media", "font"} else route.continue_())
                    await retry_pg.goto(url, wait_until="commit", timeout=GOTO_TIMEOUT_MS["proxy"])
                    await _wait_price_rendered(retry_pg, competitor, timeout=15000)
                    retry_price, retry_stock = await extract_price_generic(retry_pg, competitor)
                    retry_title = await retry_pg.title()
                    retry_h1 = ""
                    try:
                        retry_h1_el = retry_pg.locator("h1").first
                        if await retry_h1_el.count() > 0:
                            retry_h1 = (await retry_h1_el.inner_text(timeout=2000)).strip()
                    except Exception:
                        pass

                    # Kiểm tra ngừng kinh doanh ở phần retry
                    retry_body = ""
                    try:
                        retry_body = await retry_pg.locator("body").inner_text()
                    except Exception:
                        pass

                    is_discontinued_retry = (
                        re.search(discontinued_pattern, retry_title, re.IGNORECASE) is not None or
                        re.search(discontinued_pattern, retry_h1, re.IGNORECASE) is not None or
                        re.search(discontinued_pattern, retry_body, re.IGNORECASE) is not None
                    )

                    if is_discontinued_retry:
                        if competitor == "Thành Nhân":
                            print(f"  [DISCONTINUED] Thành Nhân - {sku}: ngừng kinh doanh, tắt toàn bộ sources của SKU này (retry)")
                            if not dry_run:
                                loop = asyncio.get_event_loop()
                                await loop.run_in_executor(None, deactivate_all_sources, client, sku)
                            if failures is not None:
                                _record_failure(failures, competitor, sku, url, "TNC ngừng kinh doanh sản phẩm này (retry)")
                            await retry_pg.close()
                            await retry_page.close()
                            return False
                        else:
                            print(f"  [DISCONTINUED] {competitor} - {sku}: đối thủ ngừng kinh doanh, tự động tắt source link này (retry)")
                            if not dry_run:
                                loop = asyncio.get_event_loop()
                                await loop.run_in_executor(None, deactivate_source, client, sku, competitor)
                                await loop.run_in_executor(None, _insert_checked, client, sku, competitor, 0, False, False)
                            await retry_pg.close()
                            await retry_page.close()
                            return True

                    await retry_pg.close()
                    await retry_page.close()
                    if retry_price is not None:
                        get_pool().mark_ok(next_proxy)
                        in_stock_retry = False if (retry_price is None or retry_price <= 0) else (retry_stock if retry_stock is not None else True)
                        is_used_retry = is_old_listing_name(retry_title) or is_old_listing_name(retry_h1)
                        if is_used_retry:
                            print(f"  [USED] {competitor} - {sku}: phát hiện hàng cũ/demo (retry) ({retry_title[:80]})")
                        print(f"  ✅ {competitor} - {sku}: {retry_price:,} VND (retry thành công via {next_proxy['server']})")
                        if results is not None:
                            results["last_price"] = retry_price
                        if not dry_run:
                            loop = asyncio.get_event_loop()
                            await loop.run_in_executor(None, update_source_used, client, sku, competitor, is_used_retry)
                            await loop.run_in_executor(None, _insert_checked, client, sku, competitor, retry_price, in_stock_retry, is_used_retry)
                        return True
                except Exception as retry_err:
                    retry_msg = str(retry_err).splitlines()[0][:80]
                    print(f"  ❌ {competitor} - {sku}: Retry cũng thất bại ({retry_msg})")
                    if is_proxy_error(retry_msg):
                        get_pool().mark_dead(next_proxy)
        return False
    finally:
        await page.close()

CHROMIUM_STEALTH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-infobars",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-extensions",
]

STEALTH_INIT_SCRIPT = """
// 1. Mask navigator.webdriver
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });

// 2. Emulate Chrome runtime
if (!window.chrome) {
    window.chrome = { runtime: {}, loadTimes: function() {}, csi: function() {}, app: {} };
}

// 3. Emulate languages & permissions
Object.defineProperty(navigator, 'languages', { get: () => ['vi-VN', 'vi', 'en-US', 'en'] });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
"""

async def _build_proxy_context(browser, proxy: dict | None):
    """Tạo context mới với ngụy trang chống chặn (Stealth Evasion) & Proxy."""
    kwargs = {
        "user_agent": USER_AGENT,
        "viewport": {"width": 1280, "height": 800},
        "locale": "vi-VN",
        "timezone_id": "Asia/Ho_Chi_Minh",
        "extra_http_headers": {
            "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
            "Sec-Ch-Ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"Windows"',
        }
    }
    if proxy:
        kwargs["proxy"] = proxy
    ctx = await browser.new_context(**kwargs)
    await ctx.add_init_script(STEALTH_INIT_SCRIPT)
    return ctx


_PACER = _Pacer()


async def worker(queue, browser, contexts: dict, dry_run, client, results):
    """contexts = {"direct": <context>, "proxy": <context|None>, "proxy_obj": <dict|None>}.
    Mỗi source được định tuyến tới context đúng theo PROXY_COMPETITORS — KHÔNG ép mọi site qua
    cùng một context proxy.

    Trước MỖI source cần proxy, worker kiểm tra pool.current() có còn KHỚP với proxy đang gắn
    trong contexts["proxy_obj"] không. Nếu một worker khác vừa mark_dead() proxy đó (do lỗi ở
    source trước), current() trả về proxy KHÁC — worker này tự đóng context cũ, mở context mới
    với proxy còn sống, rồi mới cào tiếp. Nhờ vậy một proxy hết hạn GIỮA lượt chạy không làm chết
    toàn bộ các source Phong Vũ/FPT Shop/TGĐĐ/CellphoneS còn lại trong hàng đợi.
    """
    while True:
        source = await queue.get()
        if source is None:
            queue.task_done()
            break
        competitor = source["competitor"]
        if competitor in _BLOCK_GUARD.stopped:
            _record_failure(results["failures"], competitor, source["product_sku"], source.get("url"),
                            "[DỪNG] shop đang chặn, bỏ qua các link còn lại")
            results["failed"] += 1
            results["by_competitor"][competitor]["failed"] += 1
            queue.task_done()
            continue
        await _PACER.wait(competitor)
        # task_done() LUÔN được gọi (finally), kể cả khi một source ném lỗi bất ngờ hoặc quá giờ.
        # Trước đây một lỗi văng ra ngoài try của scrape_source (vd context.new_page() trên context
        # proxy vừa bị worker khác đóng) làm worker chết mà không task_done(), queue.join() chờ mãi
        # và job đứng tới giới hạn 6 giờ của GitHub (FPT Shop 15/11, 22/11, 24/11).
        try:
            if source["competitor"] in PROXY_COMPETITORS and contexts.get("relay") is None:
                await _wait_for_usable_proxy()  # chờ ngoài giới hạn giờ của từng link
            success = await asyncio.wait_for(
                _process_source(source, browser, contexts, dry_run, client, results),
                timeout=SOURCE_TIMEOUT_S,
            )
            if success is None:
                continue  # đã tự ghi nhận (bỏ qua vì hết proxy)
        except asyncio.TimeoutError:
            success = False
            _record_failure(results["failures"], source["competitor"], source["product_sku"],
                            source.get("url"), f"[QUÁ GIỜ] quá {SOURCE_TIMEOUT_S}s cho một link")
            print(f"  ⏱️  {source['competitor']} - {source['product_sku']}: quá {SOURCE_TIMEOUT_S}s, bỏ qua")
        except Exception as e:
            success = False
            msg = str(e).splitlines()[0][:80] if str(e) else type(e).__name__
            _record_failure(results["failures"], source["competitor"], source["product_sku"],
                            source.get("url"), f"[LỖI NỘI BỘ] {msg}")
            print(f"  ❌ {source['competitor']} - {source['product_sku']}: lỗi nội bộ ({msg})")
        finally:
            queue.task_done()
        results["success" if success else "failed"] += 1
        results["by_competitor"][competitor]["success" if success else "failed"] += 1
        reason = "" if success else next(
            (f["reason"] for f in reversed(results["failures"])
             if f["competitor"] == competitor and f["sku"] == source["product_sku"]), "")
        if _BLOCK_GUARD.record(competitor, bool(success), reason):
            print(f"::error::{competitor}: {BLOCK_STOP_AFTER} link liên tiếp bị chặn — ngưng shop này trong lượt chạy")


# Trần thời gian cho MỘT link (gồm chờ render, đọc lại, thử lại qua proxy khác). Đường dài nhất
# bình thường ~100s (site chậm + retry proxy); quá mức này gần như chắc chắn là treo.
SOURCE_TIMEOUT_S = int(os.getenv("SYNC_SOURCE_TIMEOUT_S", "180"))


async def _wait_for_usable_proxy() -> None:
    """Mọi proxy đang "nghỉ" sau lỗi liên tiếp: chờ tới khi proxy sớm nhất được thử lại, thay vì
    bỏ qua link ngay (trước đây cả hàng đợi còn lại bị "Hết proxy sống" chỉ trong vài phút).
    Trả về ngay nếu đã có proxy dùng được, hoặc không còn proxy nào chờ hồi sinh."""
    pool = get_pool()
    while pool.current() is None:
        wait_s = pool.seconds_until_revive()
        if wait_s is None:
            return
        await asyncio.sleep(wait_s + 1)


async def _process_source(source, browser, contexts: dict, dry_run, client, results) -> bool | None:
    """Chọn context (trực tiếp/proxy) rồi cào một source. Trả None nếu source bị bỏ qua và đã
    được ghi nhận lỗi tại chỗ (hết proxy)."""
    competitor = source["competitor"]

    if competitor in PROXY_COMPETITORS and contexts.get("relay") is not None:
        # Đi qua trạm chuyển tiếp trên server VN (vn_relay), không dùng pool proxy miễn phí.
        return await scrape_source(
            contexts["relay"], source, dry_run, client, proxy=None, failures=results["failures"], results=results
        )

    if competitor in PROXY_COMPETITORS:
        pool = get_pool()
        live_proxy = pool.current()
        if live_proxy is None:
            print(f"  ⚠️  Skip {competitor} - {source['product_sku']}: hết proxy sống trong "
                  f"pool ({pool.status()}).")
            results["failed"] += 1
            results["by_competitor"][competitor]["failed"] += 1
            _record_failure(
                results["failures"], competitor, source["product_sku"], source.get("url"),
                "Hết proxy sống trong pool",
            )
            return None
        # Proxy hiện tại của contexts đã đổi khác proxy sống mới nhất -> rebuild context.
        if contexts.get("proxy_obj") != live_proxy:
            old_ctx = contexts.get("proxy")
            async with contexts["lock"]:
                # double-check trong lock: có thể worker khác đã rebuild rồi.
                if contexts.get("proxy_obj") != live_proxy:
                    contexts["proxy"] = await _build_proxy_context(browser, live_proxy)
                    contexts["proxy_obj"] = live_proxy
                    print(f"  🔄 Đổi sang proxy: {live_proxy['server']} ({pool.status()})")
                    if old_ctx is not None:
                        try:
                            await old_ctx.close()
                        except Exception:
                            pass
        context = contexts["proxy"]
        proxy_for_mark = contexts["proxy_obj"]
    else:
        context = contexts["direct"]
        proxy_for_mark = None

    return await scrape_source(
        context, source, dry_run, client, proxy=proxy_for_mark, failures=results["failures"], results=results
    )


def _interleave_by_competitor(sources: list[dict]) -> list[dict]:
    """Trộn xen kẽ (round-robin) danh sách source theo competitor.

    fetch_active_sources() (db.py) trả về sources ĐÃ SẮP XẾP theo competitor (.order("competitor")).
    Nếu đẩy thẳng thứ tự đó vào queue, CONCURRENCY_LIMIT=5 worker chạy song song sẽ thường xuyên
    CÙNG LÚC cào MỘT competitor duy nhất suốt một đoạn dài của hàng đợi (đúng như log lỗi thực tế:
    hàng loạt "Đang cào An Phát PC..." chạy chồng lên nhau). 5 request đồng thời từ CÙNG một IP
    (runner CI) dồn vào CÙNG một site nặng-tracker rất dễ khiến trang chưa kịp render JS trong cửa
    sổ chờ, hoặc bị site soi/giới hạn tốc độ theo IP — ra đúng triệu chứng "Không tìm thấy giá trên
    trang" hàng loạt dù URL hoàn toàn hợp lệ.

    Xen kẽ round-robin rải request ra nhiều competitor khác nhau, để 5 worker song song hiếm khi
    cùng nhắm vào một site cùng lúc. KHÔNG đổi tổng số source hay nội dung — chỉ đổi THỨ TỰ.

    Khi lượt chạy chỉ có MỘT competitor (job matrix theo cửa hàng, xem sync.yml), hàm này là no-op
    thực tế — không có gì để xen kẽ, nhưng vẫn an toàn khi gọi.
    """
    from collections import defaultdict, deque

    buckets: dict[str, deque] = defaultdict(deque)
    for s in sources:
        buckets[s["competitor"]].append(s)
    order = list(buckets.keys())
    out: list[dict] = []
    while order:
        for c in list(order):
            out.append(buckets[c].popleft())
            if not buckets[c]:
                order.remove(c)
    return out


# Mẫu "Liên hệ" (giá 0) của CHÍNH MÌNH (competitors.is_self) chỉ cào lại sau chừng này giờ.
# ~59% link TNC luôn ra giá 0; cào mỗi lượt chỉ ghi lại hàng nghìn dòng 0 giống hệt, chiếm gần nửa
# dung lượng price_history. refresh_latest_prices() giữ dòng 0 của is_self tới 30 giờ nên mẫu bị bỏ
# qua không rơi khỏi dashboard (migration 20261130_tnc_zero_price_daily.sql). Đặt 0 để tắt.
ZERO_RECHECK_HOURS = int(os.getenv("SYNC_ZERO_RECHECK_HOURS", "20"))


def _skip_recent_zero_self(client, sources: list[dict]) -> list[dict]:
    """Bỏ các source của cửa hàng mình mà lần cào gần nhất (trong ZERO_RECHECK_HOURS giờ) ra giá 0.
    Lỗi gì (chưa chạy migration, mạng…) thì giữ nguyên danh sách — thà cào thừa còn hơn bỏ sót."""
    if ZERO_RECHECK_HOURS <= 0 or not sources:
        return sources
    try:
        selves = {r["name"] for r in (client.table("competitors").select("name").eq("is_self", True)
                                      .execute().data or [])}
        present = selves & {s["competitor"] for s in sources}
        skip: set[tuple[str, str]] = set()
        for name in present:
            skus = client.rpc("recent_zero_price_skus",
                              {"p_competitor": name, "p_hours": ZERO_RECHECK_HOURS}).execute().data or []
            skip.update((name, sku) for sku in skus)
    except Exception as e:
        print(f"  ⚠️  Không lấy được danh sách mẫu giá 0 gần đây ({str(e)[:80]}) — cào đủ.")
        return sources
    if not skip:
        return sources
    kept = [s for s in sources if (s["competitor"], s["product_sku"]) not in skip]
    print(f"Bỏ qua {len(sources) - len(kept)} mẫu 'Liên hệ' (giá 0) đã cào trong "
          f"{ZERO_RECHECK_HOURS} giờ qua — sẽ cào lại sau.")
    return kept


def _write_failures_file(path: str, failures: list[dict]) -> None:
    """Ghi danh sách link cào lỗi ra file TSV (competitor, sku, url, reason) — dùng để CI upload
    làm artifact và job `summary` gom lại thành báo cáo cuối lượt chạy (xem sync.yml).

    Luôn ghi file (kể cả rỗng, chỉ có header) để bước upload-artifact trong CI không phải đoán
    file có tồn tại hay không."""
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("competitor\tsku\turl\treason\n")
            for row in failures:
                reason = (row.get("reason") or "").replace("\t", " ").replace("\n", " ")
                f.write(
                    f"{row.get('competitor', '')}\t{row.get('sku', '')}\t"
                    f"{row.get('url', '')}\t{reason}\n"
                )
        print(f"Đã ghi {len(failures)} link cào lỗi vào {path}")
    except Exception as e:
        print(f"Lỗi ghi file lỗi {path}: {e}")


async def run_sync(
    dry_run: bool,
    limit: int | None = None,
    competitor: str | None = None,
    category: str | None = None,
    skip_refresh: bool = False,
    failures_file: str | None = "sync_failures.tsv",
    single_url: str | None = None,
    single_sku: str | None = None,
    single_competitor: str | None = None,
    json_output: bool = False,
):
    client = get_client()

    if single_url:
        comp_name = single_competitor or competitor or "Unknown"
        sku_val = single_sku or "SINGLE_TEST"
        sources = [{"product_sku": sku_val, "competitor": comp_name, "url": single_url}]
    else:
        # Chỉ lấy source của MỘT competitor khi chạy job song song theo cửa hàng (sync.yml matrix).
        # Bỏ trống competitor -> lấy toàn bộ (hành vi cũ, chạy tuần tự tất cả cửa hàng trong 1 process).
        # Truyền thêm category để chỉ lấy source của SKU thuộc MỘT danh mục (vd "Mainboard").
        sources = fetch_active_sources(client, competitor=competitor, category=category)
        try:
            load_reference_prices(client)
            print(f"Đã nạp giá mốc của {len(_REF_PRICES)} SKU để chặn giá đọc nhầm.")
        except Exception as e:
            print(f"⚠️  Không nạp được giá mốc ({e}); bỏ qua bước chặn giá vô lý.")
        if not sources:
            who = f" cho '{competitor}'" if competitor else ""
            who += f" danh mục '{category}'" if category else ""
            print(f"Không tìm thấy source active nào{who} trong Database.")
            if failures_file:
                _write_failures_file(failures_file, [])
            if json_output:
                print("\nJSON_RESULT:" + json.dumps({"success": False, "error": f"Không tìm thấy source active nào{who}"}))
            return

        sources = _skip_recent_zero_self(client, sources)
        sources = _oldest_first(client, sources)

        # Xen kẽ theo competitor TRƯỚC khi cắt --limit, để cả khi limit nhỏ vẫn thấy nhiều shop
        # (hữu ích lúc test), và để CONCURRENCY_LIMIT worker không dồn hết vào một competitor.
        sources = _interleave_by_competitor(sources)

        if limit:
            sources = sources[:limit]

    # Concurrency cho lượt chạy này — mặc định CONCURRENCY_LIMIT, TRỪ các competitor có override
    # riêng trong PER_COMPETITOR_CONCURRENCY (hiện có CellphoneS, Thành Nhân) khi job chỉ lo riêng
    # cửa hàng đó.
    effective_concurrency = _concurrency_for(competitor or single_competitor)
    if single_url:
        effective_concurrency = 1

    print(f"Bắt đầu đồng bộ giá cho {len(sources)} sources (Concurrency: {effective_concurrency})...")
    totals = Counter(source["competitor"] for source in sources)
    print("Source active theo cửa hàng: " + ", ".join(
        f"{c}={n}" for c, n in sorted(totals.items())
    ))
    proxy_needed = sorted(c for c in totals if c in PROXY_COMPETITORS)
    use_relay = False
    if proxy_needed and vn_relay.enabled():
        relay_err = await vn_relay.ping()
        if relay_err is None:
            use_relay = True
            print(f"Cửa hàng cần IP VN: {', '.join(proxy_needed)} — đi qua server VN (VN_RELAY_URL).")
        else:
            print(f"::warning::Server chuyển tiếp VN lỗi ({relay_err}) — quay về proxy miễn phí.")
    pool = get_pool() if proxy_needed and not use_relay else None
    if pool is not None:
        print(f"Cửa hàng cần proxy VN: {', '.join(proxy_needed)} — {pool.status()}")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=CHROMIUM_STEALTH_ARGS)
        context_direct = await _build_proxy_context(browser, None)

        contexts = {"direct": context_direct, "proxy": None, "proxy_obj": None, "lock": asyncio.Lock(),
                    "relay": None}
        if use_relay:
            contexts["relay"] = await _build_proxy_context(browser, None)
            await vn_relay.install(contexts["relay"])
        elif proxy_needed:
            live_proxy = pool.current()
            if live_proxy:
                contexts["proxy"] = await _build_proxy_context(browser, live_proxy)
                contexts["proxy_obj"] = live_proxy
            else:
                print("  ⚠️  Có source cần proxy VN nhưng không có proxy sống trong PROXY_LIST/"
                      "PROXY_SERVER — các source đó sẽ bị bỏ qua (xem cảnh báo bên dưới).")

        queue = asyncio.Queue()
        for src in sources:
            await queue.put(src)

        results = {
            "success": 0,
            "failed": 0,
            "by_competitor": {
                competitor_name: {"success": 0, "failed": 0} for competitor_name in totals
            },
            "failures": [],  # danh sách chi tiết mọi link cào lỗi trong lượt chạy này
            "last_price": None,
        }
        
        # Tạo worker tasks chạy song song
        tasks = []
        for _ in range(effective_concurrency):
            task = asyncio.create_task(worker(queue, browser, contexts, dry_run, client, results))
            tasks.append(task)
            await queue.put(None)

        await queue.join()
        await asyncio.gather(*tasks)
        await browser.close()

    if pool is not None:
        print(f"Trạng thái proxy cuối lượt chạy: {pool.status()}")
    print(f"\nHoàn tất đồng bộ giá: Thành công {results['success']}, Thất bại {results['failed']}.")

    if results["failures"]:
        print(f"\n⚠️  {len(results['failures'])} link cào lỗi trong lượt chạy này:")
        for row in results["failures"]:
            if row["reason"].startswith("[DỪNG]"):
                continue
            print(f"  - [{row['competitor']}] {row['sku']}: {row['reason']} ({row['url']})")
    if failures_file and not single_url:
        _write_failures_file(failures_file, results["failures"])

    if not dry_run and not skip_refresh:
        print("Đang làm mới cache Supabase...")
        try:
            client.rpc("refresh_latest_prices").execute()
            print("Làm mới cache thành công.")
        except Exception as e:
            print(f"Lỗi làm mới cache: {e}")

    low = [] if single_url else _low_success_competitors(results["by_competitor"])
    for name, ok_n, total_n in low:
        print(f"::error::{name}: chỉ {ok_n}/{total_n} link có giá "
              f"(dưới {int(MIN_SUCCESS_RATE * 100)}%) — xem danh sách link lỗi")

    if json_output:
        succ = results["success"] > 0
        err_msg = results["failures"][0]["reason"] if results["failures"] else "Không lấy được giá"
        output_obj = {
            "success": succ,
            "price": results.get("last_price") if succ else 0,
            "error": None if succ else err_msg
        }
        print("\nJSON_RESULT:" + json.dumps(output_obj))

    return not low


# Cửa hàng ghi được giá cho dưới tỷ lệ này thì lượt chạy coi là hỏng (exit 1, job GitHub đỏ).
# Trước đây script luôn exit 0: An Khang ra 0 giá từ 15/10 tới 30/11/2026 mà job vẫn "success".
MIN_SUCCESS_RATE = float(os.getenv("SYNC_MIN_SUCCESS_RATE", "0.5"))
MIN_SOURCES_TO_JUDGE = 5  # quá ít link thì không đủ để kết luận


def _low_success_competitors(by_competitor: dict) -> list[tuple[str, int, int]]:
    """[(cửa hàng, số thành công, tổng)] của các cửa hàng có tỷ lệ thành công dưới MIN_SUCCESS_RATE."""
    low = []
    for name, c in sorted(by_competitor.items()):
        total = c["success"] + c["failed"]
        if total >= MIN_SOURCES_TO_JUDGE and c["success"] < MIN_SUCCESS_RATE * total:
            low.append((name, c["success"], total))
    return low


def main():
    parser = argparse.ArgumentParser(description="Sync prices directly from database source URLs.")
    parser.add_argument("--dry", action="store_true", help="dry run (don't write to DB)")
    parser.add_argument("--limit", type=int, default=None, help="limit the number of sources to scrape")
    parser.add_argument(
        "--competitor", default=None,
        help="chỉ đồng bộ giá cho MỘT competitor",
    )
    parser.add_argument(
        "--category", default=None,
        help="chỉ đồng bộ giá cho MỘT danh mục (vd: Monitor, Cpu, Mainboard, Laptop)",
    )
    parser.add_argument(
        "--skip-refresh", action="store_true",
        help="không refresh cache latest_prices sau khi chạy",
    )
    parser.add_argument(
        "--failures-file", default="sync_failures.tsv",
        help="đường dẫn file TSV ghi lại các link cào lỗi",
    )
    parser.add_argument("--single-url", default=None, help="Cào duy nhất 1 URL sản phẩm")
    parser.add_argument("--single-sku", default=None, help="SKU cho single URL")
    parser.add_argument("--single-competitor", default=None, help="Competitor cho single URL")
    parser.add_argument("--json-output", action="store_true", help="In kết quả dạng JSON ở stdout")
    args = parser.parse_args()

    ok = asyncio.run(
        run_sync(
            dry_run=args.dry,
            limit=args.limit,
            competitor=args.competitor,
            category=(args.category.capitalize() if args.category else None),
            skip_refresh=args.skip_refresh,
            failures_file=args.failures_file or None,
            single_url=args.single_url,
            single_sku=args.single_sku,
            single_competitor=args.single_competitor,
            json_output=args.json_output,
        )
    )
    if ok is False:  # None = không có source nào để cào, không tính là lỗi
        sys.exit(1)

if __name__ == "__main__":
    main()