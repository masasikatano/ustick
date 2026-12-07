"""Yahoo Finance から終値・前日比（価格）とセクターを取得する（主データソース）。

価格エンドポイント: https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=1mo
米国株のためティッカーは接尾辞なし（ティッカーの "." は Yahoo 形式の "-" に置換）。
価格はスレッドプールで並列取得する（ワーカー数は MAX_WORKERS）。

セクターエンドポイント: https://query1.finance.yahoo.com/v10/finance/quoteSummary/{symbol}?modules=assetProfile
（chart レスポンスにはセクターが含まれないため別途取得する。
クッキー（fc.yahoo.com）＋ crumb（/v1/test/getcrumb）が必要。未取得時は sector=None）
セクターは日々変わらないため価格と分離し、呼び出し側でキャッシュして週1回程度更新する。

終値・前日比は close 配列の最後の2点から自前で算出する
（(P_n/P_{n-1}-1)*100。spec.md の定義と一致させるため
meta.regularMarketChangePercent は使わない）。
出来高は indicators.quote の volume 配列から、close と同じ最終ポイントの値を採用する
（最終点が None の場合は直近の有効値にフォールバック）。

取得失敗した銘柄は戻り値に含めず、呼び出し側で Stooq →「データなし」とする。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests

from src.trading_day import is_completed_trade_date, trade_date_from_timestamp

log = logging.getLogger("yahoo")

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
PROFILE_URL = "https://query1.finance.yahoo.com/v10/finance/quoteSummary/{symbol}"
COOKIE_URL = "https://fc.yahoo.com"
CRUMB_URL = "https://query1.finance.yahoo.com/v1/test/getcrumb"
REQUEST_INTERVAL = 0.1  # 同一ワーカー内のリクエスト間隔（秒）
RETRIES = 3
# 並列ワーカー数。4,700 銘柄 × 価格1リクエストを分散し、数十分で終わらせる。
# USTICK_WORKERS 環境変数で上書き可。
MAX_WORKERS = max(1, int(os.environ.get("USTICK_WORKERS", "16")))

# Yahoo で取得を除外する銘柄コード（必要になったらここに追加。
# 恒常的に Yahoo から取得失敗する銘柄はこれで省き、Stooq フォールバックで埋める）
YAHOO_EXCLUDE: set[str] = set()

HEADERS = {"User-Agent": "Mozilla/5.0"}


def symbol(ticker: str) -> str:
    """ティッカーを Yahoo 形式に変換する（BRK.B → BRK-B。日本株の .T は付けない）。"""
    return ticker.replace(".", "-")


def parse_chart(data: dict, now: datetime | None = None) -> dict | None:
    """chart API レスポンスから終値・前日比・出来高・基準日・平均出来高・RVol を算出する。

    close 配列の最後の2点から (P_n/P_{n-1}-1)*100 を計算する。
    未完了の取引日バー（当日の通常取引終了 16:00 ET 前、または未来日付）は除外する。
    出来高は (timestamp, close, volume) の組で扱い、最終バーの volume を採用し、
    最終バーが None の場合は直近の有効値にフォールバックする。
    avg_volume_20d は出来高の直近20営業日の有効値の平均（有効値がなければ None）。
    rvol は volume / avg_volume_20d（算出不可は None）。
    as_of は採用した最終バーの取引日（ET 基準）。完了バーがなければ None を返す。
    now が None の場合は現在時刻（UTC）を使う。
    """
    try:
        result = data["chart"]["result"][0]
        quote = result["indicators"]["quote"][0]
        closes = quote["close"]
        volumes = quote.get("volume")
        timestamps = result["timestamp"]
    except (KeyError, IndexError, TypeError):
        return None
    vols = list(volumes) if volumes else [None] * len(closes)
    triples = [
        (ts, c, v)
        for ts, c, v in zip(timestamps, closes, vols)
        if c is not None and is_completed_trade_date(trade_date_from_timestamp(ts), now)
    ]
    if not triples:
        return None
    last_ts, last_close, last_vol = triples[-1]
    change_pct = None
    if len(triples) >= 2:
        prev = triples[-2][1]
        if prev:
            change_pct = round((last_close / prev - 1) * 100, 3)
    volume = None
    for _, _, v in reversed(triples):
        if v is not None:
            volume = int(v)
            break
    avg_volume_20d = None
    valid = [int(v) for _, _, v in triples if v is not None]
    tail = valid[-20:]
    if tail:
        avg_volume_20d = float(sum(tail) / len(tail))
    rvol = None
    if volume is not None and avg_volume_20d:
        rvol = round(volume / avg_volume_20d, 2)
    return {
        "close": float(last_close),
        "change_pct": change_pct,
        "volume": volume,
        "as_of": trade_date_from_timestamp(last_ts).isoformat(),
        "avg_volume_20d": avg_volume_20d,
        "rvol": rvol,
    }


def parse_profile(data: dict) -> str | None:
    """quoteSummary レスポンスからセクター名を取り出す。取得できなければ None。"""
    try:
        profile = data["quoteSummary"]["result"][0]["assetProfile"]
        sector = profile.get("sector")
        return str(sector) if sector else None
    except (KeyError, IndexError, TypeError):
        return None


class _CrumbClient:
    """Yahoo のクッキー＋crumb を 1 回だけ取得して使い回す。"""

    def __init__(self, session: requests.Session) -> None:
        self.session = session
        self.crumb: str | None = None
        self.failed = False

    def get(self) -> str | None:
        if self.failed:
            return None
        if self.crumb is not None:
            return self.crumb
        try:
            self.session.get(COOKIE_URL, timeout=30)  # 404 でも Set-Cookie される
            res = self.session.get(CRUMB_URL, timeout=30)
            res.raise_for_status()
            crumb = res.text.strip()
            if not crumb or "<" in crumb:
                raise ValueError("unexpected crumb body")
            self.crumb = crumb
            return crumb
        except Exception as e:
            log.warning("Yahoo crumb 取得失敗（セクター未取得で継続）: %s", e)
            self.failed = True
            return None


def _fetch_one(ticker: str, session: requests.Session, crumb: _CrumbClient,
               retries: int = RETRIES) -> dict | None:
    """価格のみ取得する（セクターは含めない。セクターは fetch_sectors で別途取得）。"""
    url = CHART_URL.format(symbol=symbol(ticker))
    delay = 2.0
    last: Exception | None = None
    for attempt in range(retries):
        try:
            res = session.get(url, params={"interval": "1d", "range": "1mo"}, timeout=30)
            res.raise_for_status()
            parsed = parse_chart(res.json())
            if parsed is None:
                raise ValueError("no data")
            parsed["sector"] = None
            return parsed
        except Exception as e:
            last = e
            if attempt < retries - 1:
                time.sleep(delay)
                delay *= 2
    log.warning("Yahoo 取得失敗: %s (%s)", ticker, last)
    return None


def _fetch_sector(ticker: str, session: requests.Session, crumb: _CrumbClient) -> str | None:
    key = crumb.get()
    if key is None:
        return None
    try:
        res = session.get(PROFILE_URL.format(symbol=symbol(ticker)),
                          params={"modules": "assetProfile", "crumb": key}, timeout=30)
        res.raise_for_status()
        return parse_profile(res.json())
    except Exception as e:
        log.debug("セクター取得失敗: %s (%s)", ticker, e)
        return None


def _thread_session() -> tuple[requests.Session, _CrumbClient]:
    """ワーカー毎の Session＋crumb を作る（Session はスレッドセーフでないため）。"""
    session = requests.Session()
    session.headers.update(HEADERS)
    return session, _CrumbClient(session)


def fetch_prices(tickers: list[str], session: requests.Session | None = None) -> dict[str, dict]:
    """ティッカーごとの終値・前日比・出来高を取得する（セクターは含めない）。

    スレッドプールで並列取得する。session 指定時は従来通り逐次取得する
    （テスト用）。戻り値の各 price の "sector" は None（呼び出し側で統合）。

    戻り値: { "ティッカー": {"close": float, "change_pct": float|None,
             "volume": int|None, "as_of": "YYYY-MM-DD", "sector": None,
             "avg_volume_20d": float|None, "rvol": float|None}, ... }
    取得失敗・除外銘柄は戻り値に含めない（呼び出し側で Stooq →「データなし」扱い）。
    """
    targets = [t for t in tickers if t not in YAHOO_EXCLUDE]
    out: dict[str, dict] = {}
    if session is not None:
        crumb = _CrumbClient(session)
        for ticker in targets:
            price = _fetch_one(ticker, session, crumb)
            if price is not None:
                out[ticker] = price
            time.sleep(REQUEST_INTERVAL)
        log.info("Yahoo Finance: %s/%s 銘柄の価格を取得", len(out), len(tickers))
        return out

    local = threading.local()

    def worker(ticker: str) -> tuple[str, dict | None]:
        sess = getattr(local, "session", None)
        if sess is None:
            sess, local.crumb = _thread_session()
            local.session = sess
        price = _fetch_one(ticker, sess, local.crumb)
        time.sleep(REQUEST_INTERVAL)
        return ticker, price

    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(targets) or 1)) as pool:
        for ticker, price in pool.map(worker, targets):
            if price is not None:
                out[ticker] = price
    log.info("Yahoo Finance: %s/%s 銘柄の価格を取得", len(out), len(tickers))
    return out


def fetch_sectors(tickers: list[str], session: requests.Session | None = None) -> dict[str, str]:
    """ティッカーごとのセクターのみ取得する（並列。取得できた銘柄だけ返す）。

    価格取得と分離し、週1回程度の更新＋結果キャッシュと組み合わせて使う。
    """
    targets = [t for t in tickers if t not in YAHOO_EXCLUDE]
    out: dict[str, str] = {}
    if session is not None:
        crumb = _CrumbClient(session)
        for ticker in targets:
            sector = _fetch_sector(ticker, session, crumb)
            if sector:
                out[ticker] = sector
            time.sleep(REQUEST_INTERVAL)
        log.info("Yahoo セクター: %s/%s 銘柄を取得", len(out), len(tickers))
        return out

    local = threading.local()

    def worker(ticker: str) -> tuple[str, str | None]:
        sess = getattr(local, "session", None)
        if sess is None:
            sess, local.crumb = _thread_session()
            local.session = sess
        sector = _fetch_sector(ticker, sess, local.crumb)
        time.sleep(REQUEST_INTERVAL)
        return ticker, sector

    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(targets) or 1)) as pool:
        for ticker, sector in pool.map(worker, targets):
            if sector:
                out[ticker] = sector
    log.info("Yahoo セクター: %s/%s 銘柄を取得", len(out), len(tickers))
    return out
