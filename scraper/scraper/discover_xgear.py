"""Khám phá sản phẩm Xgear (xgear.net) — Mode A, chạy cuối tuần cùng các shop khác (scrape.yml).

Từ ~12/12/2026 Xgear chuyển từ Haravan sang Magento: các đường JSON cũ (products.json, <url>.json) đều 404,
nhưng URL danh mục và sản phẩm giữ nguyên. HTML đã có sẵn dữ liệu nên không cần trình duyệt:
  - Trang danh mục /collections/<handle>?p=N: 24 thẻ sản phẩm mỗi trang, đi theo link "trang sau".
  - Trang sản phẩm: JSON-LD schema.org Product (1 giá) hoặc ProductGroup (nhiều biến thể).

Sản phẩm nhiều biến thể: lấy giá THẤP NHẤT trong các biến thể còn hàng; nếu hết hàng cả thì lấy giá
thấp nhất, đánh dấu hết hàng. "Liên hệ" (không có giá) -> bỏ qua.

Danh mục: `paths.xgear` trong config/sources.yaml (một handle hoặc danh sách handle).
Laptop (--brand): gộp collection "laptop" + "laptop-<hãng>" (Apple: "macbook"), lọc theo hãng.

Cách dùng:
    python -m scraper.discover_xgear --brand asus --dry
    python -m scraper.discover_xgear --category monitor --dry
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")

from .brand import brand_of
from .config import is_old_listing_name, name_exclude_re, name_match_re, resolve_urls
from .sku import derive_sku

COMPETITOR = "Xgear"
BASE_URL = "https://xgear.net"
MAX_PAGES = 60
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

# Laptop theo hãng: collection riêng của hãng (nếu có) + collection "laptop" chung, rồi lọc theo hãng
LAPTOP_COLLECTIONS = {
    "dell": ["laptop", "dell"],
    "lenovo": ["laptop", "laptop-lenovo"],
    "apple": ["macbook"],
    "hp": ["laptop", "laptop-hp"],
    "asus": ["laptop", "laptop-asus"],
    "acer": ["laptop", "laptop-acer"],
    "msi": ["laptop", "laptop-msi"],
    "gigabyte": ["laptop", "laptop-gigabyte"],
}


def pick_price(variants: list[dict]) -> tuple[int | None, bool]:
    """(giá, còn hàng) của một sản phẩm từ danh sách biến thể [{price, available}].
    Giá thấp nhất trong các biến thể còn hàng; không biến thể nào còn hàng thì giá thấp nhất, hết hàng.
    Không có giá > 0 -> (None, False) (giá liên hệ)."""
    priced = []
    for v in variants or []:
        try:
            price = int(float(v.get("price") or 0))
        except (TypeError, ValueError):
            continue
        if price > 0:
            priced.append((price, bool(v.get("available"))))
    if not priced:
        return None, False
    in_stock = [p for p, ok in priced if ok]
    return (min(in_stock), True) if in_stock else (min(p for p, _ in priced), False)


def _ld_nodes(data):
    """Duyệt phẳng mọi node trong một khối JSON-LD (dict đơn, danh sách hoặc @graph)."""
    if isinstance(data, list):
        for d in data:
            yield from _ld_nodes(d)
    elif isinstance(data, dict):
        yield data
        yield from _ld_nodes(data.get("@graph") or [])


def variants_from_html(html: str) -> list[dict] | None:
    """[{price, available}] từ JSON-LD của trang sản phẩm. None nếu trang không có dữ liệu sản phẩm
    (trang lỗi / site lại đổi cấu trúc) — khác với [] là có sản phẩm nhưng không có giá."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(tag.get_text())
        except ValueError:
            continue
        for node in _ld_nodes(data):
            if node.get("@type") not in ("Product", "ProductGroup"):
                continue
            out = []
            for v in node.get("hasVariant") or [node]:
                offers = v.get("offers") or []
                for o in offers if isinstance(offers, list) else [offers]:
                    out.append({"price": o.get("price") or o.get("lowPrice"),
                                "available": str(o.get("availability") or "").endswith("/InStock")})
            return out
    # Sản phẩm "Liên hệ" không có JSON-LD Product, nhưng vẫn là trang sản phẩm thật
    info = soup.select_one(".product-info-main")
    if info and not info.select_one("[data-price-amount]") and "Liên hệ" in info.get_text(" "):
        return []
    return None


def item_from_card(card) -> dict | None:
    """Chuẩn hóa một thẻ sản phẩm (trang danh mục) thành {name, price, url, in_stock}. None nếu giá liên hệ."""
    link = card.select_one('a[href*="/products/"]')
    title = card.select_one(".xgear-recently-viewed__name")
    amount = card.select_one('[data-price-type="finalPrice"][data-price-amount]')
    if not (link and title):
        return None
    text = card.get_text(" ")
    if amount:
        price = int(float(amount["data-price-amount"] or 0))
    else:  # thẻ "Hết hàng"/"Ngừng bán" chỉ có giá dạng chữ
        shown = [int(m.replace(".", "")) for m in re.findall(r"(\d{1,3}(?:\.\d{3})+)\s*₫", text)]
        price = min(shown, default=0)
    name = re.sub(r"\s+", " ", title.get("title") or title.get_text(" ")).strip()
    if not name or price <= 0:
        return None
    # Thẻ còn hàng có nút "Thêm vào giỏ"; hàng nhiều biến thể ("As low as ...") thì không có nút.
    sold_out = re.search(r"hết hàng|ngừng bán|ngừng kinh doanh", text, re.I)
    buyable = card.select_one(".xgear-card-add") or re.search(r"as low as", text, re.I)
    return {
        "name": name,
        "price": price,
        "url": link["href"].split("?", 1)[0].split("#", 1)[0],
        "in_stock": bool(buyable) and not sold_out,
    }


def _handle_of(path: str) -> str:
    """Nhận cả handle trần ("man-hinh") lẫn URL đầy đủ ("https://xgear.net/collections/man-hinh")."""
    return path.rstrip("/").rsplit("/", 1)[-1]


def fetch_collection(client, handle: str) -> list[dict]:
    """Mọi sản phẩm có giá của một collection, đi hết các trang."""
    from bs4 import BeautifulSoup

    out: list[dict] = []
    total_cards = 0
    for page in range(1, MAX_PAGES + 1):
        r = client.get(f"{BASE_URL}/collections/{handle}", params={"p": page} if page > 1 else None)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        cards = soup.select("li.xgear-recently-viewed__item")
        total_cards += len(cards)
        out.extend(it for it in map(item_from_card, cards) if it)
        if not cards or not soup.select_one("a.next"):
            break
        time.sleep(0.3)  # lịch sự với server
    if not total_cards:
        # Báo lỗi thay vì im lặng trả 0: lần đổi nền tảng 12/2026 đã không ai biết vì vậy
        raise RuntimeError(f"Xgear: danh mục '{handle}' không có thẻ sản phẩm nào — site đổi giao diện?")
    return out


def discover(brand: str = "dell", category: str = "laptop") -> list[dict]:
    """[{name, price, url, in_stock}] của một hãng laptop hoặc một category."""
    import httpx

    is_laptop = category == "laptop"
    if is_laptop:
        handles = LAPTOP_COLLECTIONS.get(brand, [])
        name_re, excl_re = None, name_exclude_re("laptop")
    else:
        handles = [_handle_of(u) for u in resolve_urls("xgear", category)]
        name_re, excl_re = name_match_re(category), name_exclude_re(category)
    if not handles:
        return []

    seen: set = set()
    results: list[dict] = []
    with httpx.Client(timeout=30, headers={"User-Agent": UA}, follow_redirects=True) as client:
        for handle in handles:
            for it in fetch_collection(client, handle):
                if it["url"] in seen:
                    continue
                seen.add(it["url"])
                name = it["name"]
                if excl_re and excl_re.search(name):
                    continue
                if is_laptop:
                    if brand != "apple" and not re.search(r"\blaptop\b", name, re.I):
                        continue
                    if (brand_of(name) or "").lower() != brand:
                        continue
                elif name_re and not name_re.search(name):
                    continue
                results.append(it)
    return results


def main() -> int:
    from .db import (
        ensure_competitor,
        fetch_catalog_skus,
        fetch_existing_source_skus,
        get_client,
        insert_prices,
        resolve_missing_products,
        upsert_missing_products,
        upsert_sources,
    )

    ap = argparse.ArgumentParser(description="Discover Xgear prices.")
    ap.add_argument("--brand", default="dell")
    ap.add_argument("--category", default="laptop")
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()
    if args.category == "laptop" and args.brand not in LAPTOP_COLLECTIONS:
        print(f"Hãng '{args.brand}' chưa cấu hình cho Xgear, bỏ qua.")
        return 0

    client = get_client()
    if not args.dry:
        ensure_competitor(client, COMPETITOR)
    category_label = args.category.capitalize()
    tracked = fetch_catalog_skus(client, category_label)
    if not tracked:
        print("No tracked products yet.")
        return 0
    existing = fetch_existing_source_skus(client, COMPETITOR)

    print(f"Discovering '{COMPETITOR}' — {args.category}/{args.brand}{' (dry run)' if args.dry else ''}...\n")
    found = discover(args.brand, args.category)
    print(f"{len(found)} product(s) parsed; matching against {len(tracked)} SKU(s), {len(existing)} existing.\n")

    source_rows, price_rows, missing_rows, resolved_urls = [], [], [], []
    new_count = 0
    seen_skus: set = set()
    for item in found:
        sku = derive_sku(item["name"], item.get("url"), category_label)
        is_used = is_old_listing_name(item["name"])
        if sku is None or sku not in tracked:
            missing_rows.append({
                "competitor": COMPETITOR,
                "category": category_label,
                "brand": brand_of(item["name"]) or None,
                "name": item["name"],
                "price": item["price"],
                "url": item["url"],
                "is_used": is_used,
                "reason": "Không suy được SKU" if not sku else "TNC chưa bán sản phẩm này",
            })
            continue
        if sku in seen_skus:  # 2 sản phẩm Xgear cùng ra 1 SKU: giữ cái đầu
            continue
        seen_skus.add(sku)
        resolved_urls.append(item["url"])
        is_new = sku not in existing
        flag = "" if item["in_stock"] else "  [OUT OF STOCK]"
        print(f"- {'[MỚI] ' if is_new else ''}{sku}: {item['price']:,} VND{flag}  ({item['name'][:55]})")
        source_rows.append({"product_sku": sku, "competitor": COMPETITOR, "url": item["url"], "is_used": is_used})
        if is_new:
            price_rows.append({"product_sku": sku, "competitor": COMPETITOR, "price": item["price"],
                               "in_stock": item["in_stock"], "is_used": is_used})
            new_count += 1

    if args.dry:
        print(f"\n[DRY] {new_count} SKU MỚI khớp TNC, {len(source_rows) - new_count} SKU cũ, "
              f"{len(missing_rows)} sản phẩm KHÔNG khớp.")
        for row in missing_rows[:15]:
            print(f"  - [MISSING] ({row['reason']}) {row['name'][:60]} — {row['price']:,} VND")
        return 0

    if source_rows:
        upsert_sources(client, source_rows)
    if price_rows:
        insert_prices(client, price_rows)
    if missing_rows:
        upsert_missing_products(client, missing_rows)
    if resolved_urls:
        resolve_missing_products(client, COMPETITOR, resolved_urls)
    print(f"\nDone. {new_count} SKU MỚI ghi giá, {len(source_rows)} SKU khớp, "
          f"{len(missing_rows)} sản phẩm không khớp lưu vào missing_products.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
