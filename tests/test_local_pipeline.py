"""scripts/local_pipeline.py と raceday_auto の pipeline（予想パイプラインを手元の Mac mini で動かす）。"""
from __future__ import annotations

import datetime
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import local_pipeline as lp
from scripts import raceday_auto as ra
from scripts import raceday_launchd

REPO = Path(__file__).resolve().parents[1]


def _t(hhmm: str, day: int = 13) -> datetime.datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime.datetime(2026, 12, day, h, m, tzinfo=lp.JST)


# ------------------------------------------------------------------ 手順はワークフローと同じ

def test_steps_follow_run_pipeline_workflow_in_order() -> None:
    """run_pipeline.yml の python -m の手順と、同じものを同じ順に動かす（ずれたら気づく）。"""
    text = (REPO / ".github" / "workflows" / "run_pipeline.yml").read_text(encoding="utf-8")
    body = text.split("steps:", 1)[1].split("生成物をコミット", 1)[0]
    workflow = re.findall(r"python -m ([\w.]+)", body)
    assert workflow == [s.args[0] for s in lp.STEPS]
    # 失敗しても止めない手順も同じ（continue-on-error の手順の python -m）
    blocks = body.split("- name:")[1:]
    keep = [m for b in blocks if "continue-on-error: true" in b for m in re.findall(r"python -m ([\w.]+)", b)]
    assert keep == [s.args[0] for s in lp.STEPS if s.keep_going]


def test_target_week_and_dates_use_iso_week_in_jst() -> None:
    assert lp.target(_t("09:47")) == ("2026-W50", ["2026-12-13"])
    utc = datetime.datetime(2026, 12, 12, 23, 30, tzinfo=datetime.timezone.utc)     # 日本時間では 13日 8:30
    assert lp.target(utc) == ("2026-W50", ["2026-12-13"])
    assert lp.target(datetime.datetime(2027, 1, 2, 10, tzinfo=lp.JST)) == ("2026-W53", ["2027-01-02"])


def test_expand_places_week_and_dates() -> None:
    step = lp.Step("x", ("scraper.build_raw", "--week", "{week}", "--dates", "{dates}", "raw/{week}.json"))
    assert lp.expand(step, "2026-W50", ["2026-12-12", "2026-12-13"]) == [
        "scraper.build_raw", "--week", "2026-W50", "--dates", "2026-12-12", "2026-12-13", "raw/2026-W50.json"]


# ------------------------------------------------------------------ 時刻の分と、できたかどうか

def test_current_slot() -> None:
    assert lp.current_slot(_t("09:30")) is None
    assert lp.current_slot(_t("09:47")) == _t("09:47")
    assert lp.current_slot(_t("10:15")) == _t("09:47")
    assert lp.current_slot(_t("13:15")) == _t("12:47")


def _snap(hhmm: str, pre_race: bool = True) -> dict:
    return {"frozen_at": _t(hhmm).isoformat(), "pre_race": pre_race}


def test_missing_races_needs_a_fresh_pre_race_freeze_for_every_target() -> None:
    slot = _t("12:47")
    targets = ["a", "b", "c"]
    snaps = {"a": _snap("12:50"), "b": _snap("09:52"), "c": _snap("12:44", pre_race=False)}
    assert lp.missing_races(targets, snaps, slot) == ["b", "c"]          # 朝の版・発走後の版は数えない
    assert lp.missing_races(targets, {r: _snap("12:43") for r in targets}, slot) == []   # 少し前（5分以内）はよい
    assert lp.missing_races(targets, {}, slot) == targets
    assert lp.missing_races(None, {}, slot) is None                     # 対象が分からない＝作る側に倒す


# ------------------------------------------------------------------ 手順の動かし方

def test_run_steps_stops_on_a_required_failure_and_keeps_going_otherwise(monkeypatch, tmp_path) -> None:
    steps = (lp.Step("ok", ("platform",)),
             lp.Step("observe", ("no_such_module_xyz",), keep_going=True),
             lp.Step("required", ("no_such_module_xyz",)),
             lp.Step("never", ("platform",)))
    monkeypatch.setattr(lp, "STEPS", steps)
    logged: list[tuple[str, dict]] = []
    ok, results = lp.run_steps(tmp_path, Path(sys.executable), "2026-W50", ["2026-12-13"],
                               lambda event, **f: logged.append((event, f)))
    assert not ok
    assert [r["step"] for r in results] == ["ok", "observe", "required"]
    assert [e for e, _ in logged] == ["pipeline_step", "pipeline_step_failed", "pipeline_step_failed"]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def test_commit_and_push_commits_raw_and_data_only(tmp_path) -> None:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    wt = tmp_path / "wt"
    _git(tmp_path, "clone", "-q", str(origin), str(wt))
    _git(wt, "config", "user.email", "t@example.invalid")
    _git(wt, "config", "user.name", "t")
    (wt / "README").write_text("x")
    _git(wt, "add", "README")
    _git(wt, "commit", "-q", "-m", "init")
    _git(wt, "push", "-q", "origin", "HEAD:main")
    (wt / "raw").mkdir()
    (wt / "raw" / "2026-W50.json").write_text("{}")
    (wt / "data").mkdir()
    (wt / "data" / "predictions.json").write_text("{}")
    (wt / "stray.txt").write_text("not committed")

    def run(args, cwd=None, check=True):
        out = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
        if check and out.returncode != 0:
            raise RuntimeError(out.stderr)
        return out.stdout

    commit = lp.commit_and_push(wt, "2026-W50", run, lambda *a, **k: None)
    assert commit and _git(tmp_path, f"--git-dir={origin}", "rev-parse", "main").strip() == commit
    files = _git(wt, "show", "--name-only", "--format=%s", commit).split()
    assert "auto:" in files[0] and "raw/2026-W50.json" in files and "data/predictions.json" in files
    assert "stray.txt" not in files
    assert lp.commit_and_push(wt, "2026-W50", run, lambda *a, **k: None) is None      # 変更が無ければ何もしない


# ------------------------------------------------------------------ raceday_auto pipeline

class _Fake:
    def __init__(self, monkeypatch, now: datetime.datetime, targets, before: dict, after: dict,
                 steps_ok: bool = True) -> None:
        self.calls: list[str] = []
        self.logged: list[tuple[str, dict]] = []
        snaps = [before, after]
        monkeypatch.setattr(ra, "now_jst", lambda: now)
        monkeypatch.setattr(ra, "prepare_worktree", lambda: (Path("/wt"), "sha1"))
        monkeypatch.setattr(ra, "run", lambda *a, **k: "")
        monkeypatch.setattr(ra, "expected_today", lambda wt, day: targets)
        monkeypatch.setattr(ra, "log", lambda event, **f: self.logged.append((event, f)))
        monkeypatch.setattr(lp, "read_snapshots", lambda wt, t: snaps.pop(0) if len(snaps) > 1 else snaps[0])

        def run_steps(wt, python, week, dates, log):
            self.calls.append(f"steps {week} {dates}")
            return steps_ok, [{"step": "テスト" if steps_ok else "raw ビルド", "rc": 0 if steps_ok else 1}]

        monkeypatch.setattr(lp, "run_steps", run_steps)
        monkeypatch.setattr(lp, "commit_and_push", lambda wt, week, run, log: self.calls.append("push") or "c1")

    def events(self) -> list[str]:
        return [e for e, _ in self.logged]


def test_pipeline_skips_when_this_slot_is_already_done(monkeypatch) -> None:
    done = {"a": _snap("09:50"), "b": _snap("09:51")}
    f = _Fake(monkeypatch, _t("10:15"), ["a", "b"], done, done)
    assert ra.cmd_pipeline() == 0 and f.calls == [] and f.events() == ["pipeline_skip"]


def test_pipeline_runs_and_checks_every_race(monkeypatch) -> None:
    f = _Fake(monkeypatch, _t("09:47"), ["a", "b"], {}, {"a": _snap("09:52"), "b": _snap("09:52")})
    assert ra.cmd_pipeline() == 0
    assert f.calls == ["steps 2026-W50 ['2026-12-13']", "push"]
    assert f.events()[-1] == "pipeline_done" and f.logged[-1][1]["missing"] == []


def test_pipeline_fails_when_a_race_is_still_missing_or_targets_unknown(monkeypatch) -> None:
    f = _Fake(monkeypatch, _t("12:47"), ["a", "b"], {}, {"a": _snap("12:50")})
    assert ra.cmd_pipeline() == 1 and f.logged[-1][1]["missing"] == ["b"]
    f = _Fake(monkeypatch, _t("12:47"), None, {}, {})
    assert ra.cmd_pipeline() == 1 and "steps 2026-W50 ['2026-12-13']" in f.calls   # 分からなくても作る


def test_pipeline_does_not_push_when_a_required_step_fails(monkeypatch) -> None:
    f = _Fake(monkeypatch, _t("09:47"), ["a"], {}, {}, steps_ok=False)
    assert ra.cmd_pipeline() == 1 and "push" not in f.calls and f.events()[-1] == "pipeline_failed"


def test_pipeline_before_the_first_slot_does_nothing(monkeypatch) -> None:
    f = _Fake(monkeypatch, _t("08:30"), ["a"], {}, {})
    assert ra.cmd_pipeline() == 0 and f.calls == []


def test_launchd_registers_the_pipeline_times() -> None:
    command, times = raceday_launchd.JOBS["pipeline"]
    assert command == "pipeline" and times == [(9, 47), (10, 15), (12, 47), (13, 15)]
    plist = raceday_launchd.plist("pipeline", command, times)
    assert plist["ProgramArguments"][-1] == "pipeline"
    assert {"Weekday": 6, "Hour": 9, "Minute": 47} in plist["StartCalendarInterval"]
    assert "pipeline" in ra.COMMANDS


@pytest.mark.parametrize("hhmm", ["10:15", "13:15"])
def test_retry_times_come_before_the_github_fallback(hhmm) -> None:
    from scripts import kick_pipeline as kp
    assert _t(hhmm) < _t(kp.TARGETS[0] if hhmm == "10:15" else kp.TARGETS[1])
