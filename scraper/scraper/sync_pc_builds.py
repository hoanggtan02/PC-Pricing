"""Đồng bộ giá MÁY BỘ và so theo cấu hình (xem pc_builds.py).

  * TNC: API getProduct.php (TNC_PRODUCT_API_KEY).
  * Phong Vũ: API danh sách của trang https://phongvu.vn/c/may-tinh-de-ban-phong-vu
    (discovery.tekoapis.com, chính trang web gọi khi cuộn xuống), 40 máy mỗi trang.

Ghi vào bảng pc_builds (mỗi máy 1 dòng, cập nhật last_seen) và pc_build_matches (máy đối thủ giống
nhất cho từng máy TNC). Máy không còn xuất hiện thì giữ nguyên dòng cũ, dashboard lọc theo last_seen.

Cách dùng:
    python -m scraper.sync_pc_builds --dry   # in kết quả, không ghi DB
    python -m scraper.sync_pc_builds
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from datetime import datetime, timezone

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from . import pc_builds as pb

TNC = "Thành Nhân"
PHONGVU = "Phong Vũ"
PHONGVU_API = "https://discovery.tekoapis.com/api/v2/search-skus-v2"
PHONGVU_SLUG = "/c/may-tinh-de-ban-phong-vu"
PHONGVU_PAGE_SIZE = 40


def segment_of(name: str, cfg: pb.PcConfig) -> str:
    n = name.lower()
    if "workstation" in n or "máy trạm" in n or (cfg.gpu and re.match(r"(t\d|a\d|quadro)", cfg.gpu)):
        return "Workstation"
    if "mini" in n or "nuc" in n:
        return "Mini PC"
    if "gaming" in n or cfg.gpu:
        return "Gaming"
    return "Văn phòng"


def fetch_phongvu() -> list[dict]:
    import httpx

    rows: dict[str, dict] = {}
    with httpx.Client(timeout=30, headers={"Origin": "https://phongvu.vn", "Referer": "https://phongvu.vn/"}) as client:
        for page in range(1, 30):
            r = client.post(PHONGVU_API, json={
                "terminalId": 4, "page": page, "pageSize": PHONGVU_PAGE_SIZE, "slug": PHONGVU_SLUG,
                "filter": {}, "sorting": {"sort": "SORT_BY_DISCOUNT_PERCENT", "order": "ORDER_BY_DESCENDING"},
                "returnFilterable": [],
            })
            r.raise_for_status()
            products = (r.json().get("data") or {}).get("products") or []
            for p in products:
                name = re.sub(r"\s+", " ", p.get("name") or "").strip()
                cfg = pb.parse_config(name)
                if not cfg.complete:
                    continue
                price = float(p.get("latestPrice") or 0)
                rows[str(p["sku"])] = {
                    "shop": PHONGVU,
                    "shop_id": str(p["sku"]),
                    "name": name,
                    "price": price or None,
                    "stock": p.get("totalAvailable"),
                    "url": f"https://phongvu.vn/{p['canonical']}" if p.get("canonical") else None,
                    "config": cfg,
                }
            if len(products) < PHONGVU_PAGE_SIZE:
                break
    return list(rows.values())


def to_db_row(r: dict, now: str) -> dict:
    cfg: pb.PcConfig = r["config"]
    return {
        "shop": r["shop"], "shop_id": r["shop_id"], "name": r["name"], "url": r["url"],
        "price": r["price"], "stock": r["stock"], "segment": segment_of(r["name"], cfg),
        "cpu": cfg.cpu, "ram_gb": cfg.ram_gb, "ssd_gb": cfg.ssd_gb, "gpu": cfg.gpu,
        "windows": cfg.windows, "config_key": cfg.key, "last_seen": now,
    }


def build_matches(tnc: list[dict], competitors: dict[str, list[dict]], now: str) -> list[dict]:
    out = []
    for t in tnc:
        for shop, cands in competitors.items():
            found = pb.best_match(t["config"], [c for c in cands if c["price"]])
            if found:
                m, c = found
                out.append({"tnc_id": t["shop_id"], "competitor": shop, "comp_id": c["shop_id"],
                            "level": m.level, "diffs": m.diffs, "updated_at": now})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="không ghi DB")
    args = ap.parse_args()
    now = datetime.now(timezone.utc).isoformat()

    raw, warnings = pb.fetch_tnc_pcs()
    for w in warnings:
        print(f"::warning::{w}")
    tnc = pb.tnc_rows(raw)
    print(f"TNC: {len(raw)} máy bộ trên API, {len(tnc)} máy tách được cấu hình")

    competitors: dict[str, list[dict]] = {}
    failed = []
    for shop, fetch in ((PHONGVU, fetch_phongvu),):
        try:
            competitors[shop] = fetch()
            print(f"{shop}: {len(competitors[shop])} máy tách được cấu hình")
        except Exception as e:  # một shop lỗi không chặn các shop khác
            failed.append(shop)
            print(f"::error::{shop}: {str(e)[:200]}")

    matches = build_matches(tnc, competitors, now)
    by_level = Counter((m["competitor"], m["level"]) for m in matches)
    priced = sum(1 for t in tnc if t["price"])
    print(f"So khớp ({priced} máy TNC có giá):", dict(by_level))

    if args.dry:
        by_id = {c["shop_id"]: c for cs in competitors.values() for c in cs}
        tnc_by_id = {t["shop_id"]: t for t in tnc}
        for m in [m for m in matches if m["level"] == "exact"][:10]:
            t, c = tnc_by_id[m["tnc_id"]], by_id[m["comp_id"]]
            print(f"  {t['name'][:60]} {t['price'] or 0:,.0f} | {c['name'][:60]} {c['price']:,.0f}")
        return 1 if failed else 0

    from .db import get_client

    client = get_client()
    rows = [to_db_row(r, now) for r in tnc + [c for cs in competitors.values() for c in cs]]
    for i in range(0, len(rows), 500):
        client.table("pc_builds").upsert(rows[i:i + 500], on_conflict="shop,shop_id").execute()
    # Ghi lại so khớp của các đối thủ lấy được lượt này; đối thủ lỗi giữ nguyên kết quả cũ.
    for shop in competitors:
        client.table("pc_build_matches").delete().eq("competitor", shop).execute()
    for i in range(0, len(matches), 500):
        client.table("pc_build_matches").insert(matches[i:i + 500]).execute()
    print(f"Đã ghi {len(rows)} máy bộ, {len(matches)} cặp so khớp")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
