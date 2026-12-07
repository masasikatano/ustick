"""latest.json スキーマのテスト。"""

import os
import time

from src.update import build_payload, load_sector_cache, save_sector_cache, sector_refresh_targets

RECORDS = [
    {"ticker": "AAPL", "name": "Apple Inc. Common Stock", "exchange": "NASDAQ",
     "fields": {"Symbol": "AAPL", "Security Name": "Apple Inc. Common Stock"}},
    {"ticker": "XOM", "name": "Exxon Mobil Corporation Common Stock", "exchange": "NYSE",
     "fields": {"ACT Symbol": "XOM", "Security Name": "Exxon Mobil Corporation Common Stock"}},
    {"ticker": "ZZZZ", "name": "取得対象外銘柄 Common Stock", "exchange": "NYSE",
     "fields": {"ACT Symbol": "ZZZZ", "Security Name": "取得対象外銘柄 Common Stock"}},
]

# 価格は「ティッカー → {close, change_pct, volume, as_of, sector, avg_volume_20d, rvol}」
PRICES = {
    "AAPL": {"close": 255.0, "change_pct": round((255.0 / 250.0 - 1) * 100, 3),
             "volume": 1200, "as_of": "2026-10-23", "sector": "Technology",
             "avg_volume_20d": 1000.0, "rvol": 1.2},
    "XOM": {"close": 120.0, "change_pct": None,
            "volume": None, "as_of": "2026-10-23", "sector": None,
            "avg_volume_20d": None, "rvol": None},
}


def test_schema():
    p = build_payload(RECORDS, PRICES)
    assert p["reference"] is True
    assert p["count"] == 3
    by_ticker = {i["ticker"]: i for i in p["items"]}
    aapl = by_ticker["AAPL"]
    assert aapl["exchange"] == "NASDAQ"
    assert aapl["sector"] == "Technology"
    assert aapl["price"]["close"] == 255.0
    assert abs(aapl["price"]["change_pct"] - round((255.0 / 250.0 - 1) * 100, 3)) < 1e-9
    # 日次バーは latest.json に含めない
    assert "bars" not in aapl
    # セクター未取得は「未分類」
    assert by_ticker["XOM"]["sector"] == "未分類"
    # 価格未取得も行を残し price=None
    miss = by_ticker["ZZZZ"]
    assert miss["price"] is None
    assert miss["sector"] == "未分類"
    # セクタータブ集計（銘柄数順）
    cats = [(c["id"], c["count"]) for c in p["categories"]]
    assert dict(cats)["Technology"] == 1
    assert dict(cats)["未分類"] == 2
    counts = [n for _, n in cats]
    assert counts == sorted(counts, reverse=True)
    assert p["reference_date"] == "2026-10-23"
    # 価格オブジェクトは avg_volume_20d・rvol を持ち、日次バーは持たない
    assert aapl["price"]["avg_volume_20d"] == 1000.0
    assert aapl["price"]["rvol"] == 1.2
    assert by_ticker["XOM"]["price"]["avg_volume_20d"] is None
    assert by_ticker["XOM"]["price"]["rvol"] is None
    # 旧形式（新キーなし）も None 補完される
    p2 = build_payload(RECORDS[:1], {"AAPL": {"close": 255.0, "change_pct": 1.0,
                                              "volume": 1200, "as_of": "2026-10-23",
                                              "sector": "Technology"}})
    assert p2["items"][0]["price"]["avg_volume_20d"] is None
    assert p2["items"][0]["price"]["rvol"] is None
    # 免責表現は USD を明記
    assert "USD" in p["reference_note"]
    assert "2026-10-23" in p["reference_note"]
    # 詳細ページ用の sections は持たない
    assert "sections" not in p


def test_no_prices():
    p = build_payload(RECORDS, {})
    assert p["with_price_count"] == 0
    assert all(i["price"] is None for i in p["items"])
    assert all(i["sector"] == "未分類" for i in p["items"])
    assert p["reference_date"] is None


def test_sector_cache_roundtrip(tmp_path):
    # キャッシュの保存・読み込み。なければ空 dict
    path = tmp_path / "sectors.json"
    assert load_sector_cache(path) == {}
    save_sector_cache({"AAPL": "Technology"}, path)
    assert load_sector_cache(path) == {"AAPL": "Technology"}
    # 壊れたファイルでも空 dict（更新が止まらない）
    path.write_text("not json", encoding="utf-8")
    assert load_sector_cache(path) == {}


def test_sector_refresh_targets(tmp_path):
    tickers = ["AAPL", "NEW"]
    cache = {"AAPL": "Technology"}
    # キャッシュなし → 全件取得
    assert sector_refresh_targets(tickers, {}, tmp_path / "missing.json") == tickers
    # 新鮮なキャッシュ → 未収録の新規上場分のみ
    fresh = tmp_path / "fresh.json"
    save_sector_cache(cache, fresh)
    assert sector_refresh_targets(tickers, cache, fresh) == ["NEW"]
    assert sector_refresh_targets(tickers, {**cache, "NEW": "Energy"}, fresh) == []
    # 7日以上古いキャッシュ → 全件取り直し
    old = tmp_path / "old.json"
    save_sector_cache(cache, old)
    eight_days = time.time() - 8 * 86400
    os.utime(old, (eight_days, eight_days))
    assert sector_refresh_targets(tickers, cache, old) == tickers
