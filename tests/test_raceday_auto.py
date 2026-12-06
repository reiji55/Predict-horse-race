"""scripts/raceday_auto.py の判断（手元の Mac の launchd から動かす開催日の作業）。ChatGPT レビュー PR #60。"""
from __future__ import annotations

import datetime
import multiprocessing
import time
from pathlib import Path

import pytest

from scripts import raceday_auto as ra

DAY = datetime.date(2026, 12, 6)


def _t(hhmm: str, day: int = 6) -> datetime.datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime.datetime(2026, 12, day, h, m, tzinfo=ra.JST)


def _run(created_utc: str, status: str = "in_progress") -> dict:
    return {"createdAt": created_utc, "status": status}


def test_today_main_races_picks_only_todays_11r() -> None:
    names = ["20261206-chukyo-11.json", "20261206-hanshin-11.json", "20261206-hanshin-10.json",
             "20261205-nakayama-11.json", "20261206-nakayama-11.json"]
    assert ra.today_main_races(names, DAY) == ["20261206-chukyo-11", "20261206-hanshin-11", "20261206-nakayama-11"]


def test_odds_live_state_needs_a_run_that_targets_today() -> None:
    now = _t("08:30")
    lists_today = [_t("08:12")]
    # 前日の定時実行が今日 02:09 に作られて動いているだけ（今日の一覧はその後に書かれていない）→ 起動する
    assert ra.odds_live_state([_run("2026-12-05T17:09:24Z")], [], now) == "dispatch"
    # 今日のレース一覧が、実行中の実行の開始より後に書かれている → 動いている
    assert ra.odds_live_state([_run("2026-12-05T23:10:00Z")], lists_today, now) == "running"
    # 今日作られた実行でも、失敗・取消・終了なら起動する
    for st in ("completed",):
        assert ra.odds_live_state([_run("2026-12-05T23:10:00Z", st)], lists_today, now) == "dispatch"
    # 今日作られた実行でも、一覧がその実行より前のもの（古い対象日の続き）なら起動する
    assert ra.odds_live_state([_run("2026-12-05T23:00:00Z")], [_t("07:40")], now) == "dispatch"
    # 作られたばかりで一覧がまだ → 重ねて起動しない（次の枠で確かめ直す）
    assert ra.odds_live_state([_run("2026-12-05T23:25:00Z", "queued")], [], now) == "starting"
    assert ra.odds_live_state([], [], now) == "dispatch"


def test_ticket_needed() -> None:
    snap = {"pre_race": True, "frozen_at": "2026-12-06T10:39:33+09:00"}
    post = _t("15:40")
    assert ra.ticket_needed(snap, None, _t("10:45"), post) is None
    assert ra.ticket_needed(snap, None, _t("10:05"), post) == "frozen_at_inconsistent"   # 凍結が今より後
    assert ra.ticket_needed({**snap, "frozen_at": "2026-12-06T15:41:00+09:00"}, None, _t("16:00"), post) \
        == "frozen_at_inconsistent"
    assert ra.ticket_needed(snap, {"pinned": {"frozen_at": "2026-12-06T10:39:33+09:00"}}, _t("13:05"), post) \
        == "same_freeze_already_recorded"
    newer = {**snap, "frozen_at": "2026-12-06T12:54:00+09:00"}
    assert ra.ticket_needed(newer, {"pinned": {"frozen_at": "2026-12-06T10:39:33+09:00"}}, _t("13:05"), post) is None
    assert ra.ticket_needed(snap, None, _t("15:30"), post) == "too_close_to_post"
    assert ra.ticket_needed({**snap, "pre_race": False}, None, _t("10:45"), post) == "not_pre_race"
    assert ra.ticket_needed(snap, None, _t("10:45"), None) == "post_unknown"


def test_scratched_from_odds_is_fail_closed() -> None:
    entries = [1, 2, 3]
    ok = {1: {"win_odds": 2.5, "popularity": 1}, 2: {"win_odds": 8.0, "popularity": 2}, 3: {"win_odds": 12.0}}
    assert ra.scratched_from_odds(entries, ok, True) == []                                   # 取消なし（確認済み）
    assert ra.scratched_from_odds(entries, {**ok, 2: {"win_odds": None, "popularity": 9999}}, True) == [2]
    assert ra.scratched_from_odds(entries, {**ok, 3: {"win_odds": None}}, True) == [3]
    assert ra.scratched_from_odds(entries, ok, False) is None                                # 表が使えない
    assert ra.scratched_from_odds(entries, {}, True) is None                                 # 表が空
    assert ra.scratched_from_odds(entries, {1: ok[1], 2: ok[2]}, True) is None               # 出走馬が表に無い
    assert ra.scratched_from_odds(entries, {**ok, 4: {"win_odds": 50.0}}, True) is None      # 表に知らない馬番


def test_post_at() -> None:
    assert ra.post_at("20261206-chukyo-11", "15:40") == _t("15:40")
    assert ra.post_at("20261206-chukyo-11", None) is None
    assert ra.post_at("20261206-chukyo-11", "") is None


def _hold(lock: str, ready, release) -> None:
    ra.LOCK = Path(lock)
    with ra.locked():
        ready.set()
        release.wait(10)


def test_jobs_never_run_at_the_same_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = tmp_path / "auto.lock"
    monkeypatch.setattr(ra, "LOCK", lock)
    monkeypatch.setattr(ra, "LOCK_WAIT", datetime.timedelta(seconds=1))
    ctx = multiprocessing.get_context("fork")
    ready, release = ctx.Event(), ctx.Event()
    other = ctx.Process(target=_hold, args=(str(lock), ready, release))
    other.start()
    try:
        assert ready.wait(5)
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="ロック"):
            with ra.locked():
                pass
        assert time.monotonic() - started >= 1
    finally:
        release.set()
        other.join(5)
    with ra.locked():   # 先の作業が終われば取れる
        pass
