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
COMMIT_PATHS = ("raw/", "data/")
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


def missing_races(targets: list[str] | None, snapshots: dict[str, dict[str, Any] | None],
                  slot: datetime.datetime) -> list[str] | None:
    """この時刻の分の凍結版がまだ無いレース。対象が分からなければ None（＝作る側に倒す）。

    できた＝ data/snapshots/{race_id}.json が pre_race で、frozen_at が slot − FRESH_MARGIN 以降。
    """
    if targets is None:
        return None
    out = []
    for rid in targets:
        snap = snapshots.get(rid) or {}
        frozen = _dt(snap.get("frozen_at"))
        if not (snap.get("pre_race") is True and frozen is not None and frozen >= slot - FRESH_MARGIN):
            out.append(rid)
    return out


def _dt(text: Any) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(JST)
    except ValueError:
        return None


def read_snapshots(wt: Path, targets: list[str] | None) -> dict[str, dict[str, Any] | None]:
    out: dict[str, dict[str, Any] | None] = {}
    for rid in targets or []:
        path = wt / "data" / "snapshots" / f"{rid}.json"
        try:
            out[rid] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            out[rid] = None
    return out


def run_steps(wt: Path, python: Path, week: str, dates: list[str],
              log: Callable[..., None]) -> tuple[bool, list[dict[str, Any]]]:
    """STEPS を順に動かす。（止める失敗が無かったか, 手順ごとの結果）。止める失敗が出たらそこで終える。"""
    results = []
    for step in STEPS:
        args = [str(python), "-m", *expand(step, week, dates)]
        try:
            out = subprocess.run(args, cwd=wt, capture_output=True, text=True, timeout=step.timeout_min * 60)
            rc, tail = out.returncode, (out.stdout + out.stderr).strip()[-400:]
        except subprocess.TimeoutExpired:
            rc, tail = -1, f"{step.timeout_min} 分で打ち切り"
        result = {"step": step.name, "rc": rc, "keep_going": step.keep_going}
        results.append(result)
        if rc == 0:
            log("pipeline_step", **result)
            continue
        log("pipeline_step_failed", **result, tail=tail)
        if not step.keep_going:
            return False, results
    return True, results


def commit_and_push(wt: Path, week: str, run: Callable[..., str], log: Callable[..., None]) -> str | None:
    """raw/ と data/ をコミットして main に push する。変更が無ければ None。push が重なれば載せ直して送り直す。"""
    run(["git", "add", *COMMIT_PATHS], cwd=wt)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=wt).returncode == 0:
        return None
    run(["git", "commit", "-q", "-m", f"auto: {week} 予想生成（Mac mini）"], cwd=wt)
    for attempt in range(PUSH_RETRIES):
        out = subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=wt, capture_output=True, text=True,
                             timeout=120)
        if out.returncode == 0:
            return run(["git", "rev-parse", "HEAD"], cwd=wt).strip()
        log("push_retry", what="pipeline", attempt=attempt + 1)
        run(["git", "fetch", "-q", "origin", "main"], cwd=wt)
        if subprocess.run(["git", "rebase", "-q", "origin/main"], cwd=wt, capture_output=True).returncode != 0:
            run(["git", "rebase", "--abort"], cwd=wt, check=False)
            raise RuntimeError("予想の生成物を origin/main に載せ直せない")
    raise RuntimeError("予想の生成物の push に失敗した")
