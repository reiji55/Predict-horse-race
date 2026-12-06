"""開催日の決まった作業を、手元の Mac（launchd）から時刻どおりに動かす。

GitHub の定時実行（schedule）は数時間遅れることがある（2026-11-14・15、11-28・29、12-06 の朝の odds-live は
定時に動かず、手で起動した）。手元の Mac のタイマーは時刻どおりに動くので、次の作業をここから行う。

- ``ensure-odds-live``：今日の odds-live の実行が無ければ、workflow_dispatch で起動する
  （odds-live が run_pipeline_kick.yml も起動するので、予想パイプラインの 9:50・12:50 の起動もこれで始まる）。
- ``tickets``：main の最新の発走前の凍結版から、メインレースの本線の券（chat-ticket-v1）を作り、main に push する。
  そのレースの最後の記録と同じ凍結版なら作らない（出し直しは凍結版が新しくなったときだけ）。
  発走までの余裕が TICKET_MARGIN より短いレースは作らない（main に入る前に発走するおそれ）。
- ``v1``：scenario-frame/v1 の記録を、まだ無いメインレースについて作り、main に push する。
- ``results``：成績集計（run_results.yml）を workflow_dispatch で起動する。

記録の作業は、利用者の作業ツリーを触らないよう、専用の作業ツリー（WORKTREE、origin/main を detach）で行う。
履歴の浅いクローンでは券を作らない（research.chat_tickets が拒む）。push が他のコミットと重なったら、
origin/main に載せ直して最大 PUSH_RETRIES 回までやり直す（足すのは新しいファイルだけなので衝突しない）。

予想・正式成績・UI・事前登録した評価は変えない。結果は標準出力（launchd のログ）に JSON で1行ずつ書く。
"""
from __future__ import annotations

import argparse
import datetime
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

JST = datetime.timezone(datetime.timedelta(hours=9))
REPO = Path(__file__).resolve().parents[1]
WORKTREE = REPO.parent / "Predict-horse-race-auto"
PYTHON = REPO / ".venv" / "bin" / "python"
TICKET_MARGIN = datetime.timedelta(minutes=15)
PUSH_RETRIES = 3
SNAPSHOT_DIR = "data/snapshots"
TICKETS_DIR = "data/chat_tickets"
V1_DIR = "data/chat_experiments/scenario-frame/races"


def log(event: str, **fields: Any) -> None:
    print(json.dumps({"at": datetime.datetime.now(JST).isoformat(timespec="seconds"), "event": event, **fields},
                     ensure_ascii=False), flush=True)


def run(args: list[str], cwd: Path | None = None, check: bool = True) -> str:
    out = subprocess.run(args, cwd=cwd or REPO, capture_output=True, text=True, timeout=600)
    if check and out.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])} failed ({out.returncode}): {out.stderr.strip()[-300:]}")
    return out.stdout


# ------------------------------------------------------------------ 判断（テストできる純粋な関数）

def today_main_races(snapshot_names: list[str], day: datetime.date) -> list[str]:
    """main の data/snapshots/ のファイル名から、今日のメインレース（11R）の race_id。"""
    prefix = day.strftime("%Y%m%d") + "-"
    return sorted(n[:-5] for n in snapshot_names if n.startswith(prefix) and n.endswith("-11.json"))


def odds_live_ran_today(runs: list[dict[str, Any]], day: datetime.date) -> bool:
    """odds-live の実行一覧に、今日（JST）作られた実行があるか。"""
    for r in runs:
        created = datetime.datetime.fromisoformat(str(r.get("createdAt", "")).replace("Z", "+00:00"))
        if created.astimezone(JST).date() == day:
            return True
    return False


def ticket_needed(snapshot: dict[str, Any], last_record: dict[str, Any] | None, now: datetime.datetime,
                  post: datetime.datetime | None) -> str | None:
    """券を作るなら None、作らないなら理由。"""
    if snapshot.get("pre_race") is not True:
        return "not_pre_race"
    if post is None:
        return "post_unknown"
    if post - now < TICKET_MARGIN:
        return "too_close_to_post"
    if last_record and (last_record.get("pinned") or {}).get("frozen_at") == snapshot.get("frozen_at"):
        return "same_freeze_already_recorded"
    return None


def post_at(race_id: str, post_time: str | None) -> datetime.datetime | None:
    try:
        hh, mm = str(post_time).strip().split(":")
        d = datetime.datetime.strptime(race_id[:8], "%Y%m%d")
        return d.replace(hour=int(hh), minute=int(mm), tzinfo=JST)
    except (ValueError, AttributeError):
        return None


# ------------------------------------------------------------------ 作業ツリー

def prepare_worktree() -> Path:
    run(["git", "fetch", "-q", "origin", "main"])
    if run(["git", "rev-parse", "--is-shallow-repository"]).strip() != "false":
        raise RuntimeError("履歴の浅いクローン。git fetch --unshallow origin を先に実行する")
    if not WORKTREE.exists():
        run(["git", "worktree", "add", "-q", "--detach", str(WORKTREE), "origin/main"])
    run(["git", "checkout", "-q", "--detach", "origin/main"], cwd=WORKTREE)
    run(["git", "clean", "-fdq", "data/chat_tickets", "data/chat_experiments"], cwd=WORKTREE, check=False)
    return WORKTREE


def push(wt: Path, paths: list[str], message: str) -> str | None:
    if not paths:
        return None
    run(["git", "add", *paths], cwd=wt)
    if not run(["git", "diff", "--cached", "--name-only"], cwd=wt).strip():
        return None
    run(["git", "commit", "-q", "-m", message], cwd=wt)
    for attempt in range(PUSH_RETRIES):
        out = subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=wt, capture_output=True, text=True,
                             timeout=120)
        if out.returncode == 0:
            return run(["git", "rev-parse", "HEAD"], cwd=wt).strip()
        log("push_retry", attempt=attempt + 1)
        run(["git", "fetch", "-q", "origin", "main"], cwd=wt)
        run(["git", "rebase", "-q", "origin/main"], cwd=wt)
    raise RuntimeError("push に失敗した")


# ------------------------------------------------------------------ 作業

def cmd_ensure_odds_live(now: datetime.datetime) -> int:
    runs = json.loads(run(["gh", "run", "list", "--workflow", "run_odds_live.yml", "--limit", "10",
                           "--json", "createdAt,status,event"]))
    if odds_live_ran_today(runs, now.date()):
        log("odds_live_already_running")
        return 0
    run(["gh", "workflow", "run", "run_odds_live.yml", "--ref", "main", "-f", f"date={now.date().isoformat()}"])
    log("odds_live_dispatched", date=now.date().isoformat())
    return 0


def cmd_tickets(now: datetime.datetime) -> int:
    wt = prepare_worktree()
    races = today_main_races([p.name for p in (wt / SNAPSHOT_DIR).glob("*.json")], now.date())
    if not races:
        log("no_main_race_snapshot_today")
        return 0
    todo = []
    for rid in races:
        snap = json.loads((wt / SNAPSHOT_DIR / f"{rid}.json").read_text(encoding="utf-8"))
        recs = sorted((wt / TICKETS_DIR / rid).glob("*.json")) if (wt / TICKETS_DIR / rid).exists() else []
        last = json.loads(recs[-1].read_text(encoding="utf-8")) if recs else None
        why = ticket_needed(snap, last, now, post_at(rid, snap.get("post_time")))
        log("ticket_check", race_id=rid, frozen_at=snap.get("frozen_at"), skip=why)
        if why is None:
            todo.append(rid)
    if not todo:
        return 0
    out = run([str(PYTHON), "-m", "research.chat_tickets", "make", "--race-id", *todo], cwd=wt)
    written = [json.loads(line)["record"] for line in out.splitlines() if line.startswith("{")]
    run([str(PYTHON), "-m", "research.chat_tickets", "validate"], cwd=wt)
    sha = push(wt, written, f"research: {now.date().isoformat()} メインレースのチャットの券の記録（自動・Mac mini）")
    log("tickets_pushed", commit=sha, records=written)
    return 0


def cmd_v1(now: datetime.datetime) -> int:
    wt = prepare_worktree()
    races = today_main_races([p.name for p in (wt / SNAPSHOT_DIR).glob("*.json")], now.date())
    written = []
    for rid in races:
        if (wt / V1_DIR / rid).exists() and any((wt / V1_DIR / rid).glob("*.json")):
            log("v1_exists", race_id=rid)
            continue
        snap = json.loads((wt / SNAPSHOT_DIR / f"{rid}.json").read_text(encoding="utf-8"))
        post = post_at(rid, snap.get("post_time"))
        if post is None or post - now < TICKET_MARGIN:
            log("v1_skip", race_id=rid, reason="too_close_to_post_or_unknown")
            continue
        out = subprocess.run([str(PYTHON), "data/chat_experiments/scenario-frame/reference_v1.py", "--repo", ".",
                              "--race-id", rid, "--status-confirmed", "--author", "Claude", "--write"],
                             cwd=wt, capture_output=True, text=True, timeout=300)
        if out.returncode != 0:
            log("v1_failed", race_id=rid, error=out.stderr.strip()[-300:])
            continue
        written.append(f"{V1_DIR}/{rid}")
    sha = push(wt, written, f"chat-experiment: {now.date().isoformat()} メインレースの scenario-frame/v1 記録"
                            "（自動・Mac mini）\n\nuser_no_report=true・official_checked=false")
    if sha:
        run([str(PYTHON), "-m", "research.chat_experiment", "verify"], cwd=wt)
    log("v1_pushed", commit=sha, races=written)
    return 0


def cmd_results(now: datetime.datetime) -> int:
    run(["gh", "workflow", "run", "run_results.yml", "--ref", "main"])
    log("results_dispatched")
    return 0


COMMANDS = {"ensure-odds-live": cmd_ensure_odds_live, "tickets": cmd_tickets, "v1": cmd_v1, "results": cmd_results}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="開催日の決まった作業（手元の Mac の launchd から）")
    p.add_argument("command", choices=sorted(COMMANDS))
    args = p.parse_args(argv)
    now = datetime.datetime.now(JST)
    try:
        return COMMANDS[args.command](now)
    except Exception as exc:  # noqa: BLE001 — launchd のログに残して失敗で終わる
        log("failed", command=args.command, error=str(exc)[-500:])
        return 1


if __name__ == "__main__":
    sys.exit(main())
