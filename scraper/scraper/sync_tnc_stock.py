"""Lấy tồn kho TNC (trường `tton` của API getProduct.php) về bảng tnc_stock cho trang so giá.

API chỉ tìm theo từ khóa (LIKE '%từ khóa%' trên tên và mã hàng), tối đa 200 dòng mỗi lượt, không phân
trang. Vì vậy quét theo ĐẦU MÃ: "tn644" trả về mọi mã tn64400..tn64499 (tối đa 100). Đầu mã nào vẫn chạm
trần 200 thì chia nhỏ thêm 1 chữ số. Cả kho khoảng 420 lượt gọi, dưới 1 phút.

Cần: SUPABASE_URL, SUPABASE_KEY, TNC_PRODUCT_API_KEY.
Cách dùng: python -m scraper.sync_tnc_stock [--dry]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import httpx

API_URL = "https://www.tnc.com.vn/api/getProduct.php"
API_LIMIT = 200
WORKERS = 3
RETRY_WAITS = (3, 10)
MIN_FOUND_RATE = 0.8  # đọc được ít hơn mức này -> coi như API hỏng, không ghi gì
BATCH = 500

_CODE = re.compile(r"[a-z]+-?\d{3,}")


def prefixes(codes: set[str]) -> list[str]:
    """Từ khóa cần gọi để phủ hết `codes`: bỏ 2 số cuối; mã dạng lạ thì tìm nguyên mã."""
    return sorted({c[:-2] if _CODE.fullmatch(c) else c for c in codes})


def fetch_keyword(client: httpx.Client, keyword: str, waits=RETRY_WAITS, sleep=time.sleep) -> list[dict]:
    for wait in (*waits, None):
        try:
            res = client.get(API_URL, params={"keyword": keyword, "limit": API_LIMIT})
            res.raise_for_status()
            data = json.loads(res.content.decode("utf-8-sig"))  # API trả kèm BOM
            if not isinstance(data, list):  # {"status": "error", ...}
                raise RuntimeError("API không trả về danh sách sản phẩm")
            return data
        except Exception:
            if wait is None:
                raise
            sleep(wait)
    raise AssertionError("unreachable")


def sweep(codes: set[str], fetch) -> dict[str, int]:
    """{mã hàng: tồn kho} cho các mã trong `codes` mà API có trả về. Tồn âm trên ERP tính là 0."""
    found: dict[str, int] = {}
    todo = prefixes(codes)
    with ThreadPoolExecutor(WORKERS) as pool:
        while todo:
            deeper = []
            for kw, items in zip(todo, pool.map(fetch, todo)):
                for it in items:
                    code = str(it.get("maso") or "").strip().lower()
                    if code in codes:
                        found[code] = max(0, int(it.get("tton") or 0))
                if len(items) >= API_LIMIT:
                    # chỉ đi tiếp các nhánh còn mã chưa thấy
                    rest = {c for c in codes if c.startswith(kw) and c not in found}
                    deeper += sorted({c[: len(kw) + 1] for c in rest if len(c) > len(kw)})
            todo = deeper
    return found


def load_codes(db) -> set[str]:
    codes: set[str] = set()
    start = 0
    while True:
        rows = (
            db.table("products").select("sku,shop_sku").order("sku").range(start, start + 999).execute().data or []
        )
        codes |= {r["shop_sku"].strip().lower() for r in rows if (r["shop_sku"] or "").strip()}
        if len(rows) < 1000:
            return codes
        start += 1000


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="chỉ đọc, không ghi DB")
    args = ap.parse_args()

    key = os.environ.get("TNC_PRODUCT_API_KEY")
    if not key:
        print("::error::Thiếu TNC_PRODUCT_API_KEY")
        return 1

    from .db import get_client

    db = get_client()
    codes = load_codes(db)
    with httpx.Client(headers={"X-API-KEY": key}, timeout=30) as client:
        stock = sweep(codes, lambda kw: fetch_keyword(client, kw))

    in_stock = sum(q > 0 for q in stock.values())
    print(f"Đọc được tồn kho {len(stock)}/{len(codes)} mã, {in_stock} mã còn hàng")
    if not codes or len(stock) < MIN_FOUND_RATE * len(codes):
        print("::error::Đọc được quá ít mã, giữ nguyên tồn kho cũ")
        return 1
    if args.dry:
        return 0

    now = datetime.now(timezone.utc).isoformat()
    rows = [{"shop_sku": c, "qty": q, "updated_at": now} for c, q in sorted(stock.items())]
    for i in range(0, len(rows), BATCH):
        db.table("tnc_stock").upsert(rows[i : i + BATCH], on_conflict="shop_sku").execute()
    # Mã không còn trên web TNC: bỏ số cũ để trang hiện "—" thay vì tồn kho lỗi thời.
    db.table("tnc_stock").delete().lt("updated_at", now).execute()
    print(f"Đã ghi {len(rows)} mã")
    return 0


if __name__ == "__main__":
    sys.exit(main())
