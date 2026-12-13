"""scripts/local_jobs.py と raceday_auto の作業（取得と記録を手元の Mac mini で動かす）。"""
from __future__ import annotations

import datetime
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import local_jobs as lj
from scripts import raceday_auto as ra
from scripts import raceday_launchd

REPO = Path(__file__).resolve().parents[1]
WF = REPO / ".github" / "workflows"


def _t(hhmm: str, day: int = 13) -> datetime.datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime.datetime(2026, 12, day, h, m, tzinfo=lj.JST)


# ------------------------------------------------------------------ 手順はもとのワークフローと同じ

_PLACEHOLDERS = (
    ('"${{ steps.target.outputs.week }}"', "{week}"), ("${{ steps.target.outputs.week }}", "{week}"),
    ('"${{ steps.target.outputs.date }}"', "{date}"), ("${{ steps.target.outputs.date }}", "{date}"),
    ("${{ steps.target.outputs.dates }}", "{dates}"), ("${WEEK}", "{week}"), ("$FLAG", "{args}"),
)


def _norm(text: str) -> str:
    for a, b in _PLACEHOLDERS:
        text = text.replace(a, b)
    return text.replace('"', "")


def _workflow(name: str) -> tuple[list[tuple[list[str], bool]], list[str]]:
    """ワークフローの（python -m の引数と continue-on-error の並び, コミットのメッセージの並び）。"""
    text = (WF / name).read_text(encoding="utf-8")
    steps, commits = [], []
    for block in text.split("steps:", 1)[1].split("- name:")[1:]:
        joined = re.sub(r"\\\n\s*", " ", block)
        for m in re.finditer(r"python -m ([^\n]+)", joined):
            args = _norm(m.group(1)).split()
            if args[0] == "pytest":
                args = ["pytest", *sorted(a for a in args[1:] if a != "-q"), "-q"]
            steps.append((args, "continue-on-error: true" in block))
        commits += [_norm(m) for m in re.findall(r'git commit -m "([^"]+)"', block)]
    return steps, commits


def _workflow_commits(name: str) -> list[tuple[tuple[str, ...], bool]]:
    """ワークフローのコミットの（git add するパス, continue-on-error の中か）。"""
    text = (WF / name).read_text(encoding="utf-8")
    out = []
    for block in text.split("steps:", 1)[1].split("- name:")[1:]:
        if "git commit" not in block:
            continue
        added = re.search(r"git add ([^\n|]+)", block).group(1).replace("|| exit 0", "").split()
        out.append((tuple(a.rstrip("/") for a in added), "continue-on-error: true" in block))
    return out


def _job_commits(job: lj.Job) -> list[tuple[tuple[str, ...], bool]]:
    return [(c.paths, c.on_fail != "stop") for c in job.items if isinstance(c, lj.Commit)]


def _job(job: lj.Job) -> tuple[list[tuple[list[str], bool]], list[str]]:
    steps = []
    for item in job.items:
        if isinstance(item, lj.Step):
            args = list(item.args)
            if args[0] == "pytest":
                args = ["pytest", *sorted(a for a in args[1:] if a != "-q"), "-q"]
            steps.append((args, item.on_fail != "stop"))
    return steps, [i.message for i in job.items if isinstance(i, lj.Commit)]


def test_pipeline_follows_run_pipeline_yml() -> None:
    steps, commits = _workflow("run_pipeline.yml")
    assert steps == _job(lj.PIPELINE)[0]
    assert commits == [lj.PIPELINE_COMMIT.message]
    # 観測だけの手順は、失敗したら書きかけを捨てる（rollback）
    assert {s.on_fail for s in lj.PIPELINE.items if isinstance(s, lj.Step)} == {"stop", "rollback"}


def test_late_odds_follows_run_late_odds_yml() -> None:
    assert _workflow("run_late_odds.yml") == _job(lj.LATE_ODDS)
    assert _workflow_commits("run_late_odds.yml") == _job_commits(lj.LATE_ODDS)


def test_commit_paths_and_failure_handling_follow_the_workflows() -> None:
    assert _workflow_commits("run_pipeline.yml") == [(lj.PIPELINE_COMMIT.paths, False)]
    # 成績集計：最初のコミットの失敗は止める。後の4つは continue-on-error の中（送れなくても次へ進む）
    assert _workflow_commits("run_results.yml") == _job_commits(lj.RESULTS)
    for name, workflow in (("base-times", "run_base_times.yml"), ("history-inventory", "run_history_inventory.yml"),
                           ("jra-track-archive", "manual_jra_track_archive.yml"),
                           ("pedigree-backfill", "manual_pedigree_backfill.yml"),
                           ("pedigree-verify", "manual_pedigree_verify.yml"),
                           ("training-backfill", "manual_training_backfill.yml"),
                           ("quality-reaudit", "manual_quality_reaudit.yml")):
        assert [w[0] for w in _workflow_commits(workflow)] == [c[0] for c in _job_commits(lj.MANUAL[name])], name


def test_results_follows_run_results_yml_including_commit_points() -> None:
    steps, commits = _workflow("run_results.yml")
    assert steps == _job(lj.RESULTS)[0]
    assert commits == _job(lj.RESULTS)[1]
    # コミットの区切りの位置：成績集計の後、market-mix・portfolio-shadow・edge-v1・チャットの券の確認のそれぞれの後
    kinds = ["C" if isinstance(i, lj.Commit) else "S" for i in lj.RESULTS.items]
    assert "".join(kinds) == "S" * 13 + "C" + "SC" * 4


@pytest.mark.parametrize(("name", "workflow"), [
    ("base-times", "run_base_times.yml"), ("history-inventory", "run_history_inventory.yml"),
    ("jra-track-archive", "manual_jra_track_archive.yml"), ("pedigree-backfill", "manual_pedigree_backfill.yml"),
    ("pedigree-verify", "manual_pedigree_verify.yml"), ("training-backfill", "manual_training_backfill.yml"),
    ("training-check", "manual_training_check.yml"), ("quality-reaudit", "manual_quality_reaudit.yml"),
])
def test_manual_jobs_run_the_same_modules(name: str, workflow: str) -> None:
    steps, _ = _workflow(workflow)
    mine = [s[0][0] for s in _job(lj.MANUAL[name])[0]]
    theirs = [s[0][0] for s in steps if "--sample" not in s[0]]     # PR だけの見本の確認は除く
    assert mine == theirs


def test_no_workflow_fetches_on_a_schedule_or_on_pull_requests() -> None:
    """取得は Mac mini だけ。GitHub に残る自動の実行は CI と Pages の同期だけ。"""
    for path in WF.glob("*.yml"):
        text = path.read_text(encoding="utf-8")
        if path.name in ("ci.yml", "manual_pages_data_sync.yml"):
            continue
        on = text.split("\njobs:", 1)[0]
        assert not re.search(r"^\s+schedule:", on, re.M), path.name
        assert not re.search(r"^\s+(pull_request|push):", on, re.M), path.name
    assert not (WF / "run_pipeline_kick.yml").exists()


# ------------------------------------------------------------------ 日付・引数

def test_target_week_and_dates_use_iso_week_in_jst() -> None:
    assert lj.target(_t("09:47")) == ("2026-W50", ["2026-12-13"])
    utc = datetime.datetime(2026, 12, 12, 23, 30, tzinfo=datetime.timezone.utc)     # 日本時間では 13日 8:30
    assert lj.target(utc) == ("2026-W50", ["2026-12-13"])
    assert lj.target(datetime.datetime(2027, 1, 2, 10, tzinfo=lj.JST)) == ("2026-W53", ["2027-01-02"])


def test_expand_places_week_dates_and_args() -> None:
    ctx = {"week": "2026-W50", "dates": ["2026-12-12", "2026-12-13"], "args": ["--refetch"]}
    assert lj.expand(("m", "--week", "{week}", "--dates", "{dates}", "raw/{week}.json", "{args}"), ctx) == [
        "m", "--week", "2026-W50", "--dates", "2026-12-12", "2026-12-13", "raw/2026-W50.json", "--refetch"]
    assert lj.expand(("m", "{args}"), {}) == ["m"]
    assert lj.fill("auto: {week} 成績集計", ctx) == "auto: 2026-W50 成績集計"


# ------------------------------------------------------------------ 対象のレース（odds-live の一覧から）

MAIN = {"mode": "race_no", "race_no": 11, "max_per_day": 6}


def _list(status: str = "ok", venues=("福島", "京都", "東京")) -> dict:
    roma = {"福島": "fukushima", "京都": "kyoto", "東京": "tokyo"}
    races = [{"race_key": f"20261114-{roma[v]}-{n:02d}", "venue": v, "race_no": n}
             for v in venues for n in (10, 11, 12)]
    return {"check": {"status": status}, "races": races}


def test_expected_races_follow_the_pipeline_rule_and_fail_closed() -> None:
    races = ["20261114-kyoto-11", "20261114-tokyo-11", "20261114-fukushima-11"]   # 予想パイプラインと同じ並び
    assert lj.expected_races(_list(), MAIN) == races
    assert lj.expected_races(_list(status="partial_unverified"), MAIN) is None
    assert lj.expected_races(None, MAIN) is None
    assert lj.expected_races(_list(), {**MAIN, "mode": "grade"}) is None
    assert lj.expected_races(_list(), {**MAIN, "max_per_day": 2}) == races[:2]


# ------------------------------------------------------------------ 予想パイプラインの判定

def test_current_slot() -> None:
    assert lj.current_slot(_t("09:30")) is None
    assert lj.current_slot(_t("09:47")) == _t("09:47")
    assert lj.current_slot(_t("10:15")) == _t("09:47")
    assert lj.current_slot(_t("13:15")) == _t("12:47")


def _snap(hhmm: str, pre_race: bool = True, post: str = "15:30") -> dict:
    return {"frozen_at": _t(hhmm).isoformat(), "pre_race": pre_race, "post_time": post}


A, B, C = "20261213-nakayama-11", "20261213-hanshin-11", "20261213-chukyo-11"


def test_missing_races_needs_a_fresh_pre_race_freeze_for_every_target() -> None:
    since, now = _t("12:42"), _t("13:15")
    snaps = {A: _snap("12:50"), B: _snap("09:52"), C: _snap("12:44", pre_race=False)}
    assert lj.missing_races([A, B, C], snaps, since, now) == [B, C]
    assert lj.missing_races([A, B, C], {r: _snap("12:43") for r in (A, B, C)}, since, now) == []
    assert lj.missing_races([A, B], {}, since, now) == [A, B]
    assert lj.missing_races(None, {}, since, now) is None


def test_missing_races_rejects_future_freezes_and_freezes_after_post() -> None:
    since, now = _t("09:42"), _t("10:15")
    assert lj.missing_races([A], {A: _snap("11:00")}, since, now) == [A]
    assert lj.missing_races([A], {A: _snap("10:00", post="09:55")}, since, now) == [A]
    assert lj.missing_races([A], {A: {**_snap("10:00"), "post_time": None}}, since, now) == [A]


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
    assert lj.publish_problems([A, B], _raw("12:50", [A, B]), snaps, started, now) == {}
    failed = [{"stage": "race", "venue": "阪神", "race_no": 11}]       # 1場の取得が失敗（raw には朝の版が残る）
    assert lj.publish_problems([A, B], _raw("12:50", [A], [A, B], failed), snaps, started, now) == {
        "fetch_failed": failed, "not_built": [B]}
    assert lj.publish_problems([A, B], _raw("09:50", [A, B]), snaps, started, now)["not_built"] == [A, B]
    assert lj.publish_problems([A, B], _raw("12:50", [A, B]), {A: _snap("12:54"), B: _snap("09:52")},
                               started, now) == {"not_frozen": [B]}


def test_publish_with_unknown_targets_uses_this_runs_selection() -> None:
    started, now = _t("09:47"), _t("09:55")
    assert lj.publish_targets(None, _raw("09:50", [A, B]), started) == [A, B]
    assert lj.publish_problems(None, _raw("09:50", [A, B]), {A: _snap("09:54"), B: _snap("09:54")}, started, now) == {}
    assert lj.publish_problems(None, _raw("09:50", []), {}, started, now) == {"no_targets": True}
    assert lj.publish_problems(None, _raw("09:50", [A], [A, B]), {A: _snap("09:54")}, started, now) == {
        "not_built": [f"ref-{B}"]}


# ------------------------------------------------------------------ 作業の動かし方（本物の git で）

def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "t")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@example.invalid")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    wt = tmp_path / "wt"
    _git(tmp_path, "clone", "-q", str(origin), str(wt))
    for rel in ("data/keep.json", "raw/2026-W50.json"):
        (wt / rel).parent.mkdir(parents=True, exist_ok=True)
        (wt / rel).write_text("old")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "init")
    _git(wt, "push", "-q", "origin", "HEAD:main")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "mods"))
    return origin, wt


def _head(origin: Path) -> str:
    return _git(origin.parent, f"--git-dir={origin}", "rev-parse", "main").strip()


def _files(origin: Path, rev: str = "main") -> list[str]:
    return _git(origin.parent, f"--git-dir={origin}", "show", "--name-only", "--format=", rev).split()


def _step(tmp: Path, name: str, code: str, **kw) -> lj.Step:
    (tmp / "mods").mkdir(exist_ok=True)
    (tmp / "mods" / f"{name}.py").write_text(code)
    return lj.Step(name, (name,), **kw)


def _log(store: list | None = None):
    return lambda event, **f: (store.append((event, f)) if store is not None else None)


def test_rollback_drops_partial_output_and_stop_ends_the_job(repo, tmp_path) -> None:
    origin, wt = repo
    tmp = tmp_path
    job = lj.Job("t", (
        _step(tmp, "good", "open('data/keep.json','w').write('new'); open('data/a.json','w').write('1')"),
        _step(tmp, "observe", "open('data/keep.json','w').write('half'); open('data/x.tmp','w').write('t');"
                              "raise SystemExit(1)", on_fail="rollback"),
        _step(tmp, "required", "raise SystemExit(2)"),
        _step(tmp, "never", "open('data/never.json','w').write('x')"),
    ), paths=("raw", "data"))
    logged: list = []
    ok, results = lj.run_job(job, wt, Path(sys.executable), {}, _log(logged))
    assert not ok and [r["step"] for r in results] == ["good", "observe", "required"]
    assert (wt / "data" / "keep.json").read_text() == "new" and (wt / "data" / "a.json").exists()
    assert not (wt / "data" / "x.tmp").exists() and not (wt / "data" / "never.json").exists()


def test_keep_leaves_output_and_commits_follow_in_order(repo, tmp_path) -> None:
    """成績集計の作り：研究の手順は失敗しても出力を残し、区切りごとに指定のパスだけをコミットして push する。"""
    origin, wt = repo
    tmp = tmp_path
    job = lj.Job("t", (
        _step(tmp, "settle", "open('data/results.json','w').write('r'); open('raw/2026-W50.json','w').write('x')"),
        _step(tmp, "skipped", "raise SystemExit(9)", requires=("data/nothing_{week}.json",)),
        lj.Commit(("data",), "auto: {week} 成績集計"),
        _step(tmp, "mix", "import os; os.makedirs('data/research/mix', exist_ok=True);"
                          "open('data/research/mix/s.json','w').write('m'); raise SystemExit(1)", on_fail="keep"),
        lj.Commit(("data/research/mix",), "auto: {week} mix"),
    ), paths=("data",))
    ctx = {"week": "2026-W50"}
    ok, results = lj.run_job(job, wt, Path(sys.executable), ctx, _log(),
                             commit=lambda c: lj.commit_and_push(wt, c.paths, lj.fill(c.message, ctx), log=_log()))
    assert ok and [r["rc"] for r in results] == [0, None, 1]
    log = _git(origin.parent, f"--git-dir={origin}", "log", "--format=%s", "main").split("\n")
    assert log[:2] == ["auto: 2026-W50 mix", "auto: 2026-W50 成績集計"]
    assert _files(origin) == ["data/research/mix/s.json"]
    assert _files(origin, "main~1") == ["data/results.json"]          # raw は書いたがコミットしない


def test_requires_skips_a_step_without_failing(repo, tmp_path) -> None:
    origin, wt = repo
    job = lj.Job("t", (_step(tmp_path, "x", "raise SystemExit(1)", requires=("raw/{week}.json",)),), paths=("data",))
    ok, results = lj.run_job(job, wt, Path(sys.executable), {"week": "2026-W99"}, _log())
    assert ok and results[0]["skipped"] == ["raw/2026-W99.json"]


def _reject(origin: Path, subject: str) -> None:
    """origin が、件名 subject のコミットを含む push を断る（送れない区切りを本物の git で作る）。"""
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nwhile read old new ref; do\n"
                    f"  git log --format=%s \"$new\" -1 | grep -qx '{subject}' && exit 1\n"
                    "done\nexit 0\n")
    hook.chmod(0o755)


def test_a_failed_keep_commit_is_undone_and_the_job_goes_on(repo, tmp_path) -> None:
    """成績集計の後半：1つの区切りが送れなくても、そのコミットを取り消して元に戻し、後の手順・後の区切りへ進む。"""
    origin, wt = repo
    _reject(origin, "mix")
    job = lj.Job("t", (
        _step(tmp_path, "mix", "import os; os.makedirs('data/mix', exist_ok=True); open('data/mix/a','w').write('1')"),
        lj.Commit(("data/mix",), "mix", on_fail="keep"),
        _step(tmp_path, "edge", "import os; os.makedirs('data/edge', exist_ok=True); open('data/edge/b','w').write('2')"),
        lj.Commit(("data/edge",), "edge", on_fail="keep"),
    ), paths=("data",))
    ok, results = lj.run_job(job, wt, Path(sys.executable), {}, _log())
    assert ok and [r["step"] for r in results] == ["mix", "commit: mix", "edge"]
    assert _files(origin) == ["data/edge/b"]                      # mix は混ざらない
    assert _git(origin.parent, f"--git-dir={origin}", "log", "--format=%s", "main").split() == ["edge", "init"]
    assert (wt / "data" / "mix" / "a").read_text() == "1"         # 取り消しても中身は残る


def test_a_failed_stop_commit_ends_the_job(repo, tmp_path) -> None:
    origin, wt = repo
    _reject(origin, "results")
    job = lj.Job("t", (
        _step(tmp_path, "r", "open('data/r.json','w').write('1')"),
        lj.Commit(("data",), "results"),
        _step(tmp_path, "never", "open('data/never.json','w').write('x')"),
    ), paths=("data",))
    with pytest.raises(lj.NotSent):
        lj.run_job(job, wt, Path(sys.executable), {}, _log())
    assert not (wt / "data" / "never.json").exists()


def test_a_commit_that_is_refused_is_undone(repo) -> None:
    """断られ、公開先に入っていないと確かめられたときだけ NotSent（取り消して、後へ進んでよい）。"""
    origin, wt = repo
    base = _git(wt, "rev-parse", "HEAD").strip()
    _reject(origin, "auto: x")
    (wt / "data" / "predictions.json").write_text("{}")
    with pytest.raises(lj.NotSent):
        lj.commit_and_push(wt, ("data",), "auto: x", log=_log())
    assert _git(wt, "rev-parse", "HEAD").strip() == base
    assert (wt / "data" / "predictions.json").read_text() == "{}"


def test_deleting_a_tracked_file_is_committed(repo) -> None:
    origin, wt = repo
    (wt / "data" / "keep.json").unlink()
    commit = lj.commit_and_push(wt, ("data/keep.json",), "auto: rm", log=_log())
    assert commit == _head(origin)
    assert "data/keep.json" not in _git(origin.parent, f"--git-dir={origin}", "ls-tree", "-r", "--name-only", "main")


def test_publishing_never_rewrites_the_working_tree(repo, tmp_path) -> None:
    """公開のための作り直しは作業ツリーの外で行う。後の手順は、作業の定義と同じ版のモジュールで動き続ける。"""
    origin, wt = repo
    _other_pushes(tmp_path, origin, "raw/2026-W50.json", "theirs: a newer module or data")
    (wt / "raw" / "2026-W50.json").write_text("mine, not published")
    (wt / "data" / "predictions.json").write_text("{}")
    head_before = _git(wt, "rev-parse", "HEAD").strip()
    commit = lj.commit_and_push(wt, ("data",), "auto: x", log=_log())
    assert _head(origin) == commit
    assert _files(origin) == ["data/predictions.json"]
    assert _git(origin.parent, f"--git-dir={origin}", "show", "main:raw/2026-W50.json") == \
        "theirs: a newer module or data"                                 # ほかの変更は消さない
    assert (wt / "raw" / "2026-W50.json").read_text() == "mine, not published"   # 作業ツリーはそのまま
    assert _git(wt, "rev-parse", "HEAD~1").strip() == head_before      # 自分のコミットだけを積む（作り直さない）


def test_a_conflicting_change_is_not_sent_and_the_commit_is_undone(repo, tmp_path) -> None:
    origin, wt = repo
    base = _git(wt, "rev-parse", "HEAD").strip()
    _other_pushes(tmp_path, origin, "data/keep.json", "theirs")
    published = _head(origin)
    (wt / "data" / "keep.json").write_text("mine")
    with pytest.raises(lj.NotSent, match="ぶつかる"):
        lj.commit_and_push(wt, ("data",), "auto: x", log=_log())
    assert _head(origin) == published and _git(wt, "rev-parse", "HEAD").strip() == base
    assert (wt / "data" / "keep.json").read_text() == "mine"


def test_fetch_main_reads_the_remote_whatever_the_fetch_config(repo, tmp_path) -> None:
    """remote.origin.fetch がほかのブランチだけを追っていても、公開先の main の今の版を読む。"""
    origin, wt = repo
    _git(wt, "config", "remote.origin.fetch", "+refs/heads/odds-live:refs/remotes/origin/odds-live")
    _other_pushes(tmp_path, origin, "data/theirs.json", "x")
    tip = lj._fetch_main(wt)
    assert tip == _head(origin) and lj._contains(wt, tip, tip)
    _git(wt, "commit", "-q", "--allow-empty", "-m", "local only")
    assert not lj._contains(wt, _git(wt, "rev-parse", "HEAD").strip(), tip)


def test_an_unclear_push_failure_stops_even_if_nothing_is_there_yet(repo, monkeypatch, tmp_path) -> None:
    """通信が切れて失敗した（断られてはいない）が、公開先にはまだ無い：送れなかったと確定できないので止める。"""
    origin, wt = repo
    real = subprocess.run

    def dropped(cmd, *a, **k):
        if cmd[:2] == ["git", "push"]:
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: the remote end hung up unexpectedly")
        return real(cmd, *a, **k)
    monkeypatch.setattr(lj.subprocess, "run", dropped)
    job = lj.Job("t", (_step(tmp_path, "a", "open('data/q.json','w').write('1')"),
                       lj.Commit(("data",), "a", on_fail="keep"),
                       _step(tmp_path, "never", "open('data/never.json','w').write('x')")), paths=("data",))
    with pytest.raises(RuntimeError) as err:
        lj.run_job(job, wt, Path(sys.executable), {}, _log())
    assert not isinstance(err.value, lj.NotSent) and "確定できない" in str(err.value)
    assert not (wt / "data" / "never.json").exists()


def test_refused_reads_porcelain() -> None:
    assert lj._refused("To x\n!\tabc:refs/heads/main\t[rejected] (fetch first)\nDone\n")
    assert lj._refused("To x\n!\tabc:refs/heads/main\t[remote rejected] (pre-receive hook declined)\nDone\n")
    assert not lj._refused("")
    assert not lj._refused("To x\n!\tabc:refs/heads/main\t[remote failure] (remote failed to report status)\nDone\n")
    assert not lj._refused("To x\n!\tabc:refs/heads/main-old\t[rejected] (fetch first)\nDone\n")
    assert not lj._refused("To x\n!\tabc:refs/heads/x/refs/heads/main\t[rejected] (fetch first)\nDone\n")


def test_undo_never_drops_a_published_commit_with_the_same_subject(repo, tmp_path) -> None:
    """同じ件名（同じ週の再実行など）の公開済みのコミットを、取り消しで消さない（SHA で追う）。"""
    origin, wt = repo
    _other_pushes(tmp_path, origin, "data/predictions.json", "same")    # 同じ中身がほかから先に入った
    _git(tmp_path / "other", "commit", "-q", "--amend", "-m", "auto: x", "--author", "o <o@example.invalid>")
    _git(tmp_path / "other", "push", "-q", "-f", "origin", "HEAD:main")
    published = _head(origin)
    (wt / "data" / "predictions.json").write_text("same")
    assert lj.commit_and_push(wt, ("data",), "auto: x", log=_log()) is None   # 作り直すと空：送るものが無い
    assert _head(origin) == published                                     # 公開済みのコミットはそのまま


def test_other_untracked_changes_are_left_alone(repo, tmp_path) -> None:
    origin, wt = repo
    _other_pushes(tmp_path, origin, "data/odds_history/x.json", "{}")
    (wt / "data" / "predictions.json").write_text("{}")
    (wt / "raw" / "new.json").write_text("untracked, not published")
    commit = lj.commit_and_push(wt, ("data/predictions.json",), "auto: x", log=_log())
    assert _head(origin) == commit and (wt / "raw" / "new.json").read_text() == "untracked, not published"
    assert "raw/new.json" in _git(wt, "status", "--porcelain")          # 未追跡のまま（触らない）


def test_commit_and_push_commits_only_the_paths(repo) -> None:
    origin, wt = repo
    (wt / "data" / "predictions.json").write_text("{}")
    (wt / "stray.txt").write_text("not committed")
    commit = lj.commit_and_push(wt, ("raw", "data"), "auto: x", log=_log())
    assert commit == _head(origin) and _files(origin) == ["data/predictions.json"]
    assert lj.commit_and_push(wt, ("raw", "data"), "auto: x", log=_log()) is None


def _other_pushes(tmp_path: Path, origin: Path, rel: str, text: str) -> None:
    other = tmp_path / "other"
    if not other.exists():
        _git(tmp_path, "clone", "-q", str(origin), str(other))
    _git(other, "pull", "-q", "origin", "main")
    (other / rel).parent.mkdir(parents=True, exist_ok=True)
    (other / rel).write_text(text)
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", f"other {rel}")
    _git(other, "push", "-q", "origin", "HEAD:main")


def test_guard_does_not_overwrite_predictions_published_by_another_path(repo, tmp_path) -> None:
    origin, wt = repo
    base = _git(wt, "rev-parse", "HEAD").strip()
    _other_pushes(tmp_path, origin, "data/predictions.json", '{"by": "github"}')
    published = _head(origin)
    (wt / "data" / "predictions.json").write_text('{"by": "mac"}')
    with pytest.raises(RuntimeError, match="ほかの経路"):
        lj.commit_and_push(wt, ("raw", "data"), "auto: x", log=_log(),
                           guard=(base, ("raw/2026-W50.json", "data/predictions.json", "data/snapshots")))
    assert _head(origin) == published and _git(wt, "rev-parse", "HEAD").strip() == base


def test_push_goes_on_top_of_unrelated_changes_with_a_dirty_tree(repo, tmp_path) -> None:
    origin, wt = repo
    base = _git(wt, "rev-parse", "HEAD").strip()
    _other_pushes(tmp_path, origin, "data/odds_history/x.json", "{}")   # 直前オッズの観測など
    (wt / "data" / "predictions.json").write_text("{}")
    (wt / "raw" / "2026-W50.json").write_text("changed but not committed")
    commit = lj.commit_and_push(wt, ("data",), "auto: x", log=_log(),
                                guard=(base, ("data/predictions.json",)))
    assert _head(origin) == commit
    assert (wt / "raw" / "2026-W50.json").read_text() == "changed but not committed"


# ------------------------------------------------------------------ raceday_auto pipeline

class _Fake:
    def __init__(self, monkeypatch, now: datetime.datetime, targets, before: dict, after: dict,
                 steps_ok: bool = True, raw: dict | None = None, commit: str | None = "c1") -> None:
        self.calls: list[str] = []
        self.logged: list[tuple[str, dict]] = []
        snaps = [before, after]
        monkeypatch.setattr(ra, "now_jst", lambda: now)
        monkeypatch.setattr(ra, "prepare_worktree", lambda *a, **k: (Path("/wt"), "sha1"))
        monkeypatch.setattr(ra, "run", lambda *a, **k: "")
        monkeypatch.setattr(ra, "expected_today", lambda wt, day: targets)
        monkeypatch.setattr(ra, "log", lambda event, **f: self.logged.append((event, f)))
        monkeypatch.setattr(ra, "cmd_tickets", lambda: self.calls.append("tickets") or 0)
        monkeypatch.setattr(lj, "read_snapshots", lambda wt, t: snaps.pop(0) if len(snaps) > 1 else snaps[0])
        built = list(after)
        monkeypatch.setattr(lj, "read_raw", lambda wt, week: raw if raw is not None else
                            _raw(now.strftime("%H:%M"), built))

        def run_job(job, wt, python, ctx, log, commit=None, stream=False):
            self.calls.append(f"{job.name} {ctx['week']} {ctx['dates']}")
            return steps_ok, [{"step": "テスト" if steps_ok else "raw ビルド", "rc": 0 if steps_ok else 1}]

        def push(wt, paths, message, log, guard=None):
            self.calls.append(f"push {message} guard={guard}")
            return commit

        monkeypatch.setattr(lj, "run_job", run_job)
        monkeypatch.setattr(lj, "commit_and_push", push)

    def events(self) -> list[str]:
        return [e for e, _ in self.logged]


def test_pipeline_skips_when_this_slot_is_already_done(monkeypatch) -> None:
    done = {A: _snap("09:50"), B: _snap("09:51")}
    f = _Fake(monkeypatch, _t("10:15"), [A, B], done, done)
    assert ra.cmd_pipeline() == 0 and f.calls == [] and f.events() == ["pipeline_skip"]


def test_pipeline_runs_publishes_with_a_guard_and_makes_tickets(monkeypatch) -> None:
    f = _Fake(monkeypatch, _t("09:47"), [A, B], {}, {A: _snap("09:47"), B: _snap("09:47")})
    assert ra.cmd_pipeline() == 0
    assert f.calls == ["pipeline 2026-W50 ['2026-12-13']",
                       "push auto: 2026-W50 予想生成 guard=('sha1', ('raw/2026-W50.json', 'data/predictions.json', "
                       "'data/snapshots'))", "tickets"]


def test_pipeline_does_not_publish_a_partial_fetch(monkeypatch) -> None:
    raw = _raw("12:47", [A], [A, B], [{"stage": "race", "venue": "阪神", "race_no": 11}])
    f = _Fake(monkeypatch, _t("12:47"), [A, B], {}, {A: _snap("12:47"), B: _snap("12:47")}, raw=raw)
    assert ra.cmd_pipeline() == 1
    assert f.calls == ["pipeline 2026-W50 ['2026-12-13']"] and f.events()[-1] == "pipeline_not_published"


def test_pipeline_with_unknown_targets_publishes_but_reports_failure(monkeypatch) -> None:
    f = _Fake(monkeypatch, _t("12:47"), None, {}, {A: _snap("12:47")})
    assert ra.cmd_pipeline() == 1 and f.calls[-1] == "tickets"


def test_pipeline_does_not_push_when_a_required_step_fails(monkeypatch) -> None:
    f = _Fake(monkeypatch, _t("09:47"), [A], {}, {}, steps_ok=False)
    assert ra.cmd_pipeline() == 1 and len(f.calls) == 1 and f.events()[-1] == "pipeline_failed"


def test_pipeline_before_the_first_slot_does_nothing(monkeypatch) -> None:
    f = _Fake(monkeypatch, _t("08:30"), [A], {}, {})
    assert ra.cmd_pipeline() == 0 and f.calls == []


# ------------------------------------------------------------------ results・late-odds・manual

class _JobFake:
    def __init__(self, monkeypatch, results: list[dict], ok: bool = True) -> None:
        self.seen: list[tuple[str, dict, bool]] = []
        monkeypatch.setattr(ra, "now_jst", lambda: _t("17:00"))
        monkeypatch.setattr(ra, "prepare_worktree", lambda *a, **k: (Path("/wt"), "sha1"))
        monkeypatch.setattr(ra, "run", lambda *a, **k: "")
        monkeypatch.setattr(ra, "log", lambda *a, **k: None)
        monkeypatch.setattr(lj, "run_job", lambda job, wt, py, ctx, log, commit=None, stream=False:
                            self.seen.append((job.name, ctx, stream)) or (ok, results))


def test_results_defaults_to_this_week_and_reports_research_failures(monkeypatch) -> None:
    f = _JobFake(monkeypatch, [{"step": "a", "rc": 0}, {"step": "b", "rc": None}])
    assert ra.cmd_results() == 0 and f.seen == [("results", {"week": "2026-W50", "args": []}, False)]
    f = _JobFake(monkeypatch, [{"step": "market-mix-v1 の評価", "rc": 1}])
    assert ra.cmd_results("2026-W42", ["--refetch"]) == 1
    assert f.seen[0][1] == {"week": "2026-W42", "args": ["--refetch"]}


def test_late_odds_uses_today_unless_given(monkeypatch) -> None:
    f = _JobFake(monkeypatch, [])
    assert ra.cmd_late_odds() == 0 and f.seen == [("late-odds", {"week": "2026-W50", "date": "2026-12-13"}, False)]
    ra.cmd_late_odds("2026-W51", "2026-12-14")
    assert f.seen[-1][1] == {"week": "2026-W51", "date": "2026-12-14"}


def test_manual_uses_default_args_unless_given_and_streams(monkeypatch) -> None:
    f = _JobFake(monkeypatch, [])
    assert ra.cmd_manual("pedigree-backfill") == 0
    assert f.seen[-1] == ("pedigree-backfill", {"week": "", "args": ["--limit", "200"]}, True)
    ra.cmd_manual("pedigree-backfill", None, ["--limit", "50"])
    assert f.seen[-1][1]["args"] == ["--limit", "50"]
    with pytest.raises(RuntimeError, match="--week"):
        ra.cmd_manual("quality-reaudit")


def test_cli_parses_manual_results_and_odds_live(monkeypatch) -> None:
    seen: list = []
    monkeypatch.setattr(lj, "bot_env", lambda: {})
    monkeypatch.setattr(ra, "CODE_SHA", None)
    assert ra.main(["results"]) == 2                     # 入口（写しの版）を通さずには動かない
    monkeypatch.setattr(ra, "CODE_SHA", "abc123")
    monkeypatch.setattr(ra, "locked", lambda: __import__("contextlib").nullcontext())
    monkeypatch.setattr(ra, "cmd_manual", lambda n, w, a: seen.append(("manual", n, w, a)) or 0)
    monkeypatch.setattr(ra, "cmd_results", lambda w, a: seen.append(("results", w, a)) or 0)
    monkeypatch.setattr(ra, "cmd_odds_live", lambda d: seen.append(("odds-live", d)) or 0)
    assert ra.main(["manual", "history-inventory", "--week", "2026-W40", "--", "--race-id", "x"]) == 0
    assert ra.main(["results", "--week", "2026-W42", "--", "--refetch"]) == 0
    assert ra.main(["results"]) == 0
    assert ra.main(["odds-live", "--date", "2026-12-14"]) == 0
    assert seen == [("manual", "history-inventory", "2026-W40", ["--race-id", "x"]),
                    ("results", "2026-W42", ["--refetch"]), ("results", None, []), ("odds-live", "2026-12-14")]
    with pytest.raises(SystemExit):
        ra.main(["manual"])


# ------------------------------------------------------------------ odds-live

def test_odds_live_runs_the_day_on_its_own_branch_and_lock(tmp_path, monkeypatch) -> None:
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "t")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@example.invalid")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(origin), str(seed))
    (seed / "README").write_text("x")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "init")
    _git(seed, "push", "-q", "origin", "HEAD:main", "HEAD:odds-live")
    _git(tmp_path, "clone", "-q", str(origin), "repo")
    monkeypatch.setattr(ra, "REPO", tmp_path / "repo")
    monkeypatch.setattr(ra, "CODE_SHA", None)    # 入口から動いたテスト（WEEKEND3CARDS_CODE_SHA あり）でも、仮の origin の main を使う
    monkeypatch.setattr(ra, "ODDS_CODE", tmp_path / "odds-code")
    monkeypatch.setattr(ra, "ODDS_DATA", tmp_path / "odds-data")
    monkeypatch.setattr(ra, "ODDS_LOCK", tmp_path / "odds.lock")
    monkeypatch.setattr(ra, "now_jst", lambda: _t("06:40"))
    monkeypatch.setattr(ra, "log", lambda *a, **k: None)
    monkeypatch.setattr(ra, "odds_live_test", lambda code: None)
    plan = [lj.EXIT_MORE, lj.EXIT_TIMEOUT, lj.EXIT_DONE]

    def capture(code, day, data, deadline):
        n = 3 - len(plan)
        (data / "20261213" / "races").mkdir(parents=True, exist_ok=True)
        (data / "20261213" / "races" / f"obs{n}.json").write_text("{}")
        return plan.pop(0)

    monkeypatch.setattr(ra, "odds_live_capture", capture)
    assert ra.cmd_odds_live() == 0
    log = _git(tmp_path, f"--git-dir={origin}", "log", "--format=%s", "odds-live").splitlines()
    assert log[0] == "odds-live: 2026-12-13 の記録 (run 20261213064000-1)" and len(log) == 1 + 1 + 3 + 1
    files = _git(tmp_path, f"--git-dir={origin}", "ls-tree", "-r", "--name-only", "odds-live").split()
    assert {"20261213/runs/20261213064000-1.started.json", "20261213/runs/20261213064000-1.json",
            "20261213/races/obs0.json", "20261213/races/obs2.json"} <= set(files)
    ended = json.loads(_git(tmp_path, f"--git-dir={origin}", "show",
                            "odds-live:20261213/runs/20261213064000-1.json"))
    assert ended["exit_code"] == lj.EXIT_DONE and ended["event"] == "launchd"
    assert "README" in _git(tmp_path, f"--git-dir={origin}", "ls-tree", "--name-only", "main")   # main は触らない
    assert _git(tmp_path, f"--git-dir={origin}", "log", "--format=%s", "main").splitlines() == ["init"]


def test_odds_live_does_nothing_while_another_run_holds_the_lock(tmp_path, monkeypatch) -> None:
    import fcntl
    monkeypatch.setattr(ra, "ODDS_LOCK", tmp_path / "odds.lock")
    monkeypatch.setattr(ra, "log", lambda *a, **k: None)
    monkeypatch.setattr(ra, "_odds_live", lambda day: pytest.fail("重ねて動いた"))
    with (tmp_path / "odds.lock").open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        import multiprocessing
        ctx = multiprocessing.get_context("fork")
        q = ctx.Queue()
        p = ctx.Process(target=lambda: q.put(ra.cmd_odds_live()))
        p.start()
        p.join(10)
        assert q.get(timeout=5) == 0


# ------------------------------------------------------------------ launchd

def test_launchd_registers_every_job_at_the_original_times() -> None:
    jobs = raceday_launchd.JOBS
    assert set(jobs) == {"odds-live", "pipeline", "tickets", "late-odds", "results"}
    assert all(cmd in ra.COMMANDS for cmd, _ in jobs.values())
    assert jobs["pipeline"][1] == [(9, 47), (10, 15), (12, 47), (13, 15)]
    assert jobs["odds-live"][1][0] == (6, 40) and jobs["results"][1] == [(17, 0), (19, 17)]
    plist = raceday_launchd.plist("late-odds", *jobs["late-odds"])
    assert plist["ProgramArguments"][-1] == "late-odds"
    # 動かすのはリポジトリの外に写した入口（版ごとの写しから raceday_auto.py を動かす）。python は .venv
    assert plist["ProgramArguments"][1] == str(raceday_launchd.LAUNCHER)
    assert not str(raceday_launchd.LAUNCHER).startswith(str(REPO))
    assert plist["EnvironmentVariables"]["WEEKEND3CARDS_REPO"] == str(raceday_launchd.REPO)
    assert plist["ProgramArguments"][0].endswith(".venv/bin/python")
    assert {"Weekday": 6, "Hour": 15, "Minute": 10} in plist["StartCalendarInterval"]


def test_launchd_status_reads_pid_and_last_exit() -> None:
    listed = "PID\tStatus\tLabel\n123\t0\tcom.weekend3cards.raceday.odds-live\n-\t1\tcom.weekend3cards.raceday.results\n"
    assert raceday_launchd.list_state(listed)["com.weekend3cards.raceday.results"] == ("-", "1")
    assert raceday_launchd.list_state(listed)["com.weekend3cards.raceday.odds-live"] == ("123", "0")


def test_launcher_runs_an_immutable_snapshot_of_origin_main(tmp_path, monkeypatch) -> None:
    """入口は origin/main の版ごとの写しを作り、写しは書き換えない（開発のブランチ・同時の起動に左右されない）。"""
    from scripts import raceday_launcher as rl
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "t")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@example.invalid")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), "dev")
    dev = tmp_path / "dev"
    (dev / "scripts").mkdir()
    (dev / "scripts" / "raceday_auto.py").write_text("v1")
    _git(dev, "add", "-A")
    _git(dev, "commit", "-q", "-m", "v1")
    _git(dev, "push", "-q", "origin", "HEAD:main")
    _git(dev, "checkout", "-q", "-b", "feature")                 # 開発のブランチ（本番には出ない）
    (dev / "scripts" / "raceday_auto.py").write_text("dev")
    _git(dev, "commit", "-qam", "dev")
    root, lock = tmp_path / "code", tmp_path / "launch.lock"
    first = rl.snapshot(dev, root, lock)
    assert (first / "scripts" / "raceday_auto.py").read_text() == "v1"
    assert rl.snapshot(dev, root, lock) == first                  # 同じ版なら同じ写し
    # fetch の設定がほかのブランチだけを追っていても、origin/main を取り直す（refspec を明示）
    _git(dev, "config", "remote.origin.fetch", "+refs/heads/odds-live:refs/remotes/origin/odds-live")
    other = tmp_path / "other"                                    # main が進む
    _git(tmp_path, "clone", "-q", str(origin), str(other))
    (other / "scripts" / "raceday_auto.py").write_text("v2")
    _git(other, "commit", "-qam", "v2")
    _git(other, "push", "-q", "origin", "HEAD:main")
    second = rl.snapshot(dev, root, lock)
    assert second != first and (second / "scripts" / "raceday_auto.py").read_text() == "v2"
    assert (first / "scripts" / "raceday_auto.py").read_text() == "v1"     # 前の写しは書き換えない
    assert not [d for d in root.iterdir() if d.name.startswith(".tmp-")]


def test_bot_identity_for_public_commits() -> None:
    env = lj.bot_env()
    assert env["GIT_AUTHOR_NAME"] == env["GIT_COMMITTER_NAME"] == "weekend3cards-bot"
    assert env["GIT_AUTHOR_EMAIL"] == "actions@users.noreply.github.com"


def test_odds_live_skips_a_day_that_already_finished(monkeypatch) -> None:
    shown = {"20261213/runs/1-1.started.json": "{}", "20261213/runs/1-1.json": json.dumps({"exit_code": 1}),
             "20261213/runs/2-1.json": json.dumps({"exit_code": 3})}

    def run(args, cwd=None, check=True):
        if args[1] == "ls-tree":
            return "\n".join(shown)
        if args[1] == "show":
            return shown[args[2].split(":", 1)[1]]
        return ""

    monkeypatch.setattr(ra, "run", run)
    assert ra.odds_live_done("2026-12-13")
    del shown["20261213/runs/2-1.json"]
    assert not ra.odds_live_done("2026-12-13")             # 途中で止まった（3 で終わっていない）なら続きを取る


def test_launcher_passes_the_snapshot_version_and_jobs_pin_to_it(tmp_path, monkeypatch) -> None:
    from scripts import raceday_launcher as rl
    code = tmp_path / "code" / "abc123"
    monkeypatch.setattr(rl, "snapshot", lambda repo: code)
    monkeypatch.setenv("WEEKEND3CARDS_REPO", str(tmp_path / "repo"))
    monkeypatch.delenv("WEEKEND3CARDS_CODE_SHA", raising=False)
    execs: list = []
    monkeypatch.setattr(rl.os, "execv", lambda exe, args: execs.append(args))
    rl.main(["pipeline"])
    assert execs[0][1:] == [str(code / "scripts" / "raceday_auto.py"), "pipeline"]
    assert rl.os.environ["WEEKEND3CARDS_CODE_SHA"] == "abc123"
    monkeypatch.delenv("WEEKEND3CARDS_CODE_SHA")
    # 作業は、作業ツリーをこの版に固定する（定義と、python -m で動かすモジュールを同じ版に）
    pinned: list = []
    monkeypatch.setattr(ra, "CODE_SHA", "abc123")
    monkeypatch.setattr(ra, "prepare_worktree", lambda *a, **k: pinned.append(k.get("pin")) or (Path("/wt"), "abc123"))
    monkeypatch.setattr(ra, "run", lambda *a, **k: "")
    monkeypatch.setattr(ra, "log", lambda *a, **k: None)
    monkeypatch.setattr(lj, "run_job", lambda *a, **k: (True, []))
    ra.cmd_late_odds()
    ra.cmd_results()
    assert pinned == ["abc123", "abc123"]


def test_a_push_that_fails_after_reaching_the_remote_counts_as_sent(repo, monkeypatch) -> None:
    """push が失敗を返しても（応答が途切れた）、公開先に入っていれば送れたものとして扱う。"""
    origin, wt = repo
    real = subprocess.run

    def flaky(cmd, *a, **k):
        out = real(cmd, *a, **k)
        if cmd[:2] == ["git", "push"]:
            return subprocess.CompletedProcess(cmd, 128, "", "connection reset")
        return out
    monkeypatch.setattr(lj.subprocess, "run", flaky)
    (wt / "data" / "p.json").write_text("{}")
    commit = lj.commit_and_push(wt, ("data",), "auto: x", log=_log())
    assert _head(origin) == commit


def test_when_the_remote_cannot_be_read_the_job_stops(repo, monkeypatch, tmp_path) -> None:
    """送れたかどうか確かめられなければ、NotSent（後へ進む）ではなく止める。"""
    origin, wt = repo
    real = subprocess.run

    def offline(cmd, *a, **k):
        if cmd[:2] in (["git", "push"], ["git", "fetch"]):
            return subprocess.CompletedProcess(cmd, 128, "", "network down")
        return real(cmd, *a, **k)
    monkeypatch.setattr(lj.subprocess, "run", offline)
    (wt / "data" / "p.json").write_text("{}")
    with pytest.raises(RuntimeError) as err:
        lj.commit_and_push(wt, ("data",), "auto: x", log=_log())
    assert not isinstance(err.value, lj.NotSent)
    job = lj.Job("t", (_step(tmp_path, "a", "open('data/q.json','w').write('1')"),
                       lj.Commit(("data",), "a", on_fail="keep"),
                       _step(tmp_path, "never", "open('data/never.json','w').write('x')")), paths=("data",))
    with pytest.raises(RuntimeError):
        lj.run_job(job, wt, Path(sys.executable), {}, _log())
    assert not (wt / "data" / "never.json").exists()


def test_a_second_commit_after_a_replayed_one_sends_only_its_own_change(repo, tmp_path) -> None:
    """最初の区切りを作り直して公開した後、2つ目の区切りも自分の差分だけが送られる。"""
    origin, wt = repo
    _other_pushes(tmp_path, origin, "data/theirs.json", "theirs")
    job = lj.Job("t", (
        _step(tmp_path, "a", "open('data/a.json','w').write('1')"), lj.Commit(("data/a.json",), "a"),
        _step(tmp_path, "b", "open('data/b.json','w').write('2')"), lj.Commit(("data/b.json",), "b"),
    ), paths=("data",))
    ok, _ = lj.run_job(job, wt, Path(sys.executable), {}, _log())
    assert ok
    assert _git(origin.parent, f"--git-dir={origin}", "log", "--format=%s", "main").splitlines()[:3] == \
        ["b", "a", "other data/theirs.json"]
    for f, body in (("data/theirs.json", "theirs"), ("data/a.json", "1"), ("data/b.json", "2")):
        assert _git(origin.parent, f"--git-dir={origin}", "show", f"main:{f}") == body
    assert not (wt / "data" / "theirs.json").exists()            # 作業ツリーは書き換えない


def test_a_job_relaunches_when_main_moved_while_it_waited(monkeypatch) -> None:
    """ロックを待つ間に main が進んだら、古いコードで新しいデータ（や古いデータ）を扱わず、入口から動かし直す。"""
    calls: list = []

    def fake_run(cmd, cwd=None, check=True):
        calls.append(cmd)
        return {"--is-shallow-repository": "false"}.get(cmd[-1], "")
    monkeypatch.setattr(ra, "run", fake_run)
    monkeypatch.setattr(ra, "fetch_branch", lambda repo, branch: "newsha")
    with pytest.raises(ra.Relaunch):
        ra.prepare_worktree(pin="oldsha")
    assert not any(c[:3] == ["git", "checkout", "-q"] for c in calls)        # 古い版にはそろえない
    assert ra.prepare_worktree(Path("/wt"), pin="newsha") == (Path("/wt"), "newsha")

    execs: list = []
    monkeypatch.setattr(ra, "CODE_SHA", "oldsha")
    monkeypatch.setattr(lj, "bot_env", lambda: {})
    monkeypatch.setattr(ra, "log", lambda *a, **k: None)
    held: list = []

    @__import__("contextlib").contextmanager
    def lock():
        held.append(True)
        try:
            yield
        finally:
            held.pop()
    monkeypatch.setattr(ra, "locked", lock)
    monkeypatch.setattr(ra, "cmd_late_odds", lambda *a: (_ for _ in ()).throw(ra.Relaunch("newsha")))
    monkeypatch.setattr(ra.os, "execv", lambda exe, args: execs.append((args, bool(held))))
    monkeypatch.setenv("WEEKEND3CARDS_LAUNCHER", "/app/launcher.py")
    monkeypatch.delenv("WEEKEND3CARDS_RELAUNCH", raising=False)
    ra.main(["late-odds", "--date", "2026-12-13"])
    args, locked_at_exec = execs[-1]
    assert args[1:] == ["/app/launcher.py", "late-odds", "--date", "2026-12-13"]
    assert not locked_at_exec                                                    # ロックを放してから動かし直す
    assert ra.os.environ["WEEKEND3CARDS_RELAUNCH"] == "1"
    monkeypatch.setenv("WEEKEND3CARDS_RELAUNCH", str(ra.RELAUNCH_MAX))           # 進み続けるならやめる
    assert ra.main(["late-odds"]) == 1 and len(execs) == 1


def test_fetch_branch_reads_what_this_fetch_got_not_the_shared_ref(repo, tmp_path) -> None:
    """共有の origin/main がほかの fetch で古い版に戻されていても、この fetch が取った版を返す。後に ref を残さない。"""
    from scripts import raceday_launcher as rl
    origin, wt = repo
    old = _git(wt, "rev-parse", "HEAD").strip()
    _other_pushes(tmp_path, origin, "data/theirs.json", "x")
    _git(wt, "config", "remote.origin.fetch", "+refs/heads/odds-live:refs/remotes/origin/odds-live")
    assert rl.fetch_branch(wt, "main") == _head(origin)
    assert _git(wt, "rev-parse", "origin/main").strip() == _head(origin)      # 共有の ref も前に進める
    _other_pushes(tmp_path, origin, "data/theirs2.json", "y")
    real = subprocess.run

    def racing(cmd, *a, **k):                                                # fetch が返った直後に、並行の fetch が戻す
        out = real(cmd, *a, **k)
        if "fetch" in cmd:
            real(["git", "-C", str(wt), "update-ref", "refs/remotes/origin/main", old])
        return out
    import unittest.mock
    with unittest.mock.patch.object(rl.subprocess, "run", racing):
        assert rl.fetch_branch(wt, "main") == _head(origin)
    assert _git(wt, "rev-parse", "origin/main").strip() == _head(origin)
    assert not _git(wt, "for-each-ref", "refs/weekend3cards").strip()
    # 共有の ref を、ほかのプロセスがロックしている最中でも、取った版を返す（共有の ref は更新できなくてよい）
    _other_pushes(tmp_path, origin, "data/theirs3.json", "z")
    common = Path(_git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    held = common / "refs" / "remotes" / "origin" / "main.lock"
    held.parent.mkdir(parents=True, exist_ok=True)
    held.write_text("")
    try:
        assert rl.fetch_branch(wt, "main") == _head(origin)
    finally:
        held.unlink()
    # 共有の ref がまだ無いときは作る（ほかが先に作っていれば上書きしない：旧値ゼロを渡す）
    _git(wt, "update-ref", "-d", "refs/remotes/origin/main")
    assert rl.fetch_branch(wt, "main") == _head(origin)
    assert _git(wt, "rev-parse", "origin/main").strip() == _head(origin)
    _git(wt, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    assert rl.fetch_branch(wt, "main") is None
