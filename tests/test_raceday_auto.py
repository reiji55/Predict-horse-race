"""scripts/raceday_auto.py の判断（手元の Mac の launchd から動かす開催日の作業）。"""
from __future__ import annotations

import datetime

from scripts import raceday_auto as ra

DAY = datetime.date(2026, 12, 6)


def _t(hhmm: str) -> datetime.datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime.datetime(2026, 12, 6, h, m, tzinfo=ra.JST)


def test_today_main_races_picks_only_todays_11r() -> None:
    names = ["20261206-chukyo-11.json", "20261206-hanshin-11.json", "20261206-hanshin-10.json",
             "20261205-nakayama-11.json", "20261206-nakayama-11.json"]
    assert ra.today_main_races(names, DAY) == ["20261206-chukyo-11", "20261206-hanshin-11", "20261206-nakayama-11"]


def test_odds_live_ran_today_uses_jst_dates() -> None:
    # 2026-12-05T17:09Z は 12/6 02:09 JST（前日の定時実行の遅れ）。今日の分として数える
    assert ra.odds_live_ran_today([{"createdAt": "2026-12-05T17:09:24Z"}], DAY)
    assert not ra.odds_live_ran_today([{"createdAt": "2026-12-05T12:00:00Z"}], DAY)   # 12/5 21:00 JST
    assert ra.odds_live_ran_today([{"createdAt": "2026-12-06T01:35:10Z"}], DAY)
    assert not ra.odds_live_ran_today([], DAY)


def test_ticket_needed() -> None:
    snap = {"pre_race": True, "frozen_at": "2026-12-06T10:39:33+09:00"}
    post = _t("15:40")
    assert ra.ticket_needed(snap, None, _t("10:05"), post) is None
    assert ra.ticket_needed(snap, {"pinned": {"frozen_at": "2026-12-06T10:39:33+09:00"}}, _t("13:05"), post) \
        == "same_freeze_already_recorded"
    newer = {**snap, "frozen_at": "2026-12-06T12:54:00+09:00"}
    assert ra.ticket_needed(newer, {"pinned": {"frozen_at": "2026-12-06T10:39:33+09:00"}}, _t("13:05"), post) is None
    assert ra.ticket_needed(snap, None, _t("15:30"), post) == "too_close_to_post"
    assert ra.ticket_needed({**snap, "pre_race": False}, None, _t("10:05"), post) == "not_pre_race"
    assert ra.ticket_needed(snap, None, _t("10:05"), None) == "post_unknown"


def test_post_at() -> None:
    assert ra.post_at("20261206-chukyo-11", "15:40") == _t("15:40")
    assert ra.post_at("20261206-chukyo-11", None) is None
    assert ra.post_at("20261206-chukyo-11", "") is None
