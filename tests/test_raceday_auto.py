"""scripts/raceday_auto.py（手元の Mac の launchd から動かす開催日の作業）。ChatGPT レビュー PR #60 の3回分。"""
from __future__ import annotations

import datetime
import json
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


def test_odds_live_progress_in_the_future_is_not_evidence() -> None:
    now = _t("09:20")
    state, detail = ra.odds_live_state(["7-1"], {"7-1": _t("08:10")}, set(), {"7-1": _t("11:00")}, now)
    assert state == "no_healthy_run_for_today" and detail["7-1"].startswith("progress_in_future")
    assert ra.odds_live_state(["7-1"], {"7-1": _t("08:10")}, set(), {"7-1": _t("09:23")}, now)[0] == "running"


def test_runs_are_told_apart_by_run_id_and_attempt() -> None:
    assert ra.key_in_message("odds-live: 2026-12-06 の記録 (run 47637405169-2)") == "47637405169-2"
    assert ra.key_in_message("odds-live: 2026-12-06 の記録 (run 47637405169)") == "47637405169-1"   # 古い書き方
    assert ra.key_in_message("odds-live: 2026-12-06 の記録") is None
    # 同じ実行のやり直し（attempt 2）は、前の attempt の終わりの印や進みと混ぜない
    now = _t("09:20")
    started = {"7-1": _t("08:10"), "7-2": _t("09:00")}
    assert ra.odds_live_state(["7-2"], started, {"7-1"}, {"7-1": _t("08:40")}, now)[0] == "running"
    assert ra.odds_live_state(["7-2"], {"7-1": _t("08:10")}, set(), {"7-1": _t("09:15")}, now)[0] \
        == "no_healthy_run_for_today"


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
    sha = git("rev-parse", "HEAD").strip()
    assert ra.send_race(tmp_path, "rec.json", _t("15:40"), "m", sha, ["rec.json"])[0] == "near_post"
    assert git("log", "--format=%s").split() == ["root"]     # commit は取り消し、push もしていない
    monkeypatch.setattr(ra, "now_jst", lambda: _t("15:36"))
    assert ra.send_race(tmp_path, "rec.json", _t("15:40"), "m", sha, ["rec.json"])[0] == "near_post"   # commit もしない


def test_record_must_match_the_gate() -> None:
    snap = {"frozen_at": "2026-12-06T12:54:00+09:00"}
    rec = {"race_id": "r", "computed_from": {"rev": "abc"}, "pinned": {"frozen_at": "2026-12-06T12:54:00+09:00"},
           "post_at": "2026-12-06T15:20:00+09:00"}
    assert ra.record_mismatch(rec, "r", "abc", snap, _t("15:20")) == []
    assert ra.record_mismatch(rec, "r", "def", {"frozen_at": "2026-12-06T13:20:00+09:00"}, _t("15:45")) \
        == ["computed_from.rev", "pinned.frozen_at", "post_at"]
    assert ra.record_mismatch(rec, "s", "abc", snap, _t("15:20")) == ["race_id"]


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


# ------------------------------------------------------------------ 券の作業全体（Git の競合を含む）

CHUKYO, HANSHIN, NAKAYAMA = "20261206-chukyo-11", "20261206-hanshin-11", "20261206-nakayama-11"


def _snap(frozen: str, post: str) -> str:
    return json.dumps({"pre_race": True, "frozen_at": f"2026-12-06T{frozen}:00+09:00", "post_time": post})


class _Repos:
    """origin（bare）と、自動作業の REPO・WORKTREE、ほかの人の手元（other）。"""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        for k in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{k}_NAME", "t")
            monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@example.invalid")
        self.root = root
        self.git(root, "init", "-q", "--bare", "-b", "main", "origin.git")
        self.git(root, "clone", "-q", "origin.git", "other")
        self.other = root / "other"
        self.write(self.other, f"data/snapshots/{CHUKYO}.json", _snap("12:54", "15:20"))
        self.write(self.other, f"data/snapshots/{HANSHIN}.json", _snap("12:54", "15:40"))
        self.commit_push("凍結版")
        self.git(root, "clone", "-q", "origin.git", "repo")
        monkeypatch.setattr(ra, "REPO", root / "repo")
        monkeypatch.setattr(ra, "WORKTREE", root / "auto")
        monkeypatch.setattr(ra, "now_jst", lambda: _t("13:30"))
        self.made: list[dict] = []

    @staticmethod
    def git(cwd: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

    @staticmethod
    def write(base: Path, rel: str, text: str) -> None:
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text(text)

    def commit_push(self, message: str) -> None:
        self.git(self.other, "add", "-A")
        self.git(self.other, "commit", "-q", "-m", message)
        if self.git(self.other, "ls-remote", "origin", "main").strip():
            self.git(self.other, "pull", "-q", "--rebase", "origin", "main")
        self.git(self.other, "push", "-q", "origin", "HEAD:main")

    def fake_make(self, on_first=None):
        """chat_tickets make の代わり：固定した版（sha）の凍結版から記録を書く。1レース目の後に on_first を起こす。"""
        def make(wt: Path, rid: str, sha: str) -> str:
            snap = json.loads(self.git(wt, "show", f"{sha}:data/snapshots/{rid}.json"))
            rec = {"race_id": rid, "computed_from": {"rev": sha}, "pinned": {"frozen_at": snap["frozen_at"]},
                   "post_at": ra.post_at(rid, snap["post_time"]).isoformat()}
            rel = f"data/chat_tickets/{rid}/20261206T133000.json"
            self.write(wt, rel, json.dumps(rec))
            self.made.append(rec)
            if on_first and len(self.made) == 1:
                on_first()
            return rel
        return make

    def remote_record(self, rid: str) -> dict | None:
        self.git(self.root / "repo", "fetch", "-q", "origin", "main")
        out = subprocess.run(["git", "show", f"origin/main:data/chat_tickets/{rid}/20261206T133000.json"],
                             cwd=self.root / "repo", capture_output=True, text=True)
        return json.loads(out.stdout) if out.returncode == 0 else None


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Repos:
    r = _Repos(tmp_path, monkeypatch)
    monkeypatch.setattr(ra, "expected_today", lambda wt, day: [CHUKYO, HANSHIN])
    return r


def test_after_a_push_conflict_the_next_race_is_gated_and_computed_on_the_same_new_main(
        repos: _Repos, monkeypatch: pytest.MonkeyPatch) -> None:
    """1レース目の push が競合し、その間に2レース目の凍結版と発走時刻が変わった（第3回レビューの再現）。"""
    def newer_hanshin() -> None:
        repos.write(repos.other, f"data/snapshots/{HANSHIN}.json", _snap("13:20", "15:45"))
        repos.commit_push("阪神の新しい凍結版")
    monkeypatch.setattr(ra, "make_ticket", repos.fake_make(newer_hanshin))
    assert ra.cmd_tickets() == 0
    chukyo, hanshin = repos.remote_record(CHUKYO), repos.remote_record(HANSHIN)
    assert chukyo is not None and chukyo["pinned"]["frozen_at"] == "2026-12-06T12:54:00+09:00"
    # 2レース目は新しい版で判定し、同じ版で計算した（古い凍結版の券を送っていない）
    assert hanshin is not None and hanshin["pinned"]["frozen_at"] == "2026-12-06T13:20:00+09:00"
    assert hanshin["post_at"] == "2026-12-06T15:45:00+09:00"
    newer = repos.git(repos.other, "log", "-1", "--format=%H", "--", f"data/snapshots/{HANSHIN}.json").strip()
    assert repos.git(repos.root / "repo", "merge-base", "--is-ancestor", newer, hanshin["computed_from"]["rev"]) == ""


@pytest.mark.parametrize("change", ["snapshot", "manual_record"])
def test_a_stale_ticket_is_not_pushed_when_its_race_changed_meanwhile(
        repos: _Repos, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    """1レース目の push が競合し、その間にそのレースの凍結版が変わった／同じ凍結版の記録が手で入った。"""
    def concurrent() -> None:
        if change == "snapshot":
            repos.write(repos.other, f"data/snapshots/{CHUKYO}.json", _snap("13:20", "15:20"))
        else:
            repos.write(repos.other, f"data/chat_tickets/{CHUKYO}/20261206T132500.json",
                        json.dumps({"pinned": {"frozen_at": "2026-12-06T12:54:00+09:00"}}))
        repos.commit_push("ほかの人の変更")
    monkeypatch.setattr(ra, "make_ticket", repos.fake_make(concurrent))
    assert ra.cmd_tickets() == 1                                     # 送らなかったことを失敗として残す
    assert repos.remote_record(CHUKYO) is None                       # 古い入力で作った券は送っていない
    assert repos.remote_record(HANSHIN) is not None                  # ほかのレースは巻き込まない


def test_unknown_or_missing_expected_races_fail(repos: _Repos, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ra, "make_ticket", repos.fake_make())
    monkeypatch.setattr(ra, "expected_today", lambda wt, day: None)            # 予定が分からない
    assert ra.cmd_tickets() == 1
    assert repos.remote_record(CHUKYO) is not None                             # あるレースは扱う
    monkeypatch.setattr(ra, "expected_today", lambda wt, day: [CHUKYO, HANSHIN, NAKAYAMA])  # 中山の凍結版が無い
    assert ra.cmd_tickets() == 1


def test_a_record_that_does_not_match_the_gate_is_not_sent(repos: _Repos, monkeypatch: pytest.MonkeyPatch) -> None:
    inner = repos.fake_make()

    def wrong(wt: Path, rid: str, sha: str) -> str:
        rel = inner(wt, rid, sha)
        rec = json.loads((wt / rel).read_text())
        rec["pinned"]["frozen_at"] = "2026-12-06T10:00:00+09:00"
        (wt / rel).write_text(json.dumps(rec))
        return rel
    monkeypatch.setattr(ra, "make_ticket", wrong)
    assert ra.cmd_tickets() == 1
    assert repos.remote_record(CHUKYO) is None and repos.remote_record(HANSHIN) is None
