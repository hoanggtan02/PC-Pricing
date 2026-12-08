"""Khám phá sản phẩm Xgear (xgear.net) — Mode A, chạy cuối tuần cùng các shop khác (scrape.yml).

Xgear chạy trên Haravan. Mỗi danh mục có sẵn JSON công khai mà chính giao diện cửa hàng dùng:
    https://xgear.net/collections/<handle>/products.json?page=N   (50 sản phẩm mỗi trang)
(giá tính bằng đồng; lưu ý bản /products/<handle>.js ghi giá nhân 100, không dùng)
nên không cần trình duyệt. Mỗi sản phẩm có tên, các biến thể (variant) với giá, giá gốc,
còn hàng (available). Ô SKU của Xgear đa số bỏ trống, mã model nằm trong tên -> dùng derive_sku()
như mọi shop; nếu tên không ra mã khớp TNC thì thử thêm ô SKU của biến thể.

Một sản phẩm có thể có nhiều biến thể giá ("Giá sốc không quà" / "Giá sốc tặng màn hình", màu sắc):
lấy giá THẤP NHẤT trong các biến thể còn hàng; nếu hết hàng cả thì lấy giá thấp nhất, đánh dấu hết hàng.
Giá 0 = liên hệ -> bỏ qua.

Danh mục: `paths.xgear` trong config/sources.yaml (một handle hoặc danh sách handle).
Laptop (--brand): gộp collection "laptop" + "laptop-<hãng>" (Apple: "macbook"), lọc theo hãng.

Cách dùng:
    python -m scraper.discover_xgear --brand asus --dry
    python -m scraper.discover_xgear --category monitor --dry
"""

from __future__ import annotations

import argparse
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
PAGE_SIZE = 50          # Haravan trả cố định 50 sản phẩm mỗi trang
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
    """(giá, còn hàng) của một sản phẩm từ danh sách biến thể Haravan.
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


def item_from_product(p: dict) -> dict | None:
    """Chuẩn hóa một sản phẩm Haravan thành {name, price, url, in_stock, skus}. None nếu giá liên hệ."""
    name = re.sub(r"\s+", " ", p.get("title") or "").strip()
    price, in_stock = pick_price(p.get("variants") or [])
    if not name or not price or not p.get("handle"):
        return None
    skus = [s.strip() for s in (v.get("sku") for v in p.get("variants") or []) if s and s.strip()]
    return {
        "name": name,
        "price": price,
        "url": f"{BASE_URL}/products/{p['handle']}",
        "in_stock": in_stock,
        "skus": list(dict.fromkeys(skus)),
        "product_type": p.get("product_type") or "",
    }


def _handle_of(path: str) -> str:
    """Nhận cả handle trần ("man-hinh") lẫn URL đầy đủ ("https://xgear.net/collections/man-hinh")."""
    return path.rstrip("/").rsplit("/", 1)[-1]


def fetch_collection(client, handle: str) -> list[dict]:
    """Toàn bộ sản phẩm (JSON thô) của một collection, đi hết các trang."""
    out: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        r = client.get(f"{BASE_URL}/collections/{handle}/products.json", params={"page": page})
        r.raise_for_status()
        products = r.json().get("products") or []
        out.extend(products)
        if len(products) < PAGE_SIZE:
            break
        time.sleep(0.3)  # lịch sự với server
    return out


def discover(brand: str = "dell", category: str = "laptop") -> list[dict]:
    """[{name, price, url, in_stock, skus}] của một hãng laptop hoặc một category."""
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
            for p in fetch_collection(client, handle):
                if p.get("id") in seen:
                    continue
                seen.add(p.get("id"))
                it = item_from_product(p)
                if not it:
                    continue
                name = it["name"]
                if excl_re and excl_re.search(name):
                    continue
                if is_laptop:
                    if (it["product_type"] or "").lower() not in ("laptop", "") and brand != "apple":
                        continue
                    if (brand_of(name) or "").lower() != brand:
                        continue
                elif name_re and not name_re.search(name):
                    continue
                results.append(it)
    return results


def match_sku(item: dict, category_label: str, tracked: set) -> str | None:
    """SKU từ tên; nếu không khớp danh mục TNC thì thử thêm ô SKU của biến thể (mã hãng)."""
    sku = derive_sku(item["name"], item.get("url"), category_label)
    if sku in tracked:
        return sku
    for code in item.get("skus") or []:
        alt = derive_sku(f"{item['name']} ({code})", item.get("url"), category_label)
        if alt in tracked:
            return alt
    return sku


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
        sku = match_sku(item, category_label, tracked)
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
