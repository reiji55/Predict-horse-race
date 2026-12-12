"""開催日の決まった作業を、手元の Mac（launchd）から時刻どおりに動かす。

GitHub の定時実行（schedule）は数時間遅れることがある（2026-11-14・15、11-28・29、12-06 の朝の odds-live は
定時に動かず、手で起動した）。手元の Mac のタイマーは時刻どおりに動くので、次の作業をここから行う。

- ``ensure-odds-live``：**今日を対象にして進んでいる** odds-live の実行が無ければ、workflow_dispatch で起動する。
  実行は、始めに ``{日付}/runs/{run_id}-{attempt}.started.json`` を、観測のたびに ``odds-live: {日付} の記録
  (run {run_id}-{attempt})`` というコミットを odds-live ブランチに残す（run_odds_live.yml）。実行は run id と
  attempt の組で見分ける（同じ実行のやり直しを、前の attempt の印と混ぜない）。実行中（in_progress）の実行のうち、
  今日の開始の印があり、終わりの印が無く、最後の進み（開始の印か、その実行のコミット）が PROGRESS_WINDOW 以内の
  ものがあれば「動いている」。それ以外（待ちだけ・止まっている・前日の対象・印が無い・Git が読めない）は起動する。
  odds-live は concurrency で1つずつ動き、どの実行も「その日の、まだ取っていない予定」を続けるだけなので、
  重ねて起動しても取り直しにはならない（多めに起動する側に倒す）。
- ``tickets``：**レースごとに** main の版（SHA）を1つ取り直して作業ツリーをそこに固定し、その版だけで判定
  （凍結版・発走時刻・既存の記録）と券の計算（chat_tickets make --rev SHA）を行い、作った記録がその判定と同じ
  レース・版・凍結版・発走時刻かを照合してから、メインレースの本線の券（chat-ticket-v1）を **レースごとに** commit・push
  する。push が競合したら、固定した版から origin/main までに、そのレースの凍結版か券の記録が変わっていないかを見て、
  変わっていれば古い券を送らずにやめる（終了コード 1）。変わっていなければ載せ直して送る。
  対象は odds-live の今日の一覧から予想パイプラインと同じ規則で決める（scripts/kick_pipeline.expected_races）。一覧が分からない・凍結版の無いレースがある・凍結版がおかしいときは
  報告して終了コード 1。最後の記録と同じ凍結版・発走まで TICKET_MARGIN を切ったレースは作らない（正常な見送り）。
  commit と push（やり直しを含む）の直前に時計を見直し、発走まで PUSH_MARGIN を切っていたら送らずにやめる。
  push の後、main に入った時刻が発走前かを確かめ直す。
- ``results``：成績集計（run_results.yml）を workflow_dispatch で起動する。
- ``pipeline``：予想パイプライン（run_pipeline.yml と同じ手順。scripts/local_pipeline.py）を、この Mac で動かして
  main に push する（2026-12-12 から GitHub Actions ではリーディングが 403 になるため）。今の時刻の分
  （9:47・12:47）の凍結版が対象の全レースにそろっていれば何もしない（取り直しの時刻の 10:15・13:15 用）。
  公開の前に、対象の全レースがこの実行で取れ（取得記録 built）、凍結版がこの実行の中（発走前）にできたかを確かめ、
  足りなければ公開しない。観測だけの手順が失敗したら、その書きかけを捨てて進む。時刻の分の PUBLISH_DEADLINE
  （9:47 の分は 10:45、12:47 の分は 13:45）を過ぎたら公開しない（GitHub 側の保険と重ねない）。push が重なったとき、
  予想の生成物がほかの経路で先に変わっていたら送らない。公開できたら、続けて ``tickets`` を行う。
  対象が分からない・手順が失敗した・公開しなかったときは終了コード 1。

scenario-frame/v1 の記録は自動では作らない。固定の規則（rule_v1 §2.4–5）は、公式の取消・除外の確認を求め、疑わしいときは
作らないことを求める。オッズの欠けは取消の証拠にならないので、v1 は人が取消を確かめてから作る（docs/RACEDAY_AUTO.md）。

記録の作業は、利用者の作業ツリーを触らないよう、専用の作業ツリー（WORKTREE）で行い、全部の作業を1つのロック（LOCK）で
順番にする。履歴の浅いクローンでは作業しない。予想・正式成績・UI・事前登録した評価は変えない。
結果は JSON で1行ずつ標準出力（launchd のログ）に書く。
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import local_pipeline as lp  # noqa: E402

JST = datetime.timezone(datetime.timedelta(hours=9))
REPO = Path(__file__).resolve().parents[1]
WORKTREE = REPO.parent / "Predict-horse-race-auto"
LOCK = REPO.parent / ".predict-horse-race-auto.lock"
LOCK_WAIT = datetime.timedelta(minutes=30)   # 予想パイプライン（最長で締め切りまで）を待てるように
PYTHON = REPO / ".venv" / "bin" / "python"
TICKET_MARGIN = datetime.timedelta(minutes=15)
PUSH_MARGIN = datetime.timedelta(minutes=5)
PROGRESS_WINDOW = datetime.timedelta(minutes=90)
PUSH_RETRIES = 3
SNAPSHOT_DIR = "data/snapshots"
TICKETS_DIR = "data/chat_tickets"
NORMAL_SKIPS = {"same_freeze_already_recorded", "too_close_to_post"}
RUN_IN_MESSAGE = re.compile(r"\(run (\d+)(?:-(\d+))?\)")
CLOCK_SKEW = datetime.timedelta(minutes=5)


def run_key(run_id: Any, attempt: Any = None) -> str:
    """実行の見分け：run id と attempt の組（attempt が書かれていない古いコミットは 1）。"""
    return f"{run_id}-{attempt or 1}"


def key_in_message(subject: str) -> str | None:
    m = RUN_IN_MESSAGE.search(subject)
    return run_key(m.group(1), m.group(2)) if m else None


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


def odds_live_state(active_ids: list[str], started: dict[str, datetime.datetime], ended: set[str],
                    progress: dict[str, datetime.datetime], now: datetime.datetime) -> tuple[str, dict[str, Any]]:
    """（running か、起動すべき理由, 内訳）。

    active_ids：実行中（in_progress）の実行（run_key）。started：今日の開始の印（run_key → 開始時刻）。
    ended：今日の終わりの印。progress：今日の記録のコミットのうち、その実行のもの（run_key → 最後の時刻）。
    今より先の時刻（時計のずれを超える）の進みは、動いている証拠にしない。
    """
    detail: dict[str, Any] = {}
    for rid in active_ids:
        if rid not in started:
            detail[rid] = "no_start_marker_for_today"
            continue
        if rid in ended:
            detail[rid] = "ended"
            continue
        last = max([started[rid], *([progress[rid]] if rid in progress else [])])
        if last > now + CLOCK_SKEW:
            detail[rid] = f"progress_in_future_{last.isoformat(timespec='minutes')}"
            continue
        if now - last > PROGRESS_WINDOW:
            detail[rid] = f"stale_since_{last.isoformat(timespec='minutes')}"
            continue
        return "running", {rid: f"progress_at_{last.isoformat(timespec='minutes')}"}
    return ("no_active_run" if not active_ids else "no_healthy_run_for_today"), detail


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


def prepare_worktree() -> tuple[Path, str]:
    """専用の作業ツリーを、いまの origin/main に固定する。（作業ツリー, 固定した SHA）。"""
    run(["git", "fetch", "-q", "origin", "main"])
    if run(["git", "rev-parse", "--is-shallow-repository"]).strip() != "false":
        raise RuntimeError("履歴の浅いクローン。git fetch --unshallow origin を先に実行する")
    sha = run(["git", "rev-parse", "origin/main"]).strip()
    if not WORKTREE.exists():
        run(["git", "worktree", "add", "-q", "--detach", str(WORKTREE), sha])
    run(["git", "rebase", "--abort"], cwd=WORKTREE, check=False)
    run(["git", "checkout", "-q", "--detach", "-f", sha], cwd=WORKTREE)
    run(["git", "clean", "-fdq", "data/chat_tickets"], cwd=WORKTREE, check=False)
    return WORKTREE, sha


def expected_today(wt: Path, day: datetime.date) -> list[str] | None:
    """odds-live の今日の最新の一覧から、予想パイプラインと同じ規則で対象のレース。分からなければ None。

    main は動かさない（odds-live だけ取りに行く）。規則（config/scraper.json の main_race）は固定した版のもの。
    """
    sys.path.insert(0, str(REPO))
    from scripts import kick_pipeline   # noqa: PLC0415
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
    return kick_pipeline.expected_races(race_list, main_race)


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
        run(["git", "fetch", "-q", "origin", "main"], cwd=wt)
        if subprocess.run(["git", "diff", "--quiet", sha, "origin/main", "--", *inputs], cwd=wt).returncode != 0:
            run(["git", "reset", "-q", "--hard", "HEAD~1"], cwd=wt)
            return "inputs_changed", None, None
        if subprocess.run(["git", "rebase", "-q", "origin/main"], cwd=wt, capture_output=True).returncode != 0:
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

def cmd_ensure_odds_live() -> int:
    now = now_jst()
    day = now.strftime("%Y%m%d")
    runs = json.loads(run(["gh", "run", "list", "--workflow", "run_odds_live.yml", "--limit", "15",
                           "--json", "databaseId,attempt,createdAt,status,event"]))
    active = [run_key(r["databaseId"], r.get("attempt")) for r in runs if r.get("status") == "in_progress"]
    git_ok = subprocess.run(["git", "fetch", "-q", "origin", "+refs/heads/odds-live:refs/remotes/origin/odds-live"],
                            cwd=REPO, capture_output=True).returncode == 0
    started: dict[str, datetime.datetime] = {}
    ended: set[str] = set()
    progress: dict[str, datetime.datetime] = {}
    if git_ok:
        for name in run(["git", "ls-tree", "--name-only", "origin/odds-live", f"{day}/runs/"], check=False).split():
            base = Path(name).name
            rid = base.split(".")[0]                      # {run_id}-{attempt}
            if base.endswith(".started.json"):
                body = json.loads(run(["git", "show", f"origin/odds-live:{name}"], check=False) or "{}")
                if (t := _dt(body.get("started_at"))) is not None:
                    started[rid] = t
            elif base.endswith(".json"):
                ended.add(rid)
        for line in run(["git", "log", "-50", "--format=%cI%x09%s", "origin/odds-live", "--", f"{day}/"],
                        check=False).splitlines():
            stamp, _, subject = line.partition("\t")
            if (key := key_in_message(subject)) and (t := _dt(stamp)) is not None:
                progress[key] = max(t, progress.get(key, t))
    state, detail = ("unknown_git_unreadable", {}) if not git_ok else \
        odds_live_state(active, started, ended, progress, now)
    log("odds_live_state", state=state, detail=detail, active=active)
    if state != "running":
        run(["gh", "workflow", "run", "run_odds_live.yml", "--ref", "main", "-f", f"date={now.date().isoformat()}"])
        log("odds_live_dispatched", date=now.date().isoformat(), reason=state)
    return 0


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


def cmd_results() -> int:
    run(["gh", "workflow", "run", "run_results.yml", "--ref", "main"])
    log("results_dispatched")
    return 0


def cmd_pipeline() -> int:
    now = now_jst()
    slot = lp.current_slot(now)
    if slot is None:
        log("pipeline_skip", reason="before_first_slot")
        return 0
    deadline = slot + lp.PUBLISH_DEADLINE
    if now >= deadline:
        log("pipeline_skip", reason="past_publish_deadline", slot=slot.isoformat())
        return 0
    wt, sha = prepare_worktree()
    run(["git", "clean", "-fdq", "--", *lp.COMMIT_PATHS], cwd=wt)   # 前の失敗の書きかけを残さない（失敗なら止める）
    targets = expected_today(wt, now.date())
    missing = lp.missing_races(targets, lp.read_snapshots(wt, targets), slot - lp.FRESH_MARGIN, now)
    if missing == []:
        log("pipeline_skip", reason="already_done", slot=slot.isoformat(), targets=targets, main=sha)
        return 0
    week, dates = lp.target(now)
    started = now_jst().replace(microsecond=0)
    log("pipeline_start", slot=slot.isoformat(), week=week, dates=dates, targets=targets, missing=missing, main=sha)
    ok, results = lp.run_steps(wt, PYTHON, week, dates, log, deadline=deadline, now_fn=now_jst)
    if not ok:
        log("pipeline_failed", week=week, failed=results[-1]["step"])
        return 1
    raw = lp.read_raw(wt, week)
    selected = lp.built_this_run(raw, started)[0]
    problems = lp.publish_problems(targets, raw, lp.read_snapshots(wt, targets or selected), started, now_jst())
    if problems:
        log("pipeline_not_published", week=week, targets=targets, problems=problems)
        return 1
    commit = lp.commit_and_push(wt, week, sha, deadline, run, log, now_fn=now_jst)
    warned = [r["step"] for r in results if r["rc"] != 0]
    leading = ((raw or {}).get("collection_report") or {}).get("leading") or {}
    log("pipeline_done", week=week, commit=commit, targets=targets or selected, keep_going_failed=warned,
        leading_entries=leading.get("entries"))
    if commit is None:
        return 0 if targets is not None else 1
    # 公開できたら、そのまま券を作る（10:05・13:05 の tickets を待たない。再試行で作れたときも拾える）
    rc = cmd_tickets()
    return rc or (0 if targets is not None else 1)    # 対象が分からなかったときは失敗として残す


COMMANDS = {"ensure-odds-live": cmd_ensure_odds_live, "tickets": cmd_tickets, "results": cmd_results,
            "pipeline": cmd_pipeline}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="開催日の決まった作業（手元の Mac の launchd から）")
    p.add_argument("command", choices=sorted(COMMANDS))
    args = p.parse_args(argv)
    try:
        with locked():
            return COMMANDS[args.command]()
    except Exception as exc:  # noqa: BLE001 — launchd のログに残して失敗で終わる
        log("failed", command=args.command, error=str(exc)[-500:])
        return 1


if __name__ == "__main__":
    sys.exit(main())
