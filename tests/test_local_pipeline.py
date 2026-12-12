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

def _workflow_steps() -> list[tuple[list[str], bool]]:
    """run_pipeline.yml の手順の（python -m のあとの引数, continue-on-error）。"""
    text = (REPO / ".github" / "workflows" / "run_pipeline.yml").read_text(encoding="utf-8")
    body = text.split("steps:", 1)[1].split("生成物をコミット", 1)[0]
    out = []
    for block in body.split("- name:")[1:]:
        joined = re.sub(r"\\\n\s*", " ", block)
        for m in re.finditer(r"python -m ([^\n]+)", joined):
            args = m.group(1).replace('"${{ steps.target.outputs.week }}"', "{week}") \
                .replace("${{ steps.target.outputs.dates }}", "{dates}").replace("${WEEK}", "{week}").replace('"', "")
            out.append((args.split(), "continue-on-error: true" in block))
    return out


def test_steps_follow_run_pipeline_workflow_in_order() -> None:
    """run_pipeline.yml と、同じ手順を同じ引数・同じ順に動かし、失敗しても止めない手順も同じ（ずれたら気づく）。"""
    assert _workflow_steps() == [(list(s.args), s.keep_going) for s in lp.STEPS]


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


def _snap(hhmm: str, pre_race: bool = True, post: str = "15:30") -> dict:
    return {"frozen_at": _t(hhmm).isoformat(), "pre_race": pre_race, "post_time": post}


A, B, C = "20261213-nakayama-11", "20261213-hanshin-11", "20261213-chukyo-11"


def test_missing_races_needs_a_fresh_pre_race_freeze_for_every_target() -> None:
    since, now = _t("12:42"), _t("13:15")
    targets = [A, B, C]
    snaps = {A: _snap("12:50"), B: _snap("09:52"), C: _snap("12:44", pre_race=False)}
    assert lp.missing_races(targets, snaps, since, now) == [B, C]          # 朝の版・発走後の版は数えない
    assert lp.missing_races(targets, {r: _snap("12:43") for r in targets}, since, now) == []
    assert lp.missing_races(targets, {}, since, now) == targets
    assert lp.missing_races(None, {}, since, now) is None


def test_missing_races_rejects_future_freezes_and_freezes_after_post() -> None:
    since, now = _t("09:42"), _t("10:15")
    assert lp.missing_races([A], {A: _snap("11:00")}, since, now) == [A]           # 今より後の凍結
    assert lp.missing_races([A], {A: _snap("10:00", post="09:55")}, since, now) == [A]   # 発走後
    assert lp.missing_races([A], {A: {**_snap("10:00"), "post_time": None}}, since, now) == [A]   # 発走が分からない


def _raw(fetched: str, built: list[str], selected: list[str] | None = None, failed: list | None = None) -> dict:
    """build_raw の取得記録の形：selected は source_ref だけ、built は source_ref と race_id。"""
    sel = selected if selected is not None else built
    return {"fetched_at": _t(fetched).isoformat(),
            "collection_report": {"selected": [{"source_ref": f"ref-{r}", "venue": "x", "race_no": 11} for r in sel],
                                  "built": [{"source_ref": f"ref-{r}", "race_id": r} for r in built],
                                  "failed": failed or []}}


def test_publish_requires_every_target_built_in_this_run() -> None:
    started, now = _t("12:47"), _t("12:55")
    snaps = {A: _snap("12:54"), B: _snap("12:54")}
    assert lp.publish_problems([A, B], _raw("12:50", [A, B]), snaps, started, now) == {}
    # 1場の取得が失敗：build_raw は朝の raw を残し、予想は昼の frozen_at で作られる。公開しない
    failed = [{"stage": "race", "venue": "阪神", "race_no": 11}]
    problems = lp.publish_problems([A, B], _raw("12:50", [A], [A, B], failed), snaps, started, now)
    assert problems == {"fetch_failed": failed, "not_built": [B]}
    # この実行の raw でない（取得記録が前の実行のもの）
    assert lp.publish_problems([A, B], _raw("09:50", [A, B]), snaps, started, now)["not_built"] == [A, B]
    # 凍結版がこの実行より前
    assert lp.publish_problems([A, B], _raw("12:50", [A, B]), {A: _snap("12:54"), B: _snap("09:52")},
                               started, now) == {"not_frozen": [B]}


def test_publish_with_unknown_targets_uses_this_runs_selection() -> None:
    started, now = _t("09:47"), _t("09:55")
    assert lp.publish_problems(None, _raw("09:50", [A, B]), {A: _snap("09:54"), B: _snap("09:54")}, started, now) == {}
    assert lp.publish_targets(None, _raw("09:50", [A, B]), started) == [A, B]
    assert lp.publish_problems(None, _raw("09:50", []), {}, started, now) == {"no_targets": True}
    # 選んだのに作れなかったレースは、race_id が無いので source_ref で挙げる
    assert lp.publish_problems(None, _raw("09:50", [A], [A, B]), {A: _snap("09:54")}, started, now) == {
        "not_built": [f"ref-{B}"]}


# ------------------------------------------------------------------ 手順の動かし方

def _repo(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    wt = tmp_path / "wt"
    _git(tmp_path, "clone", "-q", str(origin), str(wt))
    _git(wt, "config", "user.email", "t@example.invalid")
    _git(wt, "config", "user.name", "t")
    (wt / "data").mkdir()
    (wt / "data" / "keep.json").write_text("old")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "init")
    _git(wt, "push", "-q", "origin", "HEAD:main")
    return origin, wt


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _script_step(tmp_path: Path, name: str, code: str, keep_going: bool = False) -> lp.Step:
    (tmp_path / "mods").mkdir(exist_ok=True)
    (tmp_path / "mods" / f"{name}.py").write_text(code)
    return lp.Step(name, (name,), keep_going=keep_going)


def test_run_steps_stops_on_required_failure_and_drops_partial_observe_output(monkeypatch, tmp_path) -> None:
    _, wt = _repo(tmp_path)
    steps = (
        _script_step(tmp_path, "good", "open('data/keep.json','w').write('new'); open('data/a.json','w').write('1')"),
        _script_step(tmp_path, "observe", "open('data/keep.json','w').write('half'); open('raw.tmp','w');"
                                          "import os; os.makedirs('raw', exist_ok=True); open('raw/x.tmp','w').write('t');"
                                          "raise SystemExit(1)", keep_going=True),
        _script_step(tmp_path, "required", "raise SystemExit(2)"),
        _script_step(tmp_path, "never", "open('data/never.json','w').write('x')"),
    )
    monkeypatch.setattr(lp, "STEPS", steps)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "mods"))
    logged: list[tuple[str, dict]] = []
    ok, results = lp.run_steps(wt, Path(sys.executable), "2026-W50", ["2026-12-13"],
                               lambda event, **f: logged.append((event, f)))
    assert not ok
    assert [r["step"] for r in results] == ["good", "observe", "required"]
    assert [e for e, _ in logged] == ["pipeline_step", "pipeline_step_failed", "pipeline_step_failed"]
    # 観測の手順の書きかけは捨て、その前の手順の生成物は残る
    assert (wt / "data" / "keep.json").read_text() == "new" and (wt / "data" / "a.json").exists()
    assert not (wt / "raw" / "x.tmp").exists() and not (wt / "data" / "never.json").exists()


def test_run_steps_stops_at_the_deadline(monkeypatch, tmp_path) -> None:
    _, wt = _repo(tmp_path)
    monkeypatch.setattr(lp, "STEPS", (_script_step(tmp_path, "good", "pass"),))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "mods"))
    ok, results = lp.run_steps(wt, Path(sys.executable), "w", [], lambda *a, **k: None,
                               deadline=_t("10:45"), now_fn=lambda: _t("10:46"))
    assert not ok and results[0]["rc"] == -2


def _run(args, cwd=None, check=True):
    out = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if check and out.returncode != 0:
        raise RuntimeError(out.stderr)
    return out.stdout


def test_commit_and_push_commits_raw_and_data_only(tmp_path) -> None:
    origin, wt = _repo(tmp_path)
    base = _git(wt, "rev-parse", "HEAD").strip()
    (wt / "raw").mkdir()
    (wt / "raw" / "2026-W50.json").write_text("{}")
    (wt / "data" / "predictions.json").write_text("{}")
    (wt / "stray.txt").write_text("not committed")
    commit = lp.commit_and_push(wt, "2026-W50", base, _t("10:45"), _run, lambda *a, **k: None,
                                now_fn=lambda: _t("10:00"))
    assert commit and _git(tmp_path, f"--git-dir={origin}", "rev-parse", "main").strip() == commit
    files = _git(wt, "show", "--name-only", "--format=%s", commit).split()
    assert "auto:" in files[0] and "raw/2026-W50.json" in files and "data/predictions.json" in files
    assert "stray.txt" not in files
    assert lp.commit_and_push(wt, "2026-W50", base, _t("10:45"), _run, lambda *a, **k: None,
                              now_fn=lambda: _t("10:00")) is None      # 変更が無ければ何もしない


def test_commit_and_push_refuses_after_deadline(tmp_path) -> None:
    origin, wt = _repo(tmp_path)
    base = _git(wt, "rev-parse", "HEAD").strip()
    (wt / "data" / "predictions.json").write_text("{}")
    with pytest.raises(RuntimeError, match="締め切り"):
        lp.commit_and_push(wt, "2026-W50", base, _t("10:45"), _run, lambda *a, **k: None, now_fn=lambda: _t("10:46"))
    assert _git(tmp_path, f"--git-dir={origin}", "rev-parse", "main").strip() == base


def test_commit_and_push_does_not_overwrite_predictions_published_by_another_path(tmp_path) -> None:
    origin, wt = _repo(tmp_path)
    base = _git(wt, "rev-parse", "HEAD").strip()
    other = tmp_path / "other"                       # GitHub 側の保険が先に予想を公開した
    _git(tmp_path, "clone", "-q", str(origin), str(other))
    (other / "data" / "predictions.json").write_text('{"by": "github"}')
    _git(other, "add", "-A")
    _git(other, "-c", "user.email=o@example.invalid", "-c", "user.name=o", "commit", "-q", "-m", "other")
    _git(other, "push", "-q", "origin", "HEAD:main")
    published = _git(tmp_path, f"--git-dir={origin}", "rev-parse", "main").strip()
    (wt / "data" / "predictions.json").write_text('{"by": "mac"}')
    with pytest.raises(RuntimeError, match="ほかの経路"):
        lp.commit_and_push(wt, "2026-W50", base, _t("10:45"), _run, lambda *a, **k: None, now_fn=lambda: _t("10:00"))
    assert _git(tmp_path, f"--git-dir={origin}", "rev-parse", "main").strip() == published
    assert _git(wt, "rev-parse", "HEAD").strip() == base       # 自分の commit は取り消した


def test_commit_and_push_rebases_over_unrelated_changes(tmp_path) -> None:
    origin, wt = _repo(tmp_path)
    base = _git(wt, "rev-parse", "HEAD").strip()
    other = tmp_path / "other"                       # 直前オッズの観測など、予想以外の追加
    _git(tmp_path, "clone", "-q", str(origin), str(other))
    (other / "data" / "odds_history").mkdir()
    (other / "data" / "odds_history" / "x.json").write_text("{}")
    _git(other, "add", "-A")
    _git(other, "-c", "user.email=o@example.invalid", "-c", "user.name=o", "commit", "-q", "-m", "odds")
    _git(other, "push", "-q", "origin", "HEAD:main")
    (wt / "data" / "predictions.json").write_text("{}")
    commit = lp.commit_and_push(wt, "2026-W50", base, _t("10:45"), _run, lambda *a, **k: None,
                                now_fn=lambda: _t("10:00"))
    assert _git(tmp_path, f"--git-dir={origin}", "rev-parse", "main").strip() == commit


# ------------------------------------------------------------------ raceday_auto pipeline

class _Fake:
    def __init__(self, monkeypatch, now: datetime.datetime, targets, before: dict, after: dict,
                 steps_ok: bool = True, raw: dict | None = None, commit: str | None = "c1") -> None:
        self.calls: list[str] = []
        self.logged: list[tuple[str, dict]] = []
        snaps = [before, after]
        monkeypatch.setattr(ra, "now_jst", lambda: now)
        monkeypatch.setattr(ra, "prepare_worktree", lambda: (Path("/wt"), "sha1"))
        monkeypatch.setattr(ra, "run", lambda *a, **k: "")
        monkeypatch.setattr(ra, "expected_today", lambda wt, day: targets)
        monkeypatch.setattr(ra, "log", lambda event, **f: self.logged.append((event, f)))
        monkeypatch.setattr(ra, "cmd_tickets", lambda: self.calls.append("tickets") or 0)
        monkeypatch.setattr(lp, "read_snapshots", lambda wt, t: snaps.pop(0) if len(snaps) > 1 else snaps[0])
        built = list(after)
        monkeypatch.setattr(lp, "read_raw", lambda wt, week: raw if raw is not None else
                            _raw(now.strftime("%H:%M"), built))

        def run_steps(wt, python, week, dates, log, deadline=None, now_fn=None):
            self.calls.append(f"steps {week} {dates} until {deadline:%H:%M}")
            return steps_ok, [{"step": "テスト" if steps_ok else "raw ビルド", "rc": 0 if steps_ok else 1}]

        monkeypatch.setattr(lp, "run_steps", run_steps)
        monkeypatch.setattr(lp, "commit_and_push",
                            lambda wt, week, base, deadline, run, log, now_fn=None: self.calls.append("push") or commit)

    def events(self) -> list[str]:
        return [e for e, _ in self.logged]


def test_pipeline_skips_when_this_slot_is_already_done(monkeypatch) -> None:
    done = {A: _snap("09:50"), B: _snap("09:51")}
    f = _Fake(monkeypatch, _t("10:15"), [A, B], done, done)
    assert ra.cmd_pipeline() == 0 and f.calls == [] and f.events() == ["pipeline_skip"]


def test_pipeline_runs_publishes_and_makes_tickets(monkeypatch) -> None:
    f = _Fake(monkeypatch, _t("09:47"), [A, B], {}, {A: _snap("09:47"), B: _snap("09:47")})
    assert ra.cmd_pipeline() == 0
    assert f.calls == ["steps 2026-W50 ['2026-12-13'] until 10:45", "push", "tickets"]
    assert f.events()[-1] == "pipeline_done"


def test_retry_keeps_the_slots_deadline(monkeypatch) -> None:
    f = _Fake(monkeypatch, _t("13:15"), [A], {}, {A: _snap("13:15")})
    assert ra.cmd_pipeline() == 0 and f.calls[0].endswith("until 13:45")
    f = _Fake(monkeypatch, _t("13:46"), [A], {}, {})
    assert ra.cmd_pipeline() == 0 and f.calls == [] and f.logged[-1][1]["reason"] == "past_publish_deadline"


def test_pipeline_does_not_publish_a_partial_fetch(monkeypatch) -> None:
    raw = _raw("12:47", [A], [A, B], [{"stage": "race", "venue": "阪神", "race_no": 11}])
    f = _Fake(monkeypatch, _t("12:47"), [A, B], {}, {A: _snap("12:47"), B: _snap("12:47")}, raw=raw)
    assert ra.cmd_pipeline() == 1
    assert "push" not in f.calls and "tickets" not in f.calls and f.events()[-1] == "pipeline_not_published"
    assert f.logged[-1][1]["problems"]["not_built"] == [B]


def test_pipeline_with_unknown_targets_publishes_but_reports_failure(monkeypatch) -> None:
    f = _Fake(monkeypatch, _t("12:47"), None, {}, {A: _snap("12:47")})
    assert ra.cmd_pipeline() == 1 and f.calls[-2:] == ["push", "tickets"]


def test_pipeline_does_not_push_when_a_required_step_fails(monkeypatch) -> None:
    f = _Fake(monkeypatch, _t("09:47"), [A], {}, {}, steps_ok=False)
    assert ra.cmd_pipeline() == 1 and "push" not in f.calls and f.events()[-1] == "pipeline_failed"


def test_pipeline_before_the_first_slot_does_nothing(monkeypatch) -> None:
    f = _Fake(monkeypatch, _t("08:30"), [A], {}, {})
    assert ra.cmd_pipeline() == 0 and f.calls == []


def test_launchd_registers_the_pipeline_times() -> None:
    command, times = raceday_launchd.JOBS["pipeline"]
    assert command == "pipeline" and times == [(9, 47), (10, 15), (12, 47), (13, 15)]
    plist = raceday_launchd.plist("pipeline", command, times)
    assert plist["ProgramArguments"][-1] == "pipeline"
    assert {"Weekday": 6, "Hour": 9, "Minute": 47} in plist["StartCalendarInterval"]
    assert "pipeline" in ra.COMMANDS


def test_github_fallback_comes_after_the_publish_deadline() -> None:
    """GitHub 側の保険（kick_pipeline）は、Mac mini の公開の締め切りの後にだけ起動する（同じ時刻の分を2つで公開しない）。"""
    from scripts import kick_pipeline as kp
    for hhmm, target in zip(lp.SLOTS, kp.TARGETS):
        assert _t(hhmm) + lp.PUBLISH_DEADLINE < _t(target)
        assert _t(target) - kp.DONE_WINDOW <= _t(hhmm) - lp.FRESH_MARGIN    # Mac mini の版を保険が数える
    last_retry = max(h * 60 + m for h, m in raceday_launchd.JOBS["pipeline"][1])
    assert last_retry < (13 * 60 + 45)
