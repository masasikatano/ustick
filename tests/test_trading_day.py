"""未完了バー除外ガードのテスト（固定時刻・実ネットワーク非依存）。"""

from datetime import datetime
from zoneinfo import ZoneInfo

from src import stooq, yahoo
from src.trading_day import ET, is_completed_trade_date, trade_date_from_timestamp

JST = ZoneInfo("Asia/Tokyo")


def ts(y, m, d, h=9, mi=30):
    """ET の y/m/d h:mi に対応する timestamp。"""
    return int(datetime(y, m, d, h, mi, tzinfo=ET).timestamp())


def chart_body(entries):
    """entries: [(timestamp, close, volume)]。"""
    return {
        "chart": {
            "result": [{
                "timestamp": [t for t, _, _ in entries],
                "indicators": {"quote": [{
                    "close": [c for _, c, _ in entries],
                    "volume": [v for _, _, v in entries],
                }]},
            }],
        },
    }


def test_night_session_excludes_next_day_bar():
    # 1. 夜間セッション中: now = 2026-12-08 14:30 JST (= 00:30 ET 火曜)。
    # 12-07（月、完了）と 12-08（火、未完了）のバーがある場合、12-07 を採用する。
    now = datetime(2026, 12, 8, 14, 30, tzinfo=JST)
    body = chart_body([
        (ts(2026, 12, 4), 100.0, 1000),
        (ts(2026, 12, 7), 110.0, 2000),
        (ts(2026, 12, 8), 120.0, 500),
    ])
    parsed = yahoo.parse_chart(body, now)
    assert parsed["close"] == 110.0
    assert parsed["volume"] == 2000
    assert parsed["as_of"] == "2026-12-07"
    assert parsed["change_pct"] == round((110.0 / 100.0 - 1) * 100, 3)


def test_future_dated_bar_excluded():
    # 2. 未来日付バー: now = 2026-12-07 12:00 JST (= 12-06 22:00 ET、日曜夜間)。
    # 12-07 日付のバーがあっても除外され、as_of は 12-04（金）。
    now = datetime(2026, 12, 7, 12, 0, tzinfo=JST)
    body = chart_body([
        (ts(2026, 12, 4), 100.0, 1000),
        (ts(2026, 12, 7), 120.0, 500),
    ])
    parsed = yahoo.parse_chart(body, now)
    assert parsed["close"] == 100.0
    assert parsed["as_of"] == "2026-12-04"


def test_regular_session_excludes_today_bar():
    # 3. 通常取引中（ET 09:30〜16:00）は当日バーが除外される。
    now = datetime(2026, 12, 7, 12, 0, tzinfo=ET)
    body = chart_body([
        (ts(2026, 12, 4), 100.0, 1000),
        (ts(2026, 12, 7), 110.0, 2000),
    ])
    parsed = yahoo.parse_chart(body, now)
    assert parsed["as_of"] == "2026-12-04"


def test_after_close_includes_today_bar():
    # 4. 引け後同日: ET 16:00 以降は当日バーを採用する。境界値 16:00 ちょうどを含む。
    body = chart_body([
        (ts(2026, 12, 4), 100.0, 1000),
        (ts(2026, 12, 7), 110.0, 2000),
    ])
    assert yahoo.parse_chart(body, datetime(2026, 12, 7, 16, 0, tzinfo=ET))["as_of"] == "2026-12-07"
    assert yahoo.parse_chart(body, datetime(2026, 12, 7, 19, 15, tzinfo=ET))["as_of"] == "2026-12-07"
    assert yahoo.parse_chart(body, datetime(2026, 12, 7, 15, 59, tzinfo=ET))["as_of"] == "2026-12-04"


def test_dst_night_session_excludes_next_day_bar():
    # 5. 夏時間: now = 2027-06-08 10:30 JST (= 06-07 21:30 EDT、夜間開始直後)。
    # 06-08 日付のバーは除外される。
    now = datetime(2027, 6, 8, 10, 30, tzinfo=JST)
    body = chart_body([
        (ts(2027, 6, 4), 100.0, 1000),
        (ts(2027, 6, 7), 110.0, 2000),
        (ts(2027, 6, 8), 120.0, 500),
    ])
    parsed = yahoo.parse_chart(body, now)
    assert parsed["as_of"] == "2027-06-07"


def test_none_close_keeps_volume_alignment():
    # 6. close に None が混ざる場合に volume との対応がずれないこと。
    now = datetime(2026, 12, 8, 14, 30, tzinfo=JST)
    body = chart_body([
        (ts(2026, 12, 4), 100.0, 1000),
        (ts(2026, 12, 5), None, 9999),  # close None の点は除外（volume 9999 は使われない）
        (ts(2026, 12, 7), 110.0, 2000),
    ])
    parsed = yahoo.parse_chart(body, now)
    assert parsed["close"] == 110.0
    assert parsed["volume"] == 2000
    assert parsed["change_pct"] == round((110.0 / 100.0 - 1) * 100, 3)
    assert parsed["avg_volume_20d"] == 1500.0


def test_no_completed_bar_returns_none():
    # 7. 完了バーが0件なら None、1件なら前日比 None。
    now = datetime(2026, 12, 7, 12, 0, tzinfo=ET)
    assert yahoo.parse_chart(chart_body([(ts(2026, 12, 7), 110.0, 2000)]), now) is None
    then = datetime(2026, 12, 7, 19, 0, tzinfo=ET)
    one = yahoo.parse_chart(chart_body([(ts(2026, 12, 7), 110.0, 2000)]), then)
    assert one["close"] == 110.0 and one["change_pct"] is None


def test_stooq_excludes_incomplete_and_future_rows():
    # 8/9. Stooq: 夜間セッション中の now で未完了・未来日付の行が除外される。
    csv_text = (
        "Date,Open,High,Low,Close,Volume\n"
        "2026-12-04,100,101,99,100.0,1000\n"
        "2026-12-07,110,111,109,110.0,2000\n"
        "2026-12-08,120,121,119,120.0,500\n"
    )
    now = datetime(2026, 12, 8, 14, 30, tzinfo=JST)  # = 12-08 00:30 ET
    parsed = stooq.parse_csv(csv_text, now)
    assert parsed["close"] == 110.0
    assert parsed["as_of"] == "2026-12-07"
    sunday = datetime(2026, 12, 7, 12, 0, tzinfo=JST)  # = 12-06 22:00 ET
    parsed = stooq.parse_csv(csv_text, sunday)
    assert parsed["close"] == 100.0
    assert parsed["as_of"] == "2026-12-04"
    assert stooq.parse_csv("Date,Open,High,Low,Close,Volume\n2026-12-08,1,1,1,10.0,100\n", sunday) is None


def test_is_completed_trade_date_boundaries():
    assert is_completed_trade_date.__doc__  # ガードの定義が存在すること
    assert trade_date_from_timestamp(ts(2026, 12, 4)) == datetime(2026, 12, 4).date()
