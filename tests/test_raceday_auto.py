"""scripts/raceday_auto.py（手元の Mac の launchd から動かす開催日の作業）。ChatGPT レビュー PR #60 の2回分。"""
from __future__ import annotations

import datetime
import multiprocessing
import subprocess
import time
from pathlib import Path

import pytest

from scripts import raceday_auto as ra

DAY = datetime.date(2026, 12, 6)


def _t(hhmm: str, day: int = 6) -> datetime.datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime.datetime(2026, 12, day, h, m, tzinfo=ra.JST)


def test_today_main_races_picks_only_todays_11r() -> None:
    names = ["20261206-chukyo-11.json", "20261206-hanshin-11.json", "20261206-hanshin-10.json",
             "20261205-nakayama-11.json", "20261206-nakayama-11.json"]
    assert ra.today_main_races(names, DAY) == ["20261206-chukyo-11", "20261206-hanshin-11", "20261206-nakayama-11"]


# ------------------------------------------------------------------ odds-live

def test_odds_live_running_needs_todays_start_marker_and_recent_progress() -> None:
    now = _t("09:20")
    state, _ = ra.odds_live_state(["7"], {"7": _t("08:10")}, set(), {"7": _t("09:15")}, now)
    assert state == "running"
    # 始まったばかりで観測のコミットはまだ（始まりの印だけ）でも、進みの窓の内なら動いている
    assert ra.odds_live_state(["7"], {"7": _t("08:40")}, set(), {}, now)[0] == "running"


def test_odds_live_is_dispatched_otherwise() -> None:
    now = _t("10:00")
    # 前日を対象にした実行が日をまたいで動いているだけ（今日の始まりの印が無い）
    assert ra.odds_live_state(["5"], {}, set(), {}, now)[0] == "no_healthy_run_for_today"
    # 今日の実行は失敗して終わり、前日対象の別の実行が待ち→実行中になっている：別の実行の進みを証拠にしない
    state, detail = ra.odds_live_state(["9"], {"8": _t("08:10")}, {"8"}, {"8": _t("08:12")}, now)
    assert state == "no_healthy_run_for_today" and detail["9"] == "no_start_marker_for_today"
    # 今日の実行が 08:12 の進みを最後に止まっている
    state, detail = ra.odds_live_state(["8"], {"8": _t("08:10")}, set(), {"8": _t("08:12")}, now)
    assert state == "no_healthy_run_for_today" and detail["8"].startswith("stale_since")
    # 終わりの印がある実行は動いていない
    assert ra.odds_live_state(["8"], {"8": _t("08:10")}, {"8"}, {"8": _t("09:55")}, now)[0] \
        == "no_healthy_run_for_today"
    assert ra.odds_live_state([], {}, set(), {}, now)[0] == "no_active_run"


def test_run_id_is_read_from_the_commit_message() -> None:
    assert ra.RUN_IN_MESSAGE.search("odds-live: 2026-12-06 の記録 (run 47637405169)").group(1) == "47637405169"
    assert ra.RUN_IN_MESSAGE.search("odds-live: 2026-12-06 の記録") is None


# ------------------------------------------------------------------ 券

def test_ticket_needed_separates_normal_skips_from_anomalies() -> None:
    snap = {"pre_race": True, "frozen_at": "2026-12-06T10:39:33+09:00"}
    post = _t("15:40")
    assert ra.ticket_needed(snap, None, _t("10:45"), post) is None
    assert ra.ticket_needed(snap, {"pinned": {"frozen_at": "2026-12-06T10:39:33+09:00"}}, _t("13:05"), post) \
        == "same_freeze_already_recorded"
    newer = {**snap, "frozen_at": "2026-12-06T12:54:00+09:00"}
    assert ra.ticket_needed(newer, {"pinned": {"frozen_at": "2026-12-06T10:39:33+09:00"}}, _t("13:05"), post) is None
    assert ra.ticket_needed(snap, None, _t("15:30"), post) == "too_close_to_post"
    for why in ("same_freeze_already_recorded", "too_close_to_post"):
        assert why in ra.NORMAL_SKIPS
    # 異常（終了コード 1 にする）
    assert ra.ticket_needed(snap, None, _t("10:05"), post) == "frozen_at_inconsistent"     # 凍結が今より後
    assert ra.ticket_needed({**snap, "frozen_at": "2026-12-06T15:41:00+09:00"}, None, _t("16:00"), post) \
        == "frozen_at_inconsistent"
    assert ra.ticket_needed({**snap, "pre_race": False}, None, _t("10:45"), post) == "not_pre_race"
    assert ra.ticket_needed(snap, None, _t("10:45"), None) == "post_unknown"
    for why in ("frozen_at_inconsistent", "not_pre_race", "post_unknown"):
        assert why not in ra.NORMAL_SKIPS


def test_can_send_rechecks_the_clock_against_post() -> None:
    post = _t("15:40")
    assert ra.can_send(post, _t("15:30"))
    assert ra.can_send(post, _t("15:35"))
    assert not ra.can_send(post, _t("15:36"))
    assert not ra.can_send(post, _t("15:41"))


def test_send_race_does_not_push_near_post(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """commit・push の直前に時計を見直し、発走に近ければ送らない（遅れて動いたとき）。"""
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout
    git("init", "-q", "-b", "main")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "root")
    (tmp_path / "rec.json").write_text("{}")
    clock = iter([_t("15:20"), _t("15:37")])          # 1回目（commit の前）は間に合う、push の前に遅れた
    monkeypatch.setattr(ra, "now_jst", lambda: next(clock))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.invalid")
    assert ra.send_race(tmp_path, "rec.json", _t("15:40"), "m") is None
    assert git("log", "--format=%s").split() == ["root"]     # commit は取り消し、push もしていない
    monkeypatch.setattr(ra, "now_jst", lambda: _t("15:36"))
    assert ra.send_race(tmp_path, "rec.json", _t("15:40"), "m") is None   # 始めから近ければ commit もしない


def test_post_at() -> None:
    assert ra.post_at("20261206-chukyo-11", "15:40") == _t("15:40")
    assert ra.post_at("20261206-chukyo-11", None) is None
    assert ra.post_at("20261206-chukyo-11", "") is None


# ------------------------------------------------------------------ 排他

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


def test_v1_is_not_automated() -> None:
    """取消を公式に確かめる手段が無いので、scenario-frame/v1 は自動では作らない（rule_v1 §2.4–5）。"""
    assert "v1" not in ra.COMMANDS
