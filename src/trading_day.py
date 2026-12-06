"""取引日バーの完了判定（Yahoo / Stooq 共用）。

取引日 d のバーは、その取引日の通常取引終了 16:00 ET を過ぎていれば「完了」とする。
実行時刻 now を America/New_York に変換して判定する。

- now の ET 日付 > d → 完了
- now の ET 日付 == d かつ ET 時刻 >= 16:00 → 完了
- それ以外（当日の通常取引終了前、または未来日付のバー）→ 未完了として除外

夜間セッション（21:00〜24:00 ET の約定が翌取引日扱い）で立ちうる未来日付バーも
明示的に除外対象に含める。休場日カレンダーは持たない。
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
CLOSE_HOUR = 16


def et_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc).astimezone(ET)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(ET)


def is_completed_trade_date(trade_date: date, now: datetime | None = None) -> bool:
    """取引日 trade_date のバーが now 時点で完了しているかを返す。"""
    et = et_now(now)
    today = et.date()
    if trade_date > today:
        return False
    if trade_date < today:
        return True
    return et.hour >= CLOSE_HOUR


def trade_date_from_timestamp(ts: int | float) -> date:
    """Yahoo chart バーの timestamp（通常取引開始 09:30 ET）から取引日（ET 日付）を導出する。"""
    return datetime.fromtimestamp(ts, ET).date()
