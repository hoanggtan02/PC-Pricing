"""Đồng bộ dữ liệu TNC qua API sản phẩm (getProduct.php), thay cho việc cào từng trang tnc.com.vn.

Mỗi lượt làm 3 việc:
  1. Tồn kho  -> bảng tnc_stock (sync_tnc_stock.py).
  2. Giá      -> price_history, competitor "Thành Nhân". Ghép theo MÃ HÀNG (products.shop_sku = maso), nên
     SKU và các link đối thủ đã ghép giữ nguyên. API trả giá niêm yết (.new-price trên web); "Giá cuối"
     của hàng đang khuyến mãi không có trong API nên đọc thêm từ web, xem fetch_deals().
     Chỉ ghi dòng mới khi giá đổi hoặc dòng cũ đã quá REWRITE_HOURS (dashboard bỏ giá quá 36 giờ).
  3. Sản phẩm mới -> products + sources, để các scraper đối thủ có SKU mà ghép. Xem new_products().

Giá 0 = "Liên hệ" trên web, ghi in_stock=false như trước. Tồn kho là số riêng, không đổi nghĩa in_stock.

Cần: SUPABASE_URL, SUPABASE_KEY, TNC_PRODUCT_API_KEY.
Cách dùng: python -m scraper.sync_tnc [--dry]
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import httpx
from bs4 import BeautifulSoup

from . import sync_tnc_stock as st
from .brand import brand_of
from .config import categories, name_exclude_re, name_match_re
from .sku import apple_incomplete, apple_name, derive_sku

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

COMPETITOR = "Thành Nhân"
BASE_URL = "https://www.tnc.com.vn"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"}

REWRITE_HOURS = 16
NEW_CODE_SPAN = 2000  # chỉ xét sản phẩm mới trong 2000 mã tn gần nhất; mã cũ hơn đã có dịp vào catalog
TYPE_WITHIN = 12  # từ chỉ loại hàng phải bắt đầu trong chừng này ký tự đầu của tên
WEB_WORKERS = 3  # web TNC ngắt kết nối khi mở nhiều luồng hơn
LAPTOP_BRANDS = {"dell", "lenovo", "apple", "hp", "asus", "acer", "msi", "gigabyte"}


# ── Đọc web TNC (chỉ cho hàng khuyến mãi và sản phẩm mới) ─────────────────────────────────────
def _num(el) -> int:
    return int(re.sub(r"\D", "", el.get_text()) or 0) if el else 0


def slug_of(url: str | None) -> str:
    return (url or "").split("?")[0].rstrip("/").split("/")[-1].removesuffix(".html")


def get_page(client: httpx.Client, slug: str, waits=(2, 8), sleep=time.sleep) -> BeautifulSoup | None:
    """Trang sản phẩm/danh mục của TNC; None nếu 404 (hàng đã ẩn). Lỗi mạng thì thử lại rồi mới ném."""
    for wait in (*waits, None):
        try:
            res = client.get(f"{BASE_URL}/{slug}.html")
            if res.status_code == 404:
                return None
            res.raise_for_status()
            return BeautifulSoup(res.text, "html.parser")
        except httpx.HTTPError:
            if wait is None:
                raise
            sleep(wait)
    raise AssertionError("unreachable")


def hot_deal_slugs(soup: BeautifulSoup, today: date) -> set[str]:
    """Sản phẩm trên trang hot-deal còn hạn. Trang này liệt kê cả deal đã hết hạn."""
    cards = soup.select(".cr-product-details")
    if not cards:
        raise RuntimeError("Trang hot-deal không có sản phẩm nào (web đổi giao diện?)")
    slugs = set()
    for card in cards:
        link = card.select_one('a[href$=".html"]')
        if not link:
            continue
        end = card.select_one(".expiry-date")
        m = re.search(r"(\d{1,2})-(\d{1,2})-(\d{4})", end.get_text() if end else "")
        if not m or date(int(m[3]), int(m[2]), int(m[1])) >= today:
            slugs.add(slug_of(link["href"]))
    return slugs


def page_code(soup: BeautifulSoup) -> str:
    el = soup.select_one(".cr-review-star p b")
    return el.get_text(strip=True).lower() if el else ""


def fetch_deals(candidates: set[str], page) -> tuple[dict[str, int], set[str]]:
    """({slug: Giá cuối}, {slug không đọc được}). Giá trên trang hot-deal không đáng tin (deal đã tắt vẫn
    nằm đó), nên xác nhận ở trang sản phẩm: chỉ tính khi có ô "Giá cuối" thấp hơn giá niêm yết."""

    def one(slug):
        try:
            soup = page(slug)
        except Exception as e:
            print(f"  ⚠️  Không đọc được trang {slug}: {str(e)[:80]}")
            return slug, None
        if soup is None:
            return slug, 0
        deal, listed = _num(soup.select_one(".deal-price-value")), _num(soup.select_one(".new-price"))
        return slug, deal if 0 < deal < listed else 0

    with ThreadPoolExecutor(WEB_WORKERS) as pool:
        res = dict(pool.map(one, sorted(candidates)))
    return {s: d for s, d in res.items() if d}, {s for s, d in res.items() if d is None}


# ── Giá ───────────────────────────────────────────────────────────────────────────────────────
def api_price(item: dict) -> int:
    return int(float(item.get("price") or 0))


def price_rows(targets, deals, unknown, last, now, implausible) -> tuple[list[dict], Counter]:
    """Các dòng price_history cần ghi.

    targets: {sku: sản phẩm API}; deals: {slug: Giá cuối}; unknown: slug không rõ có deal hay không;
    last: {sku: dòng hiện tại trong latest_prices_cache}; implausible(sku, giá) -> giá mốc hoặc None.
    """
    rows, stats = [], Counter()
    stale = now - timedelta(hours=REWRITE_HOURS)
    for sku, item in targets.items():
        slug = item.get("friendly_url") or ""
        if slug in unknown:
            stats["bỏ qua, chưa rõ khuyến mãi"] += 1
            continue
        price, flash = api_price(item), False
        if price and 0 < deals.get(slug, 0) < price:
            price, flash = deals[slug], True
        ref = implausible(sku, price)
        if ref is not None:
            stats["giá bất thường"] += 1
            print(f"  ⛔ {item.get('maso')} - {sku}: giá {price:,} lệch quá xa các shop khác (~{int(ref):,}), "
                  "KHÔNG ghi; cần sửa giá trên web TNC")
            continue
        old = last.get(sku)
        if old and int(float(old["price"])) == price and bool(old["is_flash_sale"]) == flash \
                and datetime.fromisoformat(old["scraped_at"]) > stale:
            stats["không đổi"] += 1
            continue
        stats["đổi giá" if old and int(float(old["price"])) != price else "ghi lại"] += 1
        rows.append({"product_sku": sku, "competitor": COMPETITOR, "price": price,
                     "in_stock": price > 0, "is_flash_sale": flash})
    return rows, stats


# ── Sản phẩm mới ──────────────────────────────────────────────────────────────────────────────
def coarse_map(products: list[dict], items: dict[str, dict]) -> dict[str, set[str]]:
    """{danh mục trên API: các danh mục của mình}, học từ sản phẩm đã có. API chỉ cho danh mục lớn
    ("Linh Kiện Máy Tính"), dùng để thu hẹp trước khi khớp theo tên."""
    seen: dict[str, Counter] = {}
    for p in products:
        it = items.get((p.get("shop_sku") or "").strip().lower())
        if it and p.get("category"):
            seen.setdefault(it.get("cat_name") or "", Counter())[p["category"].lower()] += 1
    return {cat: {c for c, n in cnt.items() if n >= 3 and n >= 0.01 * sum(cnt.values())} for cat, cnt in seen.items()}


def classify(item: dict, coarse: dict[str, set[str]]) -> str | None:
    """Danh mục của sản phẩm, hoặc None nếu không chắc (không khớp / khớp nhiều danh mục)."""
    title = item.get("title") or ""
    # Bỏ phần thông số trong ngoặc: "Mainboard ... (4 x DDR5/ ...)" không phải RAM.
    head = title.split("(")[0]
    allowed = coarse.get(item.get("cat_name") or "", set())
    hits = []
    for cat in sorted(allowed & {"laptop", *categories()}):
        excl = name_exclude_re(cat, include_old=True)
        if excl and excl.search(title):
            continue
        if cat == "laptop":
            if re.match(r"(laptop|macbook)\b", head.strip(), re.I) and brand_of(title).lower() in LAPTOP_BRANDS:
                hits.append(cat)
        else:
            rx = name_match_re(cat)
            m = rx.search(head) if rx else None
            # Loại hàng nằm ở đầu tên: "Tản nhiệt nước ... LCD 360" không phải màn hình.
            if m and m.start() <= TYPE_WITHIN:
                hits.append(cat)
    return hits[0] if len(hits) == 1 else None


def _tn_number(code: str) -> int:
    m = re.fullmatch(r"tn(\d{5,})", code)
    return int(m[1]) if m else 0


def new_products(items, products, coarse, page) -> list[tuple[dict, dict]]:
    """[(dòng products, sản phẩm API)] cho mã mới có giá, đang hiện trên web, phân được danh mục và có SKU
    chưa ai dùng. Trường hợp không chắc thì bỏ qua, không đoán."""
    codes = {(p.get("shop_sku") or "").strip().lower() for p in products}
    skus = {p["sku"] for p in products}
    floor = max((_tn_number(c) for c in codes), default=0) - NEW_CODE_SPAN
    found: dict[str, list] = {}
    for code, it in items.items():
        if code in codes or _tn_number(code) <= max(floor, 0) or api_price(it) <= 0:
            continue
        cat = classify(it, coarse)
        if not cat:
            continue
        label = cat.capitalize()
        sku = derive_sku(it["title"], f"{BASE_URL}/{it['friendly_url']}.html", label)
        if not sku or not sku.isascii() or apple_incomplete(sku) or sku in skus:
            continue
        found.setdefault(sku, []).append((code, it, label))

    # Hai mã hàng khác nhau ra cùng SKU: SKU không đủ phân biệt -> bỏ cả hai.
    single = [(sku, *v[0]) for sku, v in found.items() if len(v) == 1]

    def visible(c):
        try:
            soup = page(c[2]["friendly_url"])
        except Exception:
            return False  # lượt sau xét lại
        return soup is not None and page_code(soup) == c[1]

    with ThreadPoolExecutor(WEB_WORKERS) as pool:
        keep = [c for c, ok in zip(single, pool.map(visible, single)) if ok]
    return [
        ({"sku": sku, "name": apple_name(it["title"]) or it["title"], "brand": brand_of(it["title"]),
          "category": label, "shop_sku": code}, it)
        for sku, code, it, label in keep
    ]


# ── Chạy ──────────────────────────────────────────────────────────────────────────────────────
def _all(query, order: str) -> list[dict]:
    rows, start = [], 0
    while True:
        part = query().order(order).range(start, start + 999).execute().data or []
        rows += part
        if len(part) < 1000:
            return rows
        start += 1000


def map_targets(sources, products, items) -> dict[str, dict]:
    """{sku: sản phẩm API} cho các source TNC: ghép theo mã hàng, thiếu mã thì theo đường dẫn."""
    code = {p["sku"]: (p.get("shop_sku") or "").strip().lower() for p in products}
    by_slug = {it.get("friendly_url"): it for it in items.values() if it.get("friendly_url")}
    out = {}
    for s in sources:
        it = items.get(code.get(s["product_sku"], "")) or by_slug.get(slug_of(s["url"]))
        if it:
            out[s["product_sku"]] = it
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="chỉ đọc, không ghi DB")
    args = ap.parse_args()

    key = os.environ.get("TNC_PRODUCT_API_KEY")
    if not key:
        print("::error::Thiếu TNC_PRODUCT_API_KEY")
        return 1

    from .db import get_client, insert_prices, upsert_products, upsert_sources
    from .sync_prices import load_reference_prices, price_is_implausible

    db = get_client()
    products = _all(lambda: db.table("products").select("sku,shop_sku,category"), "sku")
    codes = {p["shop_sku"].strip().lower() for p in products if (p["shop_sku"] or "").strip()}
    top = max(_tn_number(c) for c in codes) // 100
    ahead = [f"tn{n}" for n in range(top, top + 6)]  # mã hàng mới hơn catalog

    with httpx.Client(headers={"X-API-KEY": key}, timeout=30) as api:
        items = st.sweep(codes, lambda kw: st.fetch_keyword(api, kw), ahead)

    # 1. Tồn kho
    stock = st.stock_of(items, codes)
    print(f"Tồn kho: đọc được {len(stock)}/{len(codes)} mã, {sum(q > 0 for q in stock.values())} mã còn hàng")
    if len(stock) < st.MIN_FOUND_RATE * len(codes):
        print("::error::Đọc được quá ít mã, giữ nguyên dữ liệu cũ")
        return 1
    if not args.dry:
        st.write_stock(db, stock)

    with httpx.Client(headers=UA, timeout=30, follow_redirects=True) as web:
        def page(slug):
            return get_page(web, slug)

        # 2. Giá
        sources = _all(
            lambda: db.table("sources").select("product_sku,url").eq("competitor", COMPETITOR).eq("active", True),
            "product_sku",
        )
        targets = map_targets(sources, products, items)
        last = {r["sku"]: r for r in _all(
            lambda: db.table("latest_prices_cache").select("sku,price,is_flash_sale,scraped_at").eq("is_self", True),
            "sku",
        )}
        hot = page("hot-deal")
        if hot is None:
            raise RuntimeError("Không mở được trang hot-deal")
        slugs = {it.get("friendly_url") for it in targets.values()}
        candidates = hot_deal_slugs(hot, datetime.now(timezone(timedelta(hours=7))).date()) & slugs
        # Hàng đang ghi là khuyến mãi / đang rẻ hơn API: kiểm tra lại dù không còn trên trang hot-deal.
        candidates |= {
            it["friendly_url"] for sku, it in targets.items()
            if sku in last and 0 < float(last[sku]["price"]) and
            (last[sku]["is_flash_sale"] or float(last[sku]["price"]) < api_price(it))
        }
        deals, unknown = fetch_deals(candidates, page)
        load_reference_prices(db)
        rows, stats = price_rows(targets, deals, unknown, last, datetime.now(timezone.utc),
                                 lambda sku, price: price_is_implausible(sku, COMPETITOR, price))
        print(f"Giá: {len(targets)}/{len(sources)} link ghép được với API, {len(deals)} hàng có Giá cuối, "
              f"ghi {len(rows)} dòng ({dict(stats)})")

        # 3. Sản phẩm mới
        fresh = new_products(items, products, coarse_map(products, items), page)
        print(f"Sản phẩm mới: {len(fresh)}")
        for p, it in fresh:
            print(f"  + {p['shop_sku']} {p['category']}: {p['sku']}  ({p['name'][:60]})")

    if args.dry:
        return 0

    if fresh:
        upsert_products(db, [p for p, _ in fresh])
        upsert_sources(db, [
            {"product_sku": p["sku"], "competitor": COMPETITOR, "url": f"{BASE_URL}/{it['friendly_url']}.html"}
            for p, it in fresh
        ])
        rows += [{"product_sku": p["sku"], "competitor": COMPETITOR, "price": api_price(it), "in_stock": True,
                  "is_flash_sale": False} for p, it in fresh]
    for i in range(0, len(rows), st.BATCH):
        insert_prices(db, rows[i : i + st.BATCH])
    if rows:
        from .refresh_views import main as refresh

        return refresh()
    return 0


if __name__ == "__main__":
    sys.exit(main())
