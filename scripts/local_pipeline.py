"""予想パイプライン（run_pipeline.yml と同じ手順）を、手元の Mac mini で動かす。

なぜ：2026-12-12 から、GitHub Actions から頼むとリーディング（騎手・調教師）の API が 403 を返す
（同じ実行の出馬表などは取れ、Mac mini からは今も取れる）。12/12 の予想は騎手・調教師の成績が全頭抜けた。
データの取得を Mac mini に移す最初の段として、予想の生成をここで行う（docs/RACEDAY_AUTO.md）。

手順は run_pipeline.yml と同じ（STEPS）。テスト → raw → 馬場 → オッズ観測 → 予想 → 研究の発走前記録 →
context → 監査 manifest → 品質ゲート → raw/ と data/ をコミットして main に push。
「失敗しても止めない」印（keep_going）の手順は、ワークフローの continue-on-error と同じ扱い。

scripts/raceday_auto.py の ``pipeline`` から、専用の作業ツリー・ロックの中で呼ぶ。予想の式・成績・UI は変えない。
"""
from __future__ import annotations

import datetime
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

JST = datetime.timezone(datetime.timedelta(hours=9))
SLOTS = ("09:47", "12:47")           # 予想を作る時刻（run_pipeline.yml の定時と同じ）
FRESH_MARGIN = datetime.timedelta(minutes=5)   # 時刻の少し前に凍結した版も、その時刻の分と数える
# この時刻を過ぎたら公開しない（GitHub 側の保険 kick_pipeline.TARGETS より前。両方が同じ時刻の分を公開しないように）
PUBLISH_DEADLINE = datetime.timedelta(minutes=58)
COMMIT_PATHS = ("raw", "data")
# 公開の直前に、ほかの経路（GitHub 側の保険・手での実行）がこれを先に変えていたら公開しない
PUBLISHED = ("raw/{week}.json", "data/predictions.json", "data/snapshots")
PUSH_RETRIES = 4


@dataclass(frozen=True)
class Step:
    name: str
    args: tuple[str, ...]           # python -m のあと（{week} {dates...} を置き換える）
    keep_going: bool = False        # 失敗しても次へ進む（ワークフローの continue-on-error）
    timeout_min: int = 10


STEPS: tuple[Step, ...] = (
    Step("テスト", ("pytest", "-q"), timeout_min=15),
    Step("raw ビルド", ("scraper.build_raw", "--week", "{week}", "--dates", "{dates}"), timeout_min=30),
    Step("JRA 馬場定量値", ("scraper.capture_track_context", "--raw", "raw/{week}.json", "--dates", "{dates}"),
         keep_going=True),
    Step("単勝オッズ観測履歴", ("logic.odds_history", "--raw", "raw/{week}.json", "--phase", "pipeline")),
    Step("predictions ビルド", ("logic.build_predictions", "--week", "{week}")),
    Step("shadow 研究の発走前記録", ("research.prerace_capture", "--week", "{week}", "--phase", "pipeline"),
         keep_going=True),
    Step("speed-v2 発走前記録", ("research.model_evaluation", "capture", "--week", "{week}", "--phase", "pipeline"),
         keep_going=True),
    Step("race-performance-v1 発走前記録",
         ("research.model_evaluation", "capture", "--week", "{week}", "--phase", "pipeline",
          "--config", "config/model_evaluation_race_performance_v1.json"), keep_going=True),
    Step("過去走の棚卸し", ("research.history_inventory", "--week", "{week}"), keep_going=True),
    Step("発走前 context の凍結", ("logic.refresh_context", "--week", "{week}", "--phase", "pipeline"),
         keep_going=True),
    Step("監査 manifest", ("logic.audit_manifest", "--week", "{week}", "--phase", "pipeline"), keep_going=True),
    Step("データ品質ゲート", ("logic.data_quality", "--raw", "raw/{week}.json", "--predictions",
                          "data/predictions.json", "--output", "data/quality_report.json", "--fail-on", "critical")),
)


def target(now: datetime.datetime) -> tuple[str, list[str]]:
    """対象の週（ISO 週）と日付（今日・日本時間）。run_pipeline.yml の「対象の週と日付を決める」と同じ。"""
    day = now.astimezone(JST).date()
    iso = day.isocalendar()
    return f"{iso.year}-W{iso.week:02d}", [day.isoformat()]


def expand(step: Step, week: str, dates: list[str]) -> list[str]:
    out: list[str] = []
    for a in step.args:
        if a == "{dates}":
            out.extend(dates)
        else:
            out.append(a.replace("{week}", week))
    return out


def current_slot(now: datetime.datetime) -> datetime.datetime | None:
    """今の時刻の分（SLOTS のうち、今より前で一番遅いもの）。最初の時刻より前なら None。"""
    now = now.astimezone(JST)
    slot = None
    for hhmm in SLOTS:
        h, m = map(int, hhmm.split(":"))
        t = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if t <= now:
            slot = t
    return slot


def _dt(text: Any) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(JST)
    except ValueError:
        return None


def post_at(race_id: str, post_time: Any) -> datetime.datetime | None:
    """race_id の日付（先頭8桁）と発走時刻 HH:MM。分からなければ None。"""
    try:
        hh, mm = str(post_time).strip().split(":")
        d = datetime.datetime.strptime(race_id[:8], "%Y%m%d")
        return d.replace(hour=int(hh), minute=int(mm), tzinfo=JST)
    except (ValueError, AttributeError):
        return None


def missing_races(targets: list[str] | None, snapshots: dict[str, dict[str, Any] | None],
                  since: datetime.datetime, now: datetime.datetime) -> list[str] | None:
    """凍結版がまだ無いレース。対象が分からなければ None。

    できた＝ data/snapshots/{race_id}.json が pre_race で、since ≤ frozen_at ≤ now、かつ発走（post_time）より前。
    """
    if targets is None:
        return None
    out = []
    for rid in targets:
        snap = snapshots.get(rid) or {}
        frozen = _dt(snap.get("frozen_at"))
        post = post_at(rid, snap.get("post_time"))
        if not (snap.get("pre_race") is True and frozen is not None and post is not None
                and since <= frozen <= now and frozen < post):
            out.append(rid)
    return out


def built_this_run(raw: dict[str, Any] | None, started: datetime.datetime
                   ) -> tuple[list[str], dict[str, str], list[Any]]:
    """この実行の raw の取得記録から（選んだレースの source_ref, 作れたレースの source_ref→race_id, 失敗）。

    この実行の raw でなければ全部空。build_raw は、取れなかったレースの前回の版を raw に残し、予想はその raw からも
    作られるので、この実行で取れたレースかどうかは、取得記録（collection_report）で確かめる。
    """
    raw = raw or {}
    fetched = _dt(raw.get("fetched_at"))
    if fetched is None or fetched < started:
        return [], {}, []
    report = raw.get("collection_report") or {}
    selected = [_ref(e) for e in report.get("selected") or []]
    built = {_ref(e): str(e["race_id"]) for e in report.get("built") or [] if e.get("race_id")}
    return selected, built, list(report.get("failed") or [])


def _ref(entry: dict[str, Any]) -> str:
    return str(entry.get("source_ref") or f"{entry.get('date')}:{entry.get('venue')}{entry.get('race_no')}R")


def publish_targets(targets: list[str] | None, raw: dict[str, Any] | None, started: datetime.datetime) -> list[str]:
    """公開の前に確かめるレース：対象が分かればそれ、分からなければこの実行で作れたレース。"""
    return list(targets) if targets is not None else list(built_this_run(raw, started)[1].values())


def publish_problems(targets: list[str] | None, raw: dict[str, Any] | None,
                     snapshots: dict[str, dict[str, Any] | None], started: datetime.datetime,
                     now: datetime.datetime) -> dict[str, Any]:
    """公開してよいか。問題が無ければ空の dict。

    対象（分からなければ、この実行で選んだレース）の全部が、この実行で取れ（built）、取得の失敗が無く、
    凍結版がこの実行の中（started 以降・今以前・発走前）にできていること。
    """
    selected, built, failed = built_this_run(raw, started)
    problems: dict[str, Any] = {}
    if targets is not None:
        want = list(targets)
        not_built = [r for r in want if r not in set(built.values())]
    else:
        want = [built[ref] for ref in selected if ref in built]
        not_built = [ref for ref in selected if ref not in built]
    if not want and not not_built:
        problems["no_targets"] = True
    if failed:
        problems["fetch_failed"] = failed
    if not_built:
        problems["not_built"] = not_built
    if stale := missing_races(want, snapshots, started, now):
        problems["not_frozen"] = stale
    return problems


def read_snapshots(wt: Path, targets: list[str] | None) -> dict[str, dict[str, Any] | None]:
    out: dict[str, dict[str, Any] | None] = {}
    for rid in targets or []:
        out[rid] = _read_json(wt / "data" / "snapshots" / f"{rid}.json")
    return out


def read_raw(wt: Path, week: str) -> dict[str, Any] | None:
    return _read_json(wt / "raw" / f"{week}.json")


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _git(wt: Path, *args: str) -> None:
    out = subprocess.run(["git", *args], cwd=wt, capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {out.stderr.strip()[-300:]}")


def _paths(wt: Path) -> list[str]:
    return [p for p in COMMIT_PATHS if (wt / p).exists()]


def checkpoint(wt: Path) -> None:
    """ここまでの生成物を index に置く（観測だけの手順が失敗したときに、ここへ戻す）。"""
    if paths := _paths(wt):
        _git(wt, "add", "-A", "--", *paths)


def rollback(wt: Path) -> None:
    """最後の checkpoint へ戻す：変えたファイルを index の版に戻し、新しく作ったファイルを消す。"""
    indexed = [p for p in COMMIT_PATHS
               if subprocess.run(["git", "ls-files", "--", p], cwd=wt, capture_output=True, text=True).stdout.strip()]
    if indexed:
        _git(wt, "checkout", "--", *indexed)
    if paths := _paths(wt):
        _git(wt, "clean", "-fdq", "--", *paths)


def run_steps(wt: Path, python: Path, week: str, dates: list[str], log: Callable[..., None],
              deadline: datetime.datetime | None = None,
              now_fn: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(JST),
              ) -> tuple[bool, list[dict[str, Any]]]:
    """STEPS を順に動かす。（止める失敗が無かったか, 手順ごとの結果）。止める失敗が出たらそこで終える。

    観測だけの手順（keep_going）が失敗したら、その手順の書きかけ（途中まで書いたファイル・.tmp）を捨てて
    前の手順の終わりの状態へ戻してから進む（checkpoint／rollback）。deadline を過ぎたら次の手順へ進まない。
    """
    results: list[dict[str, Any]] = []
    checkpoint(wt)
    for step in STEPS:
        timeout = step.timeout_min * 60
        if deadline is not None:
            left = (deadline - now_fn()).total_seconds()
            if left <= 0:
                results.append({"step": step.name, "rc": -2, "keep_going": step.keep_going})
                log("pipeline_step_failed", **results[-1], tail="公開の締め切りを過ぎた")
                return False, results
            timeout = min(timeout, int(left))
        args = [str(python), "-m", *expand(step, week, dates)]
        try:
            out = subprocess.run(args, cwd=wt, capture_output=True, text=True, timeout=timeout)
            rc, tail = out.returncode, (out.stdout + out.stderr).strip()[-400:]
        except subprocess.TimeoutExpired:
            rc, tail = -1, f"{timeout} 秒で打ち切り"
        result = {"step": step.name, "rc": rc, "keep_going": step.keep_going}
        results.append(result)
        if rc == 0:
            checkpoint(wt)
            log("pipeline_step", **result)
            continue
        log("pipeline_step_failed", **result, tail=tail)
        if not step.keep_going:
            return False, results
        rollback(wt)
    return True, results


def commit_and_push(wt: Path, week: str, base: str, deadline: datetime.datetime, run: Callable[..., str],
                    log: Callable[..., None],
                    now_fn: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(JST)) -> str | None:
    """raw/ と data/ をコミットして main に push する。変更が無ければ None。

    push の直前ごとに締め切り（deadline）を見て、過ぎていたら送らずにやめる。push が重なったら、固定した版 base から
    origin/main までに予想の生成物（PUBLISHED）がほかの経路で変わっていないかを見て、変わっていれば送らずにやめる
    （新しい予想を古い予想で上書きしない）。変わっていなければ載せ直して送り直す。送らなかったときは commit を取り消す。
    """
    run(["git", "add", "-A", "--", *_paths(wt)], cwd=wt)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=wt).returncode == 0:
        return None
    if now_fn() > deadline:
        raise RuntimeError("公開の締め切りを過ぎた（送らない）")
    run(["git", "commit", "-q", "-m", f"auto: {week} 予想生成（Mac mini）"], cwd=wt)
    published = [p.format(week=week) for p in PUBLISHED]
    for attempt in range(PUSH_RETRIES):
        if now_fn() > deadline:
            run(["git", "reset", "-q", "--hard", "HEAD~1"], cwd=wt)
            raise RuntimeError("公開の締め切りを過ぎた（送らない）")
        out = subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=wt, capture_output=True, text=True,
                             timeout=120)
        if out.returncode == 0:
            return run(["git", "rev-parse", "HEAD"], cwd=wt).strip()
        log("push_retry", what="pipeline", attempt=attempt + 1)
        run(["git", "fetch", "-q", "origin", "main"], cwd=wt)
        if subprocess.run(["git", "diff", "--quiet", base, "origin/main", "--", *published], cwd=wt).returncode != 0:
            run(["git", "reset", "-q", "--hard", "HEAD~1"], cwd=wt)
            raise RuntimeError("予想の生成物がほかの経路で先に更新された（送らない）")
        if subprocess.run(["git", "rebase", "-q", "origin/main"], cwd=wt, capture_output=True).returncode != 0:
            run(["git", "rebase", "--abort"], cwd=wt, check=False)
            run(["git", "reset", "-q", "--hard", "HEAD~1"], cwd=wt)
            raise RuntimeError("予想の生成物を origin/main に載せ直せない")
    raise RuntimeError("予想の生成物の push に失敗した")
