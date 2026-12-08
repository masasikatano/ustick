"""NASDAQ Trader 銘柄マスタ + Yahoo Finance 価格（Stooq フォールバック）をまとめて docs/data/latest.json に書き出す。"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from src import master, stooq, yahoo

log = logging.getLogger("update")
ROOT = Path(__file__).resolve().parents[1]
JST = ZoneInfo("Asia/Tokyo")

UNCATEGORIZED = "未分類"

# Yahoo セクター名 → GICS 短名への正規化（短い方で統一。holding の sp500_gics.json と突合可能にする）。
# 該当なしの値はそのまま通す。
YAHOO_TO_GICS = {
    "Financial Services": "Financials",
    "Technology": "Information Technology",
    "Healthcare": "Health Care",
    "Consumer Cyclical": "Consumer Discretionary",
    "Basic Materials": "Materials",
    "Consumer Defensive": "Consumer Staples",
}

# holding の GICS 分類のフォールバック（Yahoo で取れない分を補完）。リポジトリ内で保持。
GICS_FALLBACK = ROOT / "data" / "gics_fallback.json"


def normalize_sector(name: str | None) -> str | None:
    if not name:
        return None
    return YAHOO_TO_GICS.get(name, name)


def load_gics_fallback(path: Path | None = None) -> dict[str, str]:
    path = path or GICS_FALLBACK
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except (OSError, ValueError):
        pass
    return {}

# セクターキャッシュ。Yahoo のセクターは日々変わらないため、価格とは分離して
# このファイルに保持し、基本は週1回（＋新規上場分）だけ Yahoo に取りに行く。
SECTOR_CACHE = ROOT / "data" / "sectors.json"
SECTOR_REFRESH_DAYS = 7


def load_dotenv() -> None:
    path = ROOT / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


def build_payload(records: list[dict], prices: dict[str, dict]) -> dict:
    """prices: { "ティッカー": {"close", "change_pct", "volume", "as_of", "sector",
    "avg_volume_20d", "rvol"} }。旧形式（新キーなし）も受け付け None 補完する。
    取得失敗銘柄はキーなし（price=None で行を残す）。"""

    items: list[dict] = []
    as_of_dates: list[str] = []
    for rec in records:
        raw = prices.get(rec["ticker"])
        price = None
        if raw is not None:
            price = {
                "close": raw.get("close"),
                "change_pct": raw.get("change_pct"),
                "volume": raw.get("volume"),
                "as_of": raw.get("as_of"),
                "sector": raw.get("sector"),
                "avg_volume_20d": raw.get("avg_volume_20d"),
                "rvol": raw.get("rvol"),
            }
        item = {
            "ticker": rec["ticker"],
            "name": rec["name"],
            "exchange": rec["exchange"],
            "sector": (price or {}).get("sector") or UNCATEGORIZED,
            "fields": rec["fields"],
            "price": price,
        }
        if price is not None:
            as_of_dates.append(price["as_of"])
        items.append(item)

    # セクタータブは銘柄数順
    counts: dict[str, int] = {}
    for it in items:
        counts[it["sector"]] = counts.get(it["sector"], 0) + 1
    categories = [
        {"id": sec, "title": sec, "count": n}
        for sec, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    ref_date = max(as_of_dates) if as_of_dates else None
    with_price = sum(1 for it in items if it["price"] is not None)
    return {
        "generated_at": datetime.now(JST).isoformat(timespec="seconds"),
        "timezone": "Asia/Tokyo",
        "source": "nasdaq_trader_symboldirectory+yahoo_finance(+stooq fallback)",
        "reference": True,
        "reference_date": ref_date,
        "reference_note": f"参考値（USD, {ref_date}時点）" if ref_date else "参考値（データなし）",
        "categories": categories,
        "count": len(items),
        "with_price_count": with_price,
        "items": items,
    }


def load_sector_cache(path: Path | None = None) -> dict[str, str]:
    """data/sectors.json を読む。なければ空 dict（path 指定で差し替え可・テスト用）。"""
    path = path or SECTOR_CACHE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except (OSError, ValueError):
        pass
    return {}


def save_sector_cache(sectors: dict[str, str], path: Path | None = None) -> None:
    path = path or SECTOR_CACHE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sectors, ensure_ascii=False, sort_keys=True),
                    encoding="utf-8")


def sector_refresh_targets(tickers: list[str], cache: dict[str, str],
                           path: Path | None = None) -> list[str]:
    """今回 Yahoo にセクターを取りに行く銘柄を決める。

    キャッシュ全体が SECTOR_REFRESH_DAYS より古い（or キャッシュなし）場合は全件、
    そうでなければキャッシュにない銘柄（新規上場等）のみ。
    """
    path = path or SECTOR_CACHE
    try:
        age_days = (datetime.now().timestamp() - path.stat().st_mtime) / 86400
    except OSError:
        age_days = float("inf")
    if age_days >= SECTOR_REFRESH_DAYS:
        return list(tickers)
    return [t for t in tickers if t not in cache]


def run() -> dict:
    load_dotenv()
    records = master.load_master()
    tickers = [rec["ticker"] for rec in records]
    prices = yahoo.fetch_prices(tickers)
    # セクターはキャッシュ＋週1回更新で Yahoo へのリクエストを減らす
    cache = load_sector_cache()
    targets = sector_refresh_targets(tickers, cache)
    if targets:
        log.info("セクター更新: %s 銘柄を Yahoo から取得（キャッシュ %s 件）",
                 len(targets), len(cache))
        fetched = yahoo.fetch_sectors(targets)
        cache.update({t: normalize_sector(s) for t, s in fetched.items()})
        save_sector_cache(cache)
    # 既存キャッシュ内の旧 Yahoo 名も GICS 短名へ正規化
    cache = {t: normalize_sector(s) for t, s in cache.items()}
    save_sector_cache(cache)
    # Yahoo キャッシュにない分は holding の GICS 分類で補完
    gics = load_gics_fallback()
    for ticker, sector in gics.items():
        if ticker in tickers and ticker not in cache:
            cache[ticker] = sector
    # Yahoo で取得できなかった銘柄は Stooq の日次CSVで埋める（それも失敗は行を残す）
    missing = [t for t in tickers if t not in prices]
    if missing:
        log.info("Yahoo 未取得 %s 銘柄を Stooq でフォールバック", len(missing))
        for ticker, price in stooq.fetch_prices(tickers=missing).items():
            if ticker in missing:
                prices.setdefault(ticker, price)
    for ticker, price in prices.items():
        price["sector"] = cache.get(ticker)
    return build_payload(records, prices)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    payload = run()
    out = ROOT / "docs" / "data" / "latest.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=None, separators=(",", ":")), encoding="utf-8")
    log.info("wrote %s items=%s with_price=%s ref=%s",
             out, payload["count"], payload["with_price_count"], payload["reference_date"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
