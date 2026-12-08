"""Đồng bộ giá MÁY BỘ và so theo cấu hình (xem pc_builds.py).

  * TNC: API getProduct.php (TNC_PRODUCT_API_KEY).
  * Phong Vũ: API danh sách của trang https://phongvu.vn/c/may-tinh-de-ban-phong-vu
    (discovery.tekoapis.com, chính trang web gọi khi cuộn xuống; không phải API công khai), 40 máy mỗi trang.
  * Hoàng Hà PC: 7 danh mục máy bộ HHPC, danh sách lấy bằng trình duyệt (Playwright) qua JS của trang;
    SSD không có trong tên nên đọc thêm trang chi tiết. Bỏ máy kèm màn hình.
  * An Phát: HTML 3 danh mục máy bộ PCAP (văn phòng, đồ họa/workstation, gaming), ?page=N, 30 máy mỗi trang.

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
    if "workstation" in n or "máy trạm" in n or (cfg.gpu and re.match(r"(t\d|a\d|quadro|rtxpro)", cfg.gpu)):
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
    if not rows:  # API đổi -> báo lỗi để giữ kết quả cũ, không xóa so khớp của Phong Vũ
        raise RuntimeError("không đọc được máy nào (API đổi?)")
    return list(rows.values())


ANPHAT = "An Phát"
ANPHAT_BASE = "https://www.anphatpc.com.vn"
# Danh mục máy bộ PCAP của An Phát (brand=271), mỗi trang 30 máy, phân trang bằng ?page=N
ANPHAT_CATEGORIES = (
    "/pcap-may-tinh-an-phat.html?brand=271",
    "/pcap-do-hoaworkstation_dm1859.html?brand=271",
    "/pcap-gaming.html?brand=271",
)
_ANPHAT_ITEM_RE = re.compile(r"""<div class='p-item[^']*' data-id="(\d+)">(.*?)(?=<div class='p-item|<div class="paging|$)""", re.S)
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def parse_anphat_list(page_html: str) -> list[dict]:
    """Tách máy từ HTML trang danh mục An Phát. Giá "Liên hệ"/0 -> price None."""
    import html as _html

    rows = []
    for item_id, block in _ANPHAT_ITEM_RE.findall(page_html):
        m_name = re.search(r'<a href="([^"]+)" class="p-name">\s*(?:<h3>)?(.*?)(?:</h3>)?\s*</a>', block, re.S)
        if not m_name:
            continue
        name = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", "", m_name.group(2)))).strip()
        m_price = re.search(r'<span class="p-price">\s*([\d.]+)\s*đ', block)
        price = float(m_price.group(1).replace(".", "")) if m_price else 0
        href = m_name.group(1)
        rows.append({
            "shop": ANPHAT,
            "shop_id": item_id,
            "name": name,
            "price": price or None,
            "stock": None,
            "url": href if href.startswith("http") else ANPHAT_BASE + href,
            "config": pb.parse_config(name),
        })
    return rows


def fetch_anphat() -> list[dict]:
    import httpx

    rows: dict[str, dict] = {}
    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": _UA}) as client:
        for path in ANPHAT_CATEGORIES:
            for page in range(1, 30):
                r = client.get(f"{ANPHAT_BASE}{path}&page={page}")
                r.raise_for_status()
                items = parse_anphat_list(r.text)
                if not items:
                    break
                for it in items:
                    if it["config"].complete:
                        rows.setdefault(it["shop_id"], it)
    if not rows:
        raise RuntimeError("không đọc được máy nào (trang đổi giao diện?)")
    return list(rows.values())


HOANGHA = "Hoàng Hà PC"
HOANGHA_BASE = "https://hoanghapc.vn"
# Các danh mục máy bộ HHPC (trùng máy giữa danh mục được gộp theo productId)
HOANGHA_CATEGORIES = ("may-tinh-van-phong", "pc-gaming", "pc-do-hoa", "pc-gia-re",
                      "pc-ai-tri-tue-nhan-tao", "mini-pc-ai", "pc-dep")
# Danh sách sản phẩm chỉ lấy được qua Hura.Ajax (JS của chính trang, giống nút "Xem thêm"),
# gọi thẳng get_json.php bị từ chối -> mở trang bằng trình duyệt thật rồi gọi trong trang.
# Module là biến const của trang (không nằm trên window), nên kiểm tra bằng typeof.
_HOANGHA_LIST_JS = """
async () => {
  const out = [];
  for (let p = 1; p < 30; p++) {
    let j = await Hura.Ajax.getUrl(`/ajax/get_json.php?action=product&action_type=product-list&category=${Module.id}&sort=order&show=30&page=${p}`);
    if (typeof j === 'string') j = JSON.parse(j);
    const list = (j && j.list) || [];
    list.forEach(x => out.push({id: String(x.productId), name: x.productName, price: Number(x.price) || 0,
      quantity: Number(x.quantity) || 0, url: x.productUrl, summary: x.productSummary || ''}));
    if (list.length < 30) break;
  }
  return out;
}
"""


def _plain(html_text: str) -> str:
    import html as _html
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", html_text or ""))).strip()


def hoangha_ssd_from_page(page_html: str) -> int | None:
    """SSD trên trang chi tiết Hoàng Hà: tìm trong phần mô tả máy (từ dòng "CPU :" tới "Đánh giá"),
    dòng đầu tiên có chữ SSD kèm dung lượng. Menu trang có "SSD Samsung"... nhưng không có dung lượng."""
    import html as _html

    body = re.sub(r"<script.*?</script>|<style.*?</style>", "", page_html, flags=re.S)
    lines = [l.strip() for l in _html.unescape(re.sub(r"<[^>]+>", "\n", body)).split("\n") if l.strip()]
    start = next((i for i, l in enumerate(lines) if re.match(r"(?i)cpu\s*:", l)), 0)
    end = next((i for i, l in enumerate(lines) if i > start and l.startswith("Đánh giá và bình luận")), len(lines))
    part = lines[start:end]
    cap = re.compile(r"(?i)(\d+(?:[.,]\d+)?)\s*(gb|tb)\b")
    for i, line in enumerate(part):
        # "SSD: Samsung 990 Pro 1TB" trên cùng một dòng
        m = re.search(r"(?i)\bssd\b[^|\n]{0,60}?(\d+(?:[.,]\d+)?)\s*(gb|tb)\b", line)
        # hoặc tiêu đề "Ổ SSD" rồi vài dòng dưới là "990 Pro 1TB PCIe NVMe 4.0x4"
        if not m and re.fullmatch(r"(?i)(ổ\s*(cứng\s*)?)?ssd\s*:?", line):
            m = next((c for c in (cap.search(l) for l in part[i + 1:i + 4]) if c), None)
        if m and pb._to_gb(m.group(1), m.group(2)) >= 100:
            return pb._ssd_bucket(pb._to_gb(m.group(1), m.group(2)))
    return None


def fetch_hoangha() -> list[dict]:
    import httpx
    from playwright.sync_api import sync_playwright

    raw: dict[str, dict] = {}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(user_agent=_UA)
        for slug in HOANGHA_CATEGORIES:
            page.goto(f"{HOANGHA_BASE}/{slug}", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_function("() => window.Hura && Hura.Ajax && typeof Module !== 'undefined' && Module.id", timeout=30000)
            for it in page.evaluate(_HOANGHA_LIST_JS):
                raw.setdefault(it["id"], it)
        browser.close()
    if not raw:
        raise RuntimeError("không đọc được máy nào (trang đổi giao diện?)")

    rows = []
    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": _UA}) as client:
        for it in raw.values():
            name = re.sub(r"\s+", " ", it["name"] or "").strip()
            if re.search(r"(?i)màn hình", name):  # máy kèm màn hình: giá không so được
                continue
            # Bỏ ngoặc để parse_config đọc cả chuỗi (mô tả có "(2x16GB)" sẽ bị hiểu nhầm là phần cấu hình)
            text = re.sub(r"[()]", " ", f"{name} / {_plain(it['summary'])}")
            cfg = pb.parse_config(text)
            if cfg.cpu and cfg.ram_gb and not cfg.ssd_gb and it["url"]:
                try:
                    r = client.get(HOANGHA_BASE + it["url"])
                    ssd = hoangha_ssd_from_page(r.text) if r.status_code == 200 else None
                except httpx.HTTPError:
                    ssd = None
                if ssd:
                    cfg = pb.parse_config(f"{text} / SSD {ssd}GB")
            if not cfg.complete:
                continue
            rows.append({
                "shop": HOANGHA,
                "shop_id": it["id"],
                "name": name,
                "price": float(it["price"]) or None,
                "stock": it["quantity"],
                "url": HOANGHA_BASE + it["url"] if it["url"] else None,
                "config": cfg,
            })
    return rows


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
    for shop, fetch in ((PHONGVU, fetch_phongvu), (ANPHAT, fetch_anphat), (HOANGHA, fetch_hoangha)):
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
