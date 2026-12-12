"""開催日の取得と記録の作業を、手元の Mac mini（launchd）から時刻どおりに動かす。

2026-12-13 から、データの取得と記録は全部この Mac mini で行う（docs/RACEDAY_AUTO.md）。GitHub Actions から頼むと
リーディング（騎手・調教師）の API が 403 を返し（2026-12-12）、GitHub の定時実行は数時間遅れることもあるため。
作業の手順は、もとのワークフローを写した scripts/local_jobs.py の定義に従う。GitHub に残すのは CI と Pages だけ。

- ``odds-live``：全レースのオッズ記録（もとの run_odds_live.yml）。専用の作業ツリー（コード：ODDS_CODE、記録：ODDS_DATA
  ＝ odds-live ブランチ）と専用のロック（ODDS_LOCK）で、その日の予定が終わるまで1つの実行で取り続け、取るたびに
  odds-live ブランチにコミット・push する。実行の始めと終わりに ``{日付}/runs/{run_id}-1.started.json``・
  ``{run_id}-1.json`` を残す（run_id は始めた時刻 YYYYmmddHHMMSS）。すでに動いている・その日をすでに取り終えた
  （終了コード 3 の終わりの印がある）なら何もしない。途中で止まった実行は終わりの印が無いので、次の時刻が続きを取る。
- ``pipeline``：予想パイプライン（もとの run_pipeline.yml）。今の時刻の分（9:47・12:47）の凍結版が対象の全レースに
  そろっていれば何もしない（取り直しの時刻の 10:15・13:15 用）。対象は odds-live の今日の一覧から予想パイプラインと
  同じ規則で決める。観測だけの手順が失敗したら、その書きかけを捨てて進む。公開の前に、対象の全レースがこの実行で取れ
  （取得記録 built・失敗なし）、凍結版がこの実行の中・今以前・発走前にできたかを確かめ、足りなければ公開しない。
  push が重なったとき、予想の生成物がほかの経路で先に変わっていたら送らない。公開できたら、続けて ``tickets`` を行う。
  対象が分からない・手順が失敗した・公開しなかったときは終了コード 1。
- ``tickets``：**レースごとに** main の版（SHA）を1つ取り直して作業ツリーをそこに固定し、その版だけで判定
  （凍結版・発走時刻・既存の記録）と券の計算（chat_tickets make --rev SHA）を行い、作った記録がその判定と同じ
  レース・版・凍結版・発走時刻かを照合してから、メインレースの本線の券（chat-ticket-v1）を **レースごとに** commit・push
  する。push が競合したら、固定した版から origin/main までに、そのレースの凍結版か券の記録が変わっていないかを見て、
  変わっていれば古い券を送らずにやめる（終了コード 1）。変わっていなければ載せ直して送る。
  対象は odds-live の今日の一覧から予想パイプラインと同じ規則で決める（local_jobs.expected_races）。一覧が分からない・
  凍結版の無いレースがある・凍結版がおかしいときは報告して終了コード 1。最後の記録と同じ凍結版・発走まで TICKET_MARGIN
  を切ったレースは作らない（正常な見送り）。commit と push（やり直しを含む）の直前に時計を見直し、発走まで PUSH_MARGIN
  を切っていたら送らずにやめる。push の後、main に入った時刻が発走前かを確かめ直す。
- ``late-odds``：直前の単勝オッズ観測（もとの run_late_odds.yml）。``--week``・``--date`` で対象を指定できる。
- ``results``：成績集計（もとの run_results.yml）。``--week`` で週を指定できる（もとの週指定の再実行）。
  ``-- --refetch`` で取得済みのレースも取り直す。研究の手順（失敗しても進む手順）が失敗したときも終了コード 1。
- ``manual NAME``：もとの手動のワークフロー（local_jobs.MANUAL：base-times・history-inventory・jra-track-archive・
  pedigree-backfill・pedigree-verify・training-backfill・training-check・quality-reaudit）。``-- 引数`` で
  モジュールに渡す引数を変える（渡さなければ、もとのワークフローの既定）。

scenario-frame/v1 の記録は自動では作らない。固定の規則（rule_v1 §2.4–5）は、公式の取消・除外の確認を求め、疑わしいときは
作らないことを求める。オッズの欠けは取消の証拠にならないので、v1 は人が取消を確かめてから作る（docs/RACEDAY_AUTO.md）。

入口（scripts/raceday_launcher.py）から動かす。入口が作った origin/main の写しの版（CODE_SHA）で動き、作業ツリーも
その版に固定する（作業の定義と、python -m で動かすモジュールを同じ版にする。券だけは、レースごとに最新の main を取り直す）。
main への記録の作業は、利用者の作業ツリーを触らないよう、専用の作業ツリー（WORKTREE）で行い、1つのロック（LOCK）で
順番にする。odds-live だけは1日じゅう動くので、別の作業ツリーとロックを使う。履歴の浅いクローンでは作業しない。
予想の式・正式成績・UI・事前登録した評価は変えない。結果は JSON で1行ずつ標準出力（launchd のログ）に書く。
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import local_jobs as lj  # noqa: E402
from scripts.raceday_launcher import fetch_branch  # noqa: E402

JST = datetime.timezone(datetime.timedelta(hours=9))
# リポジトリ（Git）の場所。launchd からは、版ごとの写し（scripts/raceday_launcher.py）から動くので環境変数で受け取る
REPO = Path(os.environ.get("WEEKEND3CARDS_REPO") or Path(__file__).resolve().parents[1])
# 動いているコードの版（入口が作った写しの版）。main への記録の作業ツリーもこの版に固定する
CODE_SHA = os.environ.get("WEEKEND3CARDS_CODE_SHA")
WORKTREE = REPO.parent / "Predict-horse-race-auto"
LOCK = REPO.parent / ".predict-horse-race-auto.lock"
LOCK_WAIT = datetime.timedelta(minutes=30)   # 予想パイプライン（ふつう10分ほど）を待てるように
ODDS_CODE = REPO.parent / "Predict-horse-race-odds"        # odds-live のコード（始めた時の main）
ODDS_DATA = REPO.parent / "Predict-horse-race-odds-data"   # odds-live ブランチ
ODDS_LOCK = REPO.parent / ".predict-horse-race-odds.lock"
PYTHON = Path(sys.executable)   # launchd は利用者のリポジトリの .venv の python で動かす（raceday_launchd.py）
TICKET_MARGIN = datetime.timedelta(minutes=15)
PUSH_MARGIN = datetime.timedelta(minutes=5)
PUSH_RETRIES = 3
SNAPSHOT_DIR = "data/snapshots"
TICKETS_DIR = "data/chat_tickets"
NORMAL_SKIPS = {"same_freeze_already_recorded", "too_close_to_post"}


def log(event: str, **fields: Any) -> None:
    print(json.dumps({"at": datetime.datetime.now(JST).isoformat(timespec="seconds"), "event": event, **fields},
                     ensure_ascii=False), flush=True)


def now_jst() -> datetime.datetime:
    return datetime.datetime.now(JST)


def run(args: list[str], cwd: Path | None = None, check: bool = True) -> str:
    out = subprocess.run(args, cwd=cwd or REPO, capture_output=True, text=True, timeout=600)
    if check and out.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])} failed ({out.returncode}): {out.stderr.strip()[-300:]}")
    return out.stdout


def _dt(text: Any) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(JST)
    except ValueError:
        return None


# ------------------------------------------------------------------ 判断（テストできる純粋な関数）

def today_main_races(snapshot_names: list[str], day: datetime.date) -> list[str]:
    """data/snapshots/ のファイル名から、今日のメインレース（11R）の race_id。"""
    prefix = day.strftime("%Y%m%d") + "-"
    return sorted(n[:-5] for n in snapshot_names if n.startswith(prefix) and n.endswith("-11.json"))


def ticket_needed(snapshot: dict[str, Any], last_record: dict[str, Any] | None, now: datetime.datetime,
                  post: datetime.datetime | None) -> str | None:
    """券を作るなら None、作らないなら理由（NORMAL_SKIPS は正常な見送り、それ以外は異常）。"""
    frozen = _dt(snapshot.get("frozen_at"))
    if snapshot.get("pre_race") is not True:
        return "not_pre_race"
    if post is None:
        return "post_unknown"
    if frozen is None or frozen > now or frozen >= post:
        return "frozen_at_inconsistent"
    if post - now < TICKET_MARGIN:
        return "too_close_to_post"
    if last_record and (last_record.get("pinned") or {}).get("frozen_at") == snapshot.get("frozen_at"):
        return "same_freeze_already_recorded"
    return None


def can_send(post: datetime.datetime, now: datetime.datetime) -> bool:
    """commit・push の直前に、発走まで PUSH_MARGIN 以上あるか。"""
    return post - now >= PUSH_MARGIN


def record_mismatch(record: dict[str, Any], race_id: str, sha: str, snapshot: dict[str, Any],
                    post: datetime.datetime) -> list[str]:
    """作った記録が、送る前の判定と同じレース・版・凍結版・発走時刻か。食い違う項目（空なら一致）。"""
    problems = []
    if record.get("race_id") != race_id:
        problems.append("race_id")
    if (record.get("computed_from") or {}).get("rev") != sha:
        problems.append("computed_from.rev")
    if (record.get("pinned") or {}).get("frozen_at") != snapshot.get("frozen_at"):
        problems.append("pinned.frozen_at")
    if _dt(record.get("post_at")) != post:
        problems.append("post_at")
    return problems


def post_at(race_id: str, post_time: str | None) -> datetime.datetime | None:
    try:
        hh, mm = str(post_time).strip().split(":")
        d = datetime.datetime.strptime(race_id[:8], "%Y%m%d")
        return d.replace(hour=int(hh), minute=int(mm), tzinfo=JST)
    except (ValueError, AttributeError):
        return None


# ------------------------------------------------------------------ ロックと作業ツリー

@contextlib.contextmanager
def locked() -> Iterator[None]:
    """全部の作業を1つずつにする（作業ツリーを共有するので）。待ちすぎたら止める。"""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open("w") as f:
        deadline = time.monotonic() + LOCK_WAIT.total_seconds()
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise RuntimeError("ほかの自動作業が終わらない（ロックを取れない）")
                time.sleep(5)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


class Relaunch(Exception):
    """動いているコード（入口の写しの版）が、いまの origin/main より古い。入口から動かし直す。"""


RELAUNCH_MAX = 3


def prepare_worktree(path: Path | None = None, branch: str = "main", pin: str | None = None) -> tuple[Path, str]:
    """専用の作業ツリーを、いまの origin/{branch} に固定する。（作業ツリー, 固定した SHA）。

    pin（動いているコードの版）を渡したときは、いまの origin/{branch} がその版のときだけ進む。ロックを待つ間などに
    main が進んでいれば Relaunch（新しい版のコードで動かし直す：コードと入力のデータを同じ版にそろえる）。
    """
    wt = path or WORKTREE
    sha = fetch_branch(REPO, branch)   # この fetch が取った版（共有の origin/{branch} は並行の fetch が戻し得る）
    if sha is None:
        raise RuntimeError(f"origin/{branch} を取れない")
    if run(["git", "rev-parse", "--is-shallow-repository"]).strip() != "false":
        raise RuntimeError("履歴の浅いクローン。git fetch --unshallow origin を先に実行する")
    if pin and sha != pin:
        raise Relaunch(sha)
    if not wt.exists():
        run(["git", "worktree", "add", "-q", "--detach", str(wt), sha])
    run(["git", "rebase", "--abort"], cwd=wt, check=False)
    run(["git", "checkout", "-q", "--detach", "-f", sha], cwd=wt)
    run(["git", "clean", "-fdq", "data/chat_tickets"], cwd=wt, check=False)
    return wt, sha


def expected_today(wt: Path, day: datetime.date) -> list[str] | None:
    """odds-live の今日の最新の一覧から、予想パイプラインと同じ規則で対象のレース。分からなければ None。

    main は動かさない（odds-live だけ取りに行く）。規則（config/scraper.json の main_race）は固定した版のもの。
    """
    run(["git", "fetch", "-q", "origin", "+refs/heads/odds-live:refs/remotes/origin/odds-live"], check=False)
    names = sorted(n for n in run(["git", "ls-tree", "--name-only", "origin/odds-live",
                                   f"{day.strftime('%Y%m%d')}/races/"], check=False).split() if n.endswith(".json"))
    if not names:
        return None
    try:
        race_list = json.loads(run(["git", "show", f"origin/odds-live:{names[-1]}"]))
        main_race = json.loads((wt / "config" / "scraper.json").read_text(encoding="utf-8"))["main_race"]
    except (RuntimeError, json.JSONDecodeError, KeyError):
        return None
    return lj.expected_races(race_list, main_race)


def race_snapshot(wt: Path, rid: str) -> dict[str, Any]:
    return json.loads((wt / SNAPSHOT_DIR / f"{rid}.json").read_text(encoding="utf-8"))


def race_inputs(race_id: str) -> list[str]:
    """券の判定と計算の入力のうち、レースごとのもの（凍結版と、これまでの券の記録）。"""
    return [f"{SNAPSHOT_DIR}/{race_id}.json", f"{TICKETS_DIR}/{race_id}"]


def send_race(wt: Path, rel: str, post: datetime.datetime, message: str, sha: str,
              inputs: list[str]) -> tuple[str, str | None, datetime.datetime | None]:
    """1レースの記録を commit・push する。（結果, commit, push した時刻）。

    結果：pushed／near_post（直前ごとに時計を見直し、発走に近ければ送らずにやめる）／inputs_changed（push が競合した
    とき、計算に使った版 sha から origin/main までに、このレースの入力 inputs が変わっていた。古い券は送らない）。
    送らなかったときは commit を取り消す。
    """
    if not can_send(post, now_jst()):
        return "near_post", None, None
    run(["git", "add", rel], cwd=wt)
    run(["git", "commit", "-q", "-m", message], cwd=wt)
    for attempt in range(PUSH_RETRIES):
        if not can_send(post, now_jst()):
            run(["git", "reset", "-q", "--hard", "HEAD~1"], cwd=wt)
            return "near_post", None, None
        out = subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=wt, capture_output=True, text=True,
                             timeout=60)
        if out.returncode == 0:
            return "pushed", run(["git", "rev-parse", "HEAD"], cwd=wt).strip(), now_jst()
        log("push_retry", record=rel, attempt=attempt + 1)
        # refspec を明示（remote.origin.fetch の設定によらない）。この fetch が取った版を固定し、比べた版に載せる
        run(["git", "fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main"], cwd=wt)
        tip = run(["git", "rev-parse", "FETCH_HEAD"], cwd=wt).strip()
        if subprocess.run(["git", "diff", "--quiet", sha, tip, "--", *inputs], cwd=wt).returncode != 0:
            run(["git", "reset", "-q", "--hard", "HEAD~1"], cwd=wt)
            return "inputs_changed", None, None
        if subprocess.run(["git", "rebase", "-q", tip], cwd=wt, capture_output=True).returncode != 0:
            run(["git", "rebase", "--abort"], cwd=wt, check=False)
            raise RuntimeError(f"{rel}: origin/main に載せ直せない")
    raise RuntimeError(f"{rel}: push に失敗した")


def make_ticket(wt: Path, race_id: str, sha: str) -> str:
    """固定した版で券を計算して書き、規約を確かめる。書いた記録の作業ツリー内のパス。"""
    out = run([str(PYTHON), "-m", "research.chat_tickets", "make", "--race-id", race_id, "--rev", sha], cwd=wt)
    rel = next(json.loads(line)["record"] for line in out.splitlines() if line.startswith("{"))
    run([str(PYTHON), "-m", "research.chat_tickets", "validate"], cwd=wt)
    return rel


# ------------------------------------------------------------------ 作業

def cmd_tickets() -> int:
    wt, sha = prepare_worktree()
    now = now_jst()
    have = today_main_races([p.name for p in (wt / SNAPSHOT_DIR).glob("*.json")], now.date())
    expected = expected_today(wt, now.date())
    rc = 0
    if expected is None:
        log("expected_races_unknown", have=have)   # 予定が分からない：あるレースだけ扱い、失敗として報告する
        races = have
        rc = 1
    else:
        missing = [r for r in expected if r not in have]
        if missing:
            log("main_race_snapshot_missing", races=missing)
            rc = 1
        races = [r for r in have if r in expected]
    for i, rid in enumerate(races):
        if i:
            wt, sha = prepare_worktree()   # 前のレースの push で main が進んでいれば、判定も計算も新しい版で揃える
        snap = race_snapshot(wt, rid)
        post = post_at(rid, snap.get("post_time"))
        recs = sorted((wt / TICKETS_DIR / rid).glob("*.json")) if (wt / TICKETS_DIR / rid).exists() else []
        last = json.loads(recs[-1].read_text(encoding="utf-8")) if recs else None
        why = ticket_needed(snap, last, now_jst(), post)
        log("ticket_check", race_id=rid, main=sha, frozen_at=snap.get("frozen_at"), skip=why)
        if why is not None:
            rc = rc or (0 if why in NORMAL_SKIPS else 1)
            continue
        assert post is not None
        rel = make_ticket(wt, rid, sha)
        record = json.loads((wt / rel).read_text(encoding="utf-8"))
        mismatch = record_mismatch(record, rid, sha, snap, post)
        if mismatch:
            log("ticket_record_mismatch", race_id=rid, record=rel, fields=mismatch)
            run(["git", "clean", "-fdq", f"{TICKETS_DIR}/{rid}"], cwd=wt, check=False)
            rc = 1
            continue
        result, commit, pushed_at = send_race(wt, rel, post, f"research: {rid} のチャットの券の記録（自動・Mac mini、"
                                              f"main {sha[:7]}）", sha, race_inputs(rid))
        if result != "pushed":
            log("ticket_not_sent", race_id=rid, record=rel, reason=result)
            run(["git", "clean", "-fdq", f"{TICKETS_DIR}/{rid}"], cwd=wt, check=False)
            rc = 1
            continue
        assert pushed_at is not None
        late = pushed_at >= post
        log("ticket_pushed", race_id=rid, commit=commit, record=rel, pushed_at=pushed_at.isoformat(), late=late)
        rc = rc or (1 if late else 0)
    return rc


def _clean(wt: Path, paths: tuple[str, ...]) -> None:
    """前の失敗の書きかけを残さない（tracked は prepare_worktree の checkout -f で戻っている）。失敗なら止める。"""
    run(["git", "clean", "-fdq", "--", *paths], cwd=wt)


def cmd_pipeline() -> int:
    now = now_jst()
    slot = lj.current_slot(now)
    if slot is None:
        log("pipeline_skip", reason="before_first_slot")
        return 0
    wt, sha = prepare_worktree(pin=CODE_SHA)        # 作業の定義（このコード）と同じ版のモジュール・データで動かす
    _clean(wt, lj.PIPELINE.paths)
    targets = expected_today(wt, now.date())
    missing = lj.missing_races(targets, lj.read_snapshots(wt, targets), slot - lj.FRESH_MARGIN, now)
    if missing == []:
        log("pipeline_skip", reason="already_done", slot=slot.isoformat(), targets=targets, main=sha)
        return 0
    week, dates = lj.target(now)
    started = now_jst().replace(microsecond=0)
    ctx = {"week": week, "dates": dates, "date": dates[0]}
    log("pipeline_start", slot=slot.isoformat(), week=week, dates=dates, targets=targets, missing=missing, main=sha)
    ok, results = lj.run_job(lj.PIPELINE, wt, PYTHON, ctx, log)
    if not ok:
        log("pipeline_failed", week=week, failed=results[-1]["step"])
        return 1
    raw = lj.read_raw(wt, week)
    checked = lj.publish_targets(targets, raw, started)
    problems = lj.publish_problems(targets, raw, lj.read_snapshots(wt, checked), started, now_jst())
    if problems:
        log("pipeline_not_published", week=week, targets=targets, problems=problems)
        return 1
    guard = (sha, tuple(lj.fill(p, ctx) for p in lj.PIPELINE_PUBLISHED))
    commit = lj.commit_and_push(wt, lj.PIPELINE_COMMIT.paths, lj.fill(lj.PIPELINE_COMMIT.message, ctx), log=log,
                                guard=guard)
    leading = ((raw or {}).get("collection_report") or {}).get("leading") or {}
    log("pipeline_done", week=week, commit=commit, targets=checked, failed_steps=_failed(results),
        leading_entries=leading.get("entries"))
    if commit is None:
        return 0 if targets is not None else 1
    # 公開できたら、そのまま券を作る（10:05・13:05 の tickets を待たない。取り直しで作れたときも拾える）
    rc = cmd_tickets()
    return rc or (0 if targets is not None else 1)    # 対象が分からなかったときは失敗として残す


def _failed(results: list[dict[str, Any]]) -> list[str]:
    return [r["step"] for r in results if r.get("rc") not in (0, None)]


def _run_main_job(job: lj.Job, ctx: dict[str, Any], stream: bool = False) -> int:
    """main に記録する作業を、専用の作業ツリーで動かす。止める失敗が無く、どの手順も失敗しなければ 0。"""
    wt, sha = prepare_worktree(pin=CODE_SHA)        # 作業の定義（このコード）と同じ版のモジュール・データで動かす
    _clean(wt, job.paths)
    log("job_start", job=job.name, main=sha, **{k: v for k, v in ctx.items() if v})
    ok, results = lj.run_job(job, wt, PYTHON, ctx, log, stream=stream)
    failed = _failed(results)
    log("job_done" if ok else "job_failed", job=job.name, failed_steps=failed)
    return 0 if ok and not failed else 1


def cmd_late_odds(week: str | None = None, date: str | None = None) -> int:
    today_week, dates = lj.target(now_jst())
    return _run_main_job(lj.LATE_ODDS, {"week": week or today_week, "date": date or dates[0]})


def cmd_results(week: str | None = None, args: list[str] | None = None) -> int:
    return _run_main_job(lj.RESULTS, {"week": week or lj.target(now_jst())[0], "args": list(args or [])})


def cmd_manual(name: str, week: str | None = None, args: list[str] | None = None) -> int:
    job = lj.MANUAL[name]
    if name in lj.MANUAL_NEEDS_WEEK and not week:
        raise RuntimeError(f"{name} には --week が要る")
    ctx = {"week": week or "", "args": list(args) if args else list(job.default_args)}
    return _run_main_job(job, ctx, stream=True)


# ------------------------------------------------------------------ odds-live

def cmd_odds_live(date: str | None = None) -> int:
    """その日の odds-live を、予定が終わるまで取り続ける。すでに動いていれば何もしない（ODDS_LOCK）。"""
    ODDS_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with ODDS_LOCK.open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("odds_live_running")
            return 0
        try:
            return _odds_live(date or now_jst().date().isoformat())
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _utc(t: datetime.datetime) -> str:
    return t.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def odds_live_test(code: Path) -> None:
    run([str(PYTHON), "-m", *lj.ODDS_LIVE_TEST], cwd=code)


def odds_live_capture(code: Path, day: str, data: Path, deadline: str) -> int:
    """1回の取得（scraper/capture_odds_live.py）。出力は launchd のログにそのまま流す。"""
    return subprocess.run([str(PYTHON), "-m", "scraper.capture_odds_live", "--date", day, "--out", str(data),
                           "--deadline", deadline], cwd=code).returncode


def odds_live_done(day: str) -> bool:
    """その日の odds-live が、すでに最後まで取り終えたか（odds-live ブランチの runs に、終了コード 3 の終わりの印）。

    例外などで途中で止まった実行は終わりの印を残さないので、次の時刻の起動が続きを取る。
    """
    run(["git", "fetch", "-q", "origin", "+refs/heads/odds-live:refs/remotes/origin/odds-live"], check=False)
    names = run(["git", "ls-tree", "--name-only", "origin/odds-live", f"{day.replace('-', '')}/runs/"],
                check=False).split()
    for name in names:
        if name.endswith(".json") and not name.endswith(".started.json"):
            try:
                if json.loads(run(["git", "show", f"origin/odds-live:{name}"])).get("exit_code") == lj.EXIT_DONE:
                    return True
            except (RuntimeError, json.JSONDecodeError):
                continue
    return False


def _odds_live(day: str) -> int:
    if odds_live_done(day):
        log("odds_live_skip", reason="already_done", date=day)
        return 0
    code, code_sha = prepare_worktree(ODDS_CODE, pin=CODE_SHA)
    data, _ = prepare_worktree(ODDS_DATA, branch="odds-live")
    run(["git", "clean", "-fdq"], cwd=data)
    odds_live_test(code)
    started = now_jst()
    key = f"{started.strftime('%Y%m%d%H%M%S')}-1"
    runs = data / day.replace("-", "") / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    marker = {"run_id": key[:-2], "run_attempt": "1", "event": "launchd", "started_at": _utc(started)}
    (runs / f"{key}.started.json").write_text(json.dumps(marker) + "\n", encoding="utf-8")
    log("odds_live_start", date=day, run=key, main=code_sha)
    odds_commit_push(data, day, key)
    while True:
        rc = odds_live_capture(code, day, data, _utc(now_jst() + lj.ODDS_LIVE_DEADLINE))
        odds_commit_push(data, day, key)
        if rc not in (lj.EXIT_MORE, lj.EXIT_TIMEOUT):   # 0＝まだある、4＝区切り（この実行の中で続ける）
            break
    ended = {**marker, "ended_at": _utc(now_jst()), "exit_code": rc}
    (runs / f"{key}.json").write_text(json.dumps(ended) + "\n", encoding="utf-8")
    odds_commit_push(data, day, key)
    log("odds_live_done", date=day, run=key, exit_code=rc)
    return 0 if rc == lj.EXIT_DONE else 1


def odds_commit_push(data: Path, day: str, key: str) -> None:
    """odds-live ブランチに、取ったものをコミットして push する。重なったら載せ直して送り直す。"""
    if not run(["git", "status", "--porcelain"], cwd=data).strip():
        return
    run(["git", "add", "-A"], cwd=data)
    run(["git", "commit", "-q", "-m", f"odds-live: {day} の記録 (run {key})"], cwd=data)
    for attempt in range(4):
        out = subprocess.run(["git", "push", "-q", "origin", "HEAD:refs/heads/odds-live"], cwd=data,
                             capture_output=True, text=True, timeout=120)
        if out.returncode == 0:
            return
        log("push_retry", what="odds-live", attempt=attempt + 1)
        time.sleep((attempt + 1) * 5)
        run(["git", "fetch", "-q", "origin", "+refs/heads/odds-live:refs/remotes/origin/odds-live"], cwd=data)
        if subprocess.run(["git", "rebase", "-q", "origin/odds-live"], cwd=data, capture_output=True).returncode:
            run(["git", "rebase", "--abort"], cwd=data, check=False)
            raise RuntimeError("odds-live の記録を載せ直せない")
    raise RuntimeError("odds-live への push に失敗した")


COMMANDS = {"pipeline": cmd_pipeline, "tickets": cmd_tickets, "late-odds": cmd_late_odds, "results": cmd_results,
            "manual": cmd_manual, "odds-live": cmd_odds_live}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="取得と記録の作業（手元の Mac mini の launchd から・手で）",
                                epilog="-- のあとはモジュールに渡す引数（例：results -- --refetch）")
    p.add_argument("command", choices=sorted(COMMANDS))
    p.add_argument("name", nargs="?", choices=sorted(lj.MANUAL), help="manual のときの作業の名前")
    p.add_argument("--week", help="results・late-odds・manual の週（例 2026-W50）")
    p.add_argument("--date", help="odds-live・late-odds の対象日（YYYY-MM-DD。祝日の開催など）")
    argv = list(sys.argv[1:] if argv is None else argv)
    os.environ.update(lj.bot_env())    # 公開のコミットの名義は bot（この Mac の git の設定を入れない）
    if not CODE_SHA:
        # 開発の作業ツリーのコード（別のブランチかもしれない）で、本番の記録を作らない
        print("入口（~/Library/Application Support/weekend3cards/launcher.py）から動かす", file=sys.stderr)
        return 2
    extra = argv[argv.index("--") + 1:] if "--" in argv else []      # -- のあと：モジュールに渡す引数
    a = p.parse_args(argv[:argv.index("--")] if "--" in argv else argv)
    if (a.command == "manual") != (a.name is not None):
        p.error("manual のときだけ、作業の名前を書く")
    try:
        if a.command == "odds-live":
            return cmd_odds_live(a.date)        # 1日じゅう動くので、ほかの作業とは別のロック
        with locked():
            if a.command == "manual":
                return cmd_manual(a.name, a.week, extra)
            if a.command == "results":
                return cmd_results(a.week, extra)
            if a.command == "late-odds":
                return cmd_late_odds(a.week, a.date)
            return COMMANDS[a.command]()
    except Relaunch as exc:               # ロックを放してから（with を出てから）動かし直す
        return relaunch(argv, str(exc))
    except Exception as exc:  # noqa: BLE001 — launchd のログに残して失敗で終わる
        log("failed", command=a.command, error=str(exc)[-500:])
        return 1


def relaunch(argv: list[str], tip: str) -> int:
    """入口から動かし直す（入口が新しい版の写しを作る）。何度も続けば（main が進み続ける）やめる。"""
    count = int(os.environ.get("WEEKEND3CARDS_RELAUNCH") or 0)
    launcher = os.environ.get("WEEKEND3CARDS_LAUNCHER")
    if count >= RELAUNCH_MAX or not launcher:
        log("failed", error="main が進み続けて、コードとデータの版をそろえられない", code=CODE_SHA, tip=tip)
        return 1
    log("relaunch", code=CODE_SHA, tip=tip, count=count + 1)
    os.environ["WEEKEND3CARDS_RELAUNCH"] = str(count + 1)
    os.execv(sys.executable, [sys.executable, launcher, *argv])
    return 1   # exec は戻らない


if __name__ == "__main__":
    sys.exit(main())
