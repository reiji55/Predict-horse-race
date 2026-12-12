"""取得と記録の作業（もとは GitHub Actions のワークフロー）を、手元の Mac mini で動かすための定義と道具。

なぜ：2026-12-12 から、GitHub Actions から頼むとリーディング（騎手・調教師）の API が 403 を返す
（Mac mini からは取れる）。GitHub の定時実行は数時間遅れることもある。そこで、データの取得と記録を全部
Mac mini に移す。GitHub に残すのは CI（テスト）と Pages だけ（docs/RACEDAY_AUTO.md）。

作業（Job）は、手順（Step：python -m で動かすモジュールと引数）と、コミットの区切り（Commit）の並び。
もとのワークフローの手順・引数・順番・失敗の扱いをそのまま写す（テストで照合する）。

- 手順の失敗の扱い（on_fail）：
  - ``stop``：そこで止める（ワークフローの普通の手順）。まだコミットしていない生成物は公開しない。
  - ``rollback``：その手順の書きかけ（途中まで書いたファイル・.tmp）を捨てて、前の手順の終わりの状態に戻して進む
    （予想パイプラインの観測だけの手順。continue-on-error）。
  - ``keep``：書いたものを残して進む（成績集計の研究の手順。「出力を書いてから終了コード 1」の作り）。
- ``requires``：このパスが無ければ、その手順は飛ばす（ワークフローの「無ければスキップします」）。
- Commit：指定のパスだけをコミットして main に push する。push が重なれば origin/main に載せ直して送り直す。

scripts/raceday_auto.py から、専用の作業ツリー・ロックの中で呼ぶ。予想の式・成績・UI・事前登録した評価は変えない。
"""
from __future__ import annotations

import datetime
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Union

JST = datetime.timezone(datetime.timedelta(hours=9))
PUSH_RETRIES = 4
JRA_VENUES = {"札幌", "函館", "福島", "新潟", "東京", "中山", "中京", "京都", "阪神", "小倉"}


@dataclass(frozen=True)
class Step:
    name: str
    args: tuple[str, ...]           # python -m のあと。{week} {date} は置き換え、{dates} {args} は並びに展開する
    on_fail: str = "stop"           # stop／rollback／keep
    requires: tuple[str, ...] = ()  # どれかが無ければ飛ばす
    timeout_min: int = 20


@dataclass(frozen=True)
class Commit:
    paths: tuple[str, ...]
    message: str                    # {week} {date} {args} を置き換える
    on_fail: str = "stop"           # stop／keep（送れなくても、送らなかったコミットを取り消して次へ進む）


Item = Union[Step, Commit]


@dataclass(frozen=True)
class Job:
    name: str
    items: tuple[Item, ...]
    paths: tuple[str, ...]          # この作業が書くところ（書きかけを捨てる範囲）
    default_args: tuple[str, ...] = ()


def _pytest(*files: str) -> Step:
    return Step("テスト", ("pytest", *files, "-q"), timeout_min=15)


# ------------------------------------------------------------------ 予想パイプライン（run_pipeline.yml）

PIPELINE = Job("pipeline", (
    Step("テスト", ("pytest", "-q"), timeout_min=15),
    Step("raw ビルド", ("scraper.build_raw", "--week", "{week}", "--dates", "{dates}"), timeout_min=30),
    Step("JRA 馬場定量値", ("scraper.capture_track_context", "--raw", "raw/{week}.json", "--dates", "{dates}"),
         on_fail="rollback"),
    Step("単勝オッズ観測履歴", ("logic.odds_history", "--raw", "raw/{week}.json", "--phase", "pipeline")),
    Step("predictions ビルド", ("logic.build_predictions", "--week", "{week}")),
    Step("shadow 研究の発走前記録", ("research.prerace_capture", "--week", "{week}", "--phase", "pipeline"),
         on_fail="rollback"),
    Step("speed-v2 発走前記録", ("research.model_evaluation", "capture", "--week", "{week}", "--phase", "pipeline"),
         on_fail="rollback"),
    Step("race-performance-v1 発走前記録",
         ("research.model_evaluation", "capture", "--week", "{week}", "--phase", "pipeline",
          "--config", "config/model_evaluation_race_performance_v1.json"), on_fail="rollback"),
    Step("過去走の棚卸し", ("research.history_inventory", "--week", "{week}"), on_fail="rollback"),
    Step("発走前 context の凍結", ("logic.refresh_context", "--week", "{week}", "--phase", "pipeline"),
         on_fail="rollback"),
    Step("監査 manifest", ("logic.audit_manifest", "--week", "{week}", "--phase", "pipeline"), on_fail="rollback"),
    Step("データ品質ゲート", ("logic.data_quality", "--raw", "raw/{week}.json", "--predictions",
                          "data/predictions.json", "--output", "data/quality_report.json", "--fail-on", "critical")),
), paths=("raw", "data"))
# 予想パイプラインのコミットは、公開してよいかを確かめてから raceday_auto.cmd_pipeline が行う（PIPELINE_PUBLISHED）
PIPELINE_COMMIT = Commit(("raw", "data"), "auto: {week} 予想生成")
# push が重なったとき、これがほかの経路で先に変わっていたら送らない（新しい予想を古い予想で上書きしない）
PIPELINE_PUBLISHED = ("raw/{week}.json", "data/predictions.json", "data/snapshots")

SLOTS = ("09:47", "12:47")                       # 予想を作る時刻（もとの run_pipeline.yml の定時）
FRESH_MARGIN = datetime.timedelta(minutes=5)     # 時刻の少し前に凍結した版も、その時刻の分と数える

# ------------------------------------------------------------------ 直前オッズ（run_late_odds.yml）

LATE_ODDS = Job("late-odds", (
    _pytest("tests/test_odds_history.py", "tests/test_audit_manifest.py"),
    Step("単勝オッズの軽量取得", ("scraper.capture_late_odds", "--week", "{week}", "--date", "{date}")),
    Step("発走前 context の凍結", ("logic.refresh_context", "--week", "{week}", "--phase", "late"),
         on_fail="rollback"),
    Step("監査 manifest", ("logic.audit_manifest", "--week", "{week}", "--phase", "late"), on_fail="rollback"),
    Commit(("data/odds_history", "data/condition_history", "data/context_snapshots", "data/audit_manifests"),
           "auto: {date} 直前単勝オッズ観測"),
), paths=("raw", "data"))

# ------------------------------------------------------------------ 成績集計（run_results.yml）

RESULTS_TESTS = (
    "tests/test_build_results.py", "tests/test_build_shadow_results.py", "tests/test_fetch_week_results.py",
    "tests/test_model_compare.py", "tests/test_model_registry.py", "tests/test_anomaly_review.py",
    "tests/test_audit_manifest.py", "tests/test_shadow_research.py", "tests/test_forward_diagnostics.py",
    "tests/test_speed_v2_challenger.py", "tests/test_model_evaluation.py", "tests/test_race_performance.py",
    "tests/test_race_performance_evaluation.py", "tests/test_chat_experiment.py", "tests/test_market_audit.py",
    "tests/test_market_baseline.py", "tests/test_market_mix.py", "tests/test_portfolio.py",
    "tests/test_portfolio_shadow.py", "tests/test_edge_trial.py", "tests/test_chat_tickets.py",
)
_RR = "data/race_results.json"

RESULTS = Job("results", (
    _pytest(*RESULTS_TESTS),
    Step("レース結果の取得", ("results.fetch_week_results", "--week", "{week}", "{args}"),
         requires=("raw/{week}.json",), timeout_min=30),
    Step("results.json ビルド", ("results.build_results", "--results", _RR), requires=(_RR, "data/snapshots")),
    Step("想定外好走馬の研究キュー", ("results.anomaly_review", "--results", "data/results.json",
                                "--output", "data/research/anomaly_report.json"),
         on_fail="keep", requires=("data/results.json",)),
    Step("Challenger の採点", ("results.build_shadow_results", "--results", _RR,
                             "--champion-results", "data/results.json"), requires=(_RR, "data/results.json")),
    Step("shadow 研究の採点", ("research.settle", "--results", _RR), on_fail="keep", requires=(_RR,)),
    Step("チャット実験の採点", ("research.chat_experiment", "settle", "--results", _RR), on_fail="keep",
         requires=(_RR, "data/chat_experiments")),
    Step("市場オッズ監査", ("research.market_audit",), on_fail="keep"),
    Step("市場だけの確率の基準線", ("research.market_baseline",), on_fail="keep"),
    Step("3連複ポートフォリオ層", ("research.portfolio",), on_fail="keep"),
    Step("forward diagnostics", ("research.forward_diagnostics", "--results", _RR), on_fail="keep",
         requires=(_RR,)),
    Step("speed-v2 forward 評価", ("research.model_evaluation", "evaluate", "--results", _RR), on_fail="keep",
         requires=(_RR,)),
    Step("race-performance-v1 forward 評価",
         ("research.model_evaluation", "evaluate", "--results", _RR,
          "--config", "config/model_evaluation_race_performance_v1.json",
          "--summary-config", "config/model_evaluation_race_performance_v1_summary.json"), on_fail="keep",
         requires=(_RR,)),
    Commit(("data",), "auto: {week} 成績集計"),
    # 以下は、成績集計の生成物をコミットした版を読むので、その後に動かす（ワークフローと同じ順）
    Step("market-mix-v1 の評価", ("research.market_mix",), on_fail="keep"),
    Commit(("data/research/market_mix",), "auto: {week} market-mix-v1 評価", on_fail="keep"),
    Step("portfolio-shadow-v1 の記録", ("research.portfolio_shadow",), on_fail="keep"),
    Commit(("data/research/portfolio_shadow",), "auto: {week} portfolio-shadow-v1 記録", on_fail="keep"),
    Step("edge-v1 の記録", ("research.edge_trial",), on_fail="keep"),
    Commit(("data/research/edge_loop",), "auto: {week} edge-v1 記録", on_fail="keep"),
    Step("チャットの券の記録の確認", ("research.chat_tickets", "audit"), on_fail="keep"),
    Commit(("data/research/chat_tickets",), "auto: {week} チャットの券の記録の確認", on_fail="keep"),
), paths=("data",))

# ------------------------------------------------------------------ 手で動かす作業（もとの手動のワークフロー）

MANUAL: dict[str, Job] = {j.name: j for j in (
    Job("base-times", (                                                   # run_base_times.yml
        _pytest("tests/test_build_base_times.py"),
        Step("未取得のコースを取得して追記", ("scripts.fill_base_times", "{args}"), timeout_min=120),
        Commit(("config/base_times.json",), "auto: 基準タイム表を追記"),
    ), paths=("config/base_times.json",),
        default_args=("--max-courses", "6", "--start-year", "2023", "--end-year", "2026")),
    Job("history-inventory", (                                            # run_history_inventory.yml
        _pytest("tests/test_history_inventory.py"),
        Step("過去走の棚卸し", ("research.history_inventory", "--week", "{week}", "{args}"), timeout_min=120),
        Commit(("data/research/history_inventory",), "research: {week} 過去走の棚卸し"),
    ), paths=("data/research/history_inventory",), default_args=("--long",)),
    Job("jra-track-archive", (                                            # manual_jra_track_archive.yml
        Step("過去分をすべて読む", ("scripts.backfill_jra_track_archive", "{args}"), timeout_min=120),
        Commit(("data/track/jra_track_archive.csv",), "data: JRA馬場データ（含水率・クッション値）の過去分"),
    ), paths=("data/track",)),
    Job("pedigree-backfill", (                                            # manual_pedigree_backfill.yml
        _pytest("tests/test_pedigree.py"),
        Step("血統の取り込み", ("scripts.backfill_pedigree_races", "--race-ids",
                             "data/pedigree/backfill_race_ids_11R.txt", "{args}"), on_fail="keep", timeout_min=180),
        Commit(("data/pedigree",), "data: 血統の取り込み（過去レース）"),
    ), paths=("data/pedigree",), default_args=("--limit", "200")),
    Job("pedigree-verify", (                                              # manual_pedigree_verify.yml
        Step("実ページで確認", ("scripts.verify_pedigree_layout",), on_fail="keep"),
        Commit(("data/pedigree/c2_layout_check.json",), "data: 血統の並びの確認結果"),
    ), paths=("data/pedigree",)),
    Job("training-backfill", (                                            # manual_training_backfill.yml
        Step("調教評価の取り込み", ("scripts.backfill_training_races", "--race-ids",
                               "data/pedigree/backfill_race_ids_11R.txt", "{args}"), on_fail="keep",
             timeout_min=180),
        Commit(("data/training",), "data: 調教評価の取り込み（過去レース）"),
    ), paths=("data/training",), default_args=("--limit", "200")),
    Job("training-check", (                                               # manual_training_check.yml（コミットしない）
        Step("調教ページを確かめる", ("scripts.check_training_page", "{args}")),
    ), paths=("data/training",), default_args=("202605040811", "202609040811")),
    Job("quality-reaudit", (                                              # manual_quality_reaudit.yml
        _pytest("tests/test_data_quality.py"),
        Step("品質の再監査", ("logic.data_quality", "--raw", "raw/{week}.json", "--predictions",
                            "data/predictions.json", "--output", "data/quality_report.json", "--fail-on", "never")),
        Commit(("data/quality_report.json",), "audit: refresh runner coverage for {week}"),
    ), paths=("data/quality_report.json",)),
)}
MANUAL_NEEDS_WEEK = {"history-inventory", "quality-reaudit"}

# ------------------------------------------------------------------ odds-live（run_odds_live.yml）

ODDS_LIVE_TEST = ("pytest", "-q", "tests/test_capture_odds_live.py")
ODDS_LIVE_DEADLINE = datetime.timedelta(hours=6)   # 1回の取得の区切り（来れば同じ実行の中で続ける）
EXIT_MORE, EXIT_ERROR, EXIT_DONE, EXIT_TIMEOUT = 0, 1, 3, 4       # scraper/capture_odds_live.py と同じ


# ------------------------------------------------------------------ 日付・引数

def target(now: datetime.datetime) -> tuple[str, list[str]]:
    """対象の週（ISO 週）と日付（今日・日本時間）。もとのワークフローの「対象の週と日付を決める」と同じ。"""
    day = now.astimezone(JST).date()
    iso = day.isocalendar()
    return f"{iso.year}-W{iso.week:02d}", [day.isoformat()]


def expand(args: tuple[str, ...], ctx: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for a in args:
        if a == "{dates}":
            out.extend(ctx.get("dates") or [])
        elif a == "{args}":
            out.extend(ctx.get("args") or [])
        else:
            out.append(fill(a, ctx))
    return out


def fill(text: str, ctx: dict[str, Any]) -> str:
    for key in ("week", "date"):
        text = text.replace("{" + key + "}", str(ctx.get(key, "")))
    return text.replace("{args}", " ".join(ctx.get("args") or []))


# ------------------------------------------------------------------ 予想パイプラインの判定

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


def expected_races(race_list: dict[str, Any] | None, main_race: dict[str, Any]) -> list[str] | None:
    """odds-live の一覧から、予想パイプラインと同じ規則で対象のレースを選ぶ。一覧が使えなければ None（分からない）。"""
    if not isinstance(race_list, dict) or (race_list.get("check") or {}).get("status") != "ok":
        return None
    if main_race.get("mode", "race_no") != "race_no":
        return None          # 今は race_no だけに対応する（他の規則では対象が分からないとする）
    rows = [r for r in race_list.get("races") or []
            if r.get("race_no") == main_race.get("race_no", 11) and r.get("venue") in JRA_VENUES]
    rows.sort(key=lambda r: (r.get("venue"), r.get("race_no")))
    cap = main_race.get("max_per_day")
    if cap is not None:
        rows = rows[:cap]
    return [r["race_key"] for r in rows if r.get("race_key")]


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
    return {rid: _read_json(wt / "data" / "snapshots" / f"{rid}.json") for rid in targets or []}


def read_raw(wt: Path, week: str) -> dict[str, Any] | None:
    return _read_json(wt / "raw" / f"{week}.json")


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


# ------------------------------------------------------------------ 作業を動かす

def _git(wt: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=wt, capture_output=True, text=True, timeout=300)
    if out.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {out.stderr.strip()[-300:]}")
    return out.stdout


def _existing(wt: Path, paths: tuple[str, ...]) -> list[str]:
    return [p for p in paths if (wt / p).exists()]


def _addable(wt: Path, paths: tuple[str, ...]) -> list[str]:
    """git add できるパス：あるもの、または追跡済み（消したことも記録する）。まだ無いものは除く。"""
    return [p for p in paths if (wt / p).exists() or _git(wt, "ls-files", "--", p).strip()]


def checkpoint(wt: Path, paths: tuple[str, ...]) -> None:
    """ここまでの生成物を index に置く（rollback の手順が失敗したときに、ここへ戻す）。消したファイルも含む。"""
    if addable := _addable(wt, paths):
        _git(wt, "add", "-A", "--", *addable)


def rollback(wt: Path, paths: tuple[str, ...]) -> None:
    """最後の checkpoint へ戻す：変えたファイルを index の版に戻し、新しく作ったファイルを消す。"""
    indexed = [p for p in paths if _git(wt, "ls-files", "--", p).strip()]
    if indexed:
        _git(wt, "checkout", "--", *indexed)
    if existing := _existing(wt, paths):
        _git(wt, "clean", "-fdq", "--", *existing)


def run_job(job: Job, wt: Path, python: Path, ctx: dict[str, Any], log: Callable[..., None],
            commit: Callable[[Commit], str | None] | None = None,
            stream: bool = False) -> tuple[bool, list[dict[str, Any]]]:
    """作業の手順を順に動かす。（止める失敗が無かったか, 手順ごとの結果）。

    止める失敗（stop）・コミットの失敗が出たらそこで終える。Commit は commit（無ければ commit_and_push）で行う。
    stream=True なら手順の出力をそのまま流す（手で動かすとき）。
    """
    results: list[dict[str, Any]] = []
    checkpoint(wt, job.paths)
    for item in job.items:
        if isinstance(item, Commit):
            try:
                sha = commit(item) if commit else commit_and_push(wt, item.paths, fill(item.message, ctx), log=log)
            except NotSent as exc:
                if item.on_fail == "stop":
                    raise
                # 送れなかったが、コミットを取り消して元に戻せた（次の区切りに混ざらない）。次へ進む。戻せなければ止まる
                results.append({"step": f"commit: {fill(item.message, ctx)}", "rc": 1, "on_fail": "keep"})
                log("job_commit_failed", job=job.name, paths=list(item.paths), error=str(exc)[-300:])
                continue
            log("job_commit", job=job.name, paths=list(item.paths), commit=sha)
            checkpoint(wt, job.paths)
            continue
        missing = [p for p in (fill(r, ctx) for r in item.requires) if not (wt / p).exists()]
        if missing:
            results.append({"step": item.name, "rc": None, "skipped": missing})
            log("job_step_skipped", job=job.name, step=item.name, missing=missing)
            continue
        args = [str(python), "-m", *expand(item.args, ctx)]
        timeout = item.timeout_min * 60
        try:
            if stream:
                rc, tail = subprocess.run(args, cwd=wt, timeout=timeout).returncode, ""
            else:
                out = subprocess.run(args, cwd=wt, capture_output=True, text=True, timeout=timeout)
                rc, tail = out.returncode, (out.stdout + out.stderr).strip()[-400:]
        except subprocess.TimeoutExpired:
            rc, tail = -1, f"{timeout} 秒で打ち切り"
        result = {"step": item.name, "rc": rc, "on_fail": item.on_fail}
        results.append(result)
        if rc == 0:
            checkpoint(wt, job.paths)
            log("job_step", job=job.name, **result)
            continue
        log("job_step_failed", job=job.name, **result, tail=tail)
        if item.on_fail == "stop":
            return False, results
        if item.on_fail == "rollback":
            rollback(wt, job.paths)
        else:
            checkpoint(wt, job.paths)
    return True, results


BOT = ("weekend3cards-bot", "actions@users.noreply.github.com")   # 公開のコミットの名義（もとの Actions と同じ）


def bot_env() -> dict[str, str]:
    """自動の作業のコミットの名義。この Mac の git の設定（利用者の名前・メール）を公開のコミットに入れない。"""
    name, email = BOT
    return {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name,
            "GIT_COMMITTER_EMAIL": email}


class NotSent(RuntimeError):
    """送れなかったが、このコミットを取り消し、作業ツリーを送る前の状態に戻せた（後の手順へ進んでよい）。

    これ以外の例外（戻せなかった・送れたかどうか確かめられない）は、作業を止める。
    """


def commit_and_push(wt: Path, paths: tuple[str, ...], message: str, *, log: Callable[..., None],
                    guard: tuple[str, tuple[str, ...]] | None = None) -> str | None:
    """paths だけをコミットして main に push する。公開したコミットの SHA（変更が無い・すでに同じ中身なら None）。

    **作業ツリーは書き換えない**（載せ直しをしない）。作業ツリーは、作業の定義と同じ版に固定したまま、自分のコミット
    （mine）を積むだけ。push が重なったら、fetch した origin/main を1つの版（tip）に固定し、guard＝（固定した版, パス）
    があれば、その版から tip までにそのパスがほかの経路で変わっていないかを確かめ（変わっていれば送らない：新しい予想を
    古い予想で上書きしない）、mine の変更だけを tip の上に作り直したコミット（git merge-tree・commit-tree）を送る。
    後の手順は、作業ツリーの同じ版のモジュールと、自分のコミットの上で動く。

    push が失敗・時間切れになったら、公開先の main を1つの版に固定して読み、送ったコミットが入ったかを確かめる（入って
    いれば成功）。入っておらず、公開先がはっきり断った（--porcelain の [rejected]・[remote rejected]）ときだけ送り直す。
    時間切れ・通信の失敗など、断られたと確定できないときは止める（RuntimeError：公開先でまだ処理中かもしれない）。
    断られ続けて送るのをやめたときだけ、mine を取り消して NotSent（作業ツリーの中身は残る。後の手順へ進んでよい）。
    """
    _git(wt, "reset", "-q")                                   # 前の checkpoint で index に置いたものを外す
    if addable := _addable(wt, paths):
        _git(wt, "add", "-A", "--", *addable)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=wt).returncode == 0:
        return None
    _git(wt, "commit", "-q", "-m", message)
    mine = _git(wt, "rev-parse", "HEAD").strip()
    parent = _git(wt, "rev-parse", "HEAD~1").strip()
    target = mine                                             # 送るコミット（mine か、tip の上に作り直したもの）
    try:
        for attempt in range(PUSH_RETRIES):
            try:
                out = subprocess.run(["git", "push", "--porcelain", "origin", f"{target}:refs/heads/main"], cwd=wt,
                                     capture_output=True, text=True, timeout=120)
            except subprocess.TimeoutExpired:
                out = None
            if out is not None and out.returncode == 0:
                return target
            # 公開先の今の版を1つ取って固定し、判定と作り直しの両方に使う（読めなければ RuntimeError で止める）
            tip = _fetch_main(wt)
            if _contains(wt, target, tip):                    # 送れた後に応答が途切れただけ
                return target
            if out is None or not _refused(out.stdout):
                # 時間切れ・通信の失敗：公開先でまだ処理中かもしれない。送れなかったと確定できないので止める
                raise RuntimeError(f"{message}: push の結果が確定できない（{(out.stderr if out else '時間切れ')[-200:]}）")
            log("push_retry", message=message, attempt=attempt + 1)    # 公開先がはっきり断った（何も入っていない）
            if attempt == PUSH_RETRIES - 1:
                break
            if guard is not None:
                base, guarded = guard
                if subprocess.run(["git", "diff", "--quiet", base, tip, "--", *guarded], cwd=wt).returncode != 0:
                    raise NotSent("予想の生成物がほかの経路で先に更新された（送らない）")
            target = _replay(wt, parent, mine, tip, message)
            if target is None:                                # 同じ中身がすでに main にある
                return None
        raise NotSent(f"{message}: push に失敗した")
    except NotSent:
        _undo_commit(wt, mine, parent)                        # 失敗すれば RuntimeError（止める）
        raise
    except Exception as exc:
        try:
            _undo_commit(wt, mine, parent)
        except Exception:                                     # noqa: BLE001
            pass
        raise RuntimeError(f"{message}: 送れず、確かめられない（{str(exc)[-200:]}）") from exc


def _replay(wt: Path, parent: str, mine: str, tip: str, message: str) -> str | None:
    """mine の変更（parent → mine）だけを tip の上に作り直したコミット。作業ツリー・HEAD は触らない。

    tip にすでに同じ中身があれば None。ほかの変更とぶつかれば NotSent。
    """
    out = subprocess.run(["git", "merge-tree", "--write-tree", f"--merge-base={parent}", tip, mine], cwd=wt,
                         capture_output=True, text=True)
    if out.returncode == 1:                                   # ぶつかる
        raise NotSent(f"{message}: origin/main の変更とぶつかる（{out.stdout.splitlines()[1:3]}）")
    if out.returncode != 0:                                   # git 自体の失敗（ぶつかったのではない）
        raise RuntimeError(f"{message}: merge-tree が失敗した（{out.stderr.strip()[-300:]}）")
    tree = out.stdout.splitlines()[0].strip()
    if tree == _git(wt, "rev-parse", f"{tip}^{{tree}}").strip():
        return None
    return _git(wt, "commit-tree", tree, "-p", tip, "-m", message).strip()


def _fetch_main(wt: Path) -> str:
    """公開先の main を取り、その SHA を返す（refspec を明示：remote.origin.fetch の設定によらず origin/main を更新する）。

    取れなければ RuntimeError（送れたかどうか確かめられない）。
    """
    try:
        ok = subprocess.run(["git", "fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main"], cwd=wt,
                            capture_output=True, timeout=120).returncode == 0
    except subprocess.TimeoutExpired:
        ok = False
    if not ok:
        raise RuntimeError("公開先（main）を読めない：送れたかどうか確かめられない")
    return _git(wt, "rev-parse", "FETCH_HEAD").strip()        # この fetch が取った版（作業ツリーごと。共有の ref によらない）


def _contains(wt: Path, commit: str, tip: str) -> bool:
    """commit が tip に含まれるか。判定できなければ RuntimeError。"""
    rc = subprocess.run(["git", "merge-base", "--is-ancestor", commit, tip], cwd=wt, capture_output=True).returncode
    if rc not in (0, 1):
        raise RuntimeError(f"送ったコミットが公開先にあるか判定できない（merge-base {rc}）")
    return rc == 0


def _refused(porcelain: str) -> bool:
    """git push --porcelain の出力で、main への更新を公開先がはっきり断ったか。

    行は「フラグ TAB 送り元:宛先 TAB 状態 (理由)」。フラグが !、宛先がちょうど refs/heads/main、状態が [rejected] か
    [remote rejected] のときだけ。[remote failure]（公開先が更新の結果を返さなかった）などは断ったと見なさない。
    """
    for line in porcelain.splitlines():
        parts = line.split("\t")
        if len(parts) < 3 or parts[0] != "!":
            continue
        dest = parts[1].rsplit(":", 1)[-1]
        status = parts[2].split(" (", 1)[0].strip()
        if dest == "refs/heads/main" and status in ("[rejected]", "[remote rejected]"):
            return True
    return False


def _undo_commit(wt: Path, mine: str, parent: str) -> None:
    """送れなかった mine を取り消す（作業ツリーと index に中身を残す）。HEAD は mine のまま動かしていない。"""
    if _git(wt, "rev-parse", "HEAD").strip() != mine:
        raise RuntimeError("取り消すコミットが HEAD に無い")
    _git(wt, "reset", "-q", "--soft", parent)
