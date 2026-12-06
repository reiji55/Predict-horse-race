"""開催日の決まった作業を、手元の Mac（launchd）から時刻どおりに動かす。

GitHub の定時実行（schedule）は数時間遅れることがある（2026-11-14・15、11-28・29、12-06 の朝の odds-live は
定時に動かず、手で起動した）。手元の Mac のタイマーは時刻どおりに動くので、次の作業をここから行う。

- ``ensure-odds-live``：**今日を対象にした** odds-live の実行が動いていなければ、workflow_dispatch で起動する。
  今日を対象にしているかは、odds-live ブランチの今日のレース一覧（{日付}/races/HHMMSS.json）が、
  実行中の実行の開始後に書かれているかで確かめる（前日の定時実行が日をまたいで動いているだけ、を今日の分と
  みなさない）。失敗・取消・終了した実行は動いていないものとして扱う。
- ``tickets``：main の最新の発走前の凍結版から、メインレースの本線の券（chat-ticket-v1）を作り、main に push する。
  対象のレースは odds-live の今日の一覧から予想パイプラインと同じ規則で決め（scripts/kick_pipeline.py）、
  凍結版が無いレースは欠けとして報告して終了コード 1 にする。最後の記録と同じ凍結版なら作らない。
  凍結が今より後・発走より後のもの、発走までの余裕が TICKET_MARGIN より短いレースは作らない。
  push の後、main に入った時刻が発走前かを確かめ直す。
- ``v1``：scenario-frame/v1 の記録を、まだ無いメインレースについて作る。取消・除外は、その時点の単勝オッズの表
  （netkeiba、scraper.fetchers.b2_odds）を取り直して確かめ、オッズの無い馬を ``--scratched`` に渡す。
  表が取れない・出走馬が表とそろわないときは書かない（確認できない取消を「確認済み」としない）。
  push の前に research.chat_experiment validate、後に verify で確かめる。
- ``results``：成績集計（run_results.yml）を workflow_dispatch で起動する。

記録の作業は、利用者の作業ツリーを触らないよう、専用の作業ツリー（WORKTREE、origin/main を detach）で行い、
全部の作業を1つのロック（LOCK）で順番にする。履歴の浅いクローンでは作業しない。push が他のコミットと
重なったら、origin/main に載せ直して最大 PUSH_RETRIES 回までやり直す（足すのは新しいファイルだけ）。
予想・正式成績・UI・事前登録した評価（固定 v1 の選び方を含む）は変えない。結果は JSON で1行ずつ標準出力に書く。
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

JST = datetime.timezone(datetime.timedelta(hours=9))
REPO = Path(__file__).resolve().parents[1]
WORKTREE = REPO.parent / "Predict-horse-race-auto"
LOCK = REPO.parent / ".predict-horse-race-auto.lock"
LOCK_WAIT = datetime.timedelta(minutes=10)
PYTHON = REPO / ".venv" / "bin" / "python"
TICKET_MARGIN = datetime.timedelta(minutes=15)
STARTING_GRACE = datetime.timedelta(minutes=15)
PUSH_RETRIES = 3
AUTHOR = "Claude（Mac mini の自動作業）"
SNAPSHOT_DIR = "data/snapshots"
TICKETS_DIR = "data/chat_tickets"
V1_DIR = "data/chat_experiments/scenario-frame/races"
ACTIVE = {"queued", "in_progress", "waiting", "requested", "pending"}


def log(event: str, **fields: Any) -> None:
    print(json.dumps({"at": datetime.datetime.now(JST).isoformat(timespec="seconds"), "event": event, **fields},
                     ensure_ascii=False), flush=True)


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
    """main の data/snapshots/ のファイル名から、今日のメインレース（11R）の race_id。"""
    prefix = day.strftime("%Y%m%d") + "-"
    return sorted(n[:-5] for n in snapshot_names if n.startswith(prefix) and n.endswith("-11.json"))


def odds_live_state(runs: list[dict[str, Any]], list_times: list[datetime.datetime],
                    now: datetime.datetime) -> str:
    """今日を対象にした odds-live が動いているか。

    - running：実行中（待ちを含む）の実行があり、その開始より後に今日のレース一覧が書かれている
    - starting：実行中の実行が STARTING_GRACE 以内に作られたばかりで、一覧はまだ（次の枠で確かめ直す）
    - dispatch：それ以外（実行が無い・失敗/取消/終了・前日を対象にした実行だけ）
    """
    active = [r for r in runs if r.get("status") in ACTIVE and _dt(r.get("createdAt"))]
    for r in active:
        created = _dt(r["createdAt"])
        if any(t >= created - datetime.timedelta(minutes=2) for t in list_times):
            return "running"
    if any(now - _dt(r["createdAt"]) < STARTING_GRACE for r in active):
        return "starting"
    return "dispatch"


def ticket_needed(snapshot: dict[str, Any], last_record: dict[str, Any] | None, now: datetime.datetime,
                  post: datetime.datetime | None) -> str | None:
    """券を作るなら None、作らないなら理由。"""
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


def scratched_from_odds(entries: list[int], by_num: dict[Any, dict[str, Any]], table_ok: bool) -> list[int] | None:
    """単勝の表から取消・除外の馬番。表が使えない・出走馬が表とそろわないときは None（確認できない）。"""
    if not table_ok or not by_num:
        return None
    nums = {int(k) for k in by_num}
    if nums != set(entries):
        return None   # 表の馬番が出走馬とそろわない（取り違え・取りこぼし）。確かめられないとする
    out = []
    for n in entries:
        row = by_num.get(n) or by_num.get(str(n)) or by_num.get(f"{n:02d}")
        odds = (row or {}).get("win_odds")
        if row is None or odds is None or (row.get("popularity") or 0) >= 9999:
            out.append(n)
    return sorted(out)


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


def prepare_worktree() -> Path:
    run(["git", "fetch", "-q", "origin", "main"])
    if run(["git", "rev-parse", "--is-shallow-repository"]).strip() != "false":
        raise RuntimeError("履歴の浅いクローン。git fetch --unshallow origin を先に実行する")
    if not WORKTREE.exists():
        run(["git", "worktree", "add", "-q", "--detach", str(WORKTREE), "origin/main"])
    run(["git", "checkout", "-q", "--detach", "-f", "origin/main"], cwd=WORKTREE)
    run(["git", "clean", "-fdq", "data/chat_tickets", "data/chat_experiments"], cwd=WORKTREE, check=False)
    return WORKTREE


def push(wt: Path, paths: list[str], message: str) -> tuple[str, datetime.datetime] | None:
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
            return run(["git", "rev-parse", "HEAD"], cwd=wt).strip(), datetime.datetime.now(JST)
        log("push_retry", attempt=attempt + 1)
        run(["git", "fetch", "-q", "origin", "main"], cwd=wt)
        run(["git", "rebase", "-q", "origin/main"], cwd=wt)
    raise RuntimeError("push に失敗した")


def expected_today(day: datetime.date) -> list[str] | None:
    sys.path.insert(0, str(REPO))
    from scripts import kick_pipeline   # noqa: PLC0415
    return kick_pipeline.load_state(day.isoformat(), str(REPO)).get("expected")


def race_snapshot(wt: Path, rid: str) -> dict[str, Any]:
    return json.loads((wt / SNAPSHOT_DIR / f"{rid}.json").read_text(encoding="utf-8"))


def targets(wt: Path, now: datetime.datetime) -> tuple[list[str], list[str]]:
    """（凍結版のある今日のメインレース, 期待されるのに凍結版の無いレース）。"""
    have = today_main_races([p.name for p in (wt / SNAPSHOT_DIR).glob("*.json")], now.date())
    expected = expected_today(now.date())
    if expected is None:
        log("expected_races_unknown")
        return have, []
    return [r for r in have if r in expected], [r for r in expected if r not in have]


# ------------------------------------------------------------------ 作業

def cmd_ensure_odds_live(now: datetime.datetime) -> int:
    runs = json.loads(run(["gh", "run", "list", "--workflow", "run_odds_live.yml", "--limit", "10",
                           "--json", "databaseId,createdAt,status,conclusion,event"]))
    run(["git", "fetch", "-q", "origin", "+refs/heads/odds-live:refs/remotes/origin/odds-live"], check=False)
    day = now.strftime("%Y%m%d")
    names = run(["git", "ls-tree", "--name-only", "origin/odds-live", f"{day}/races/"], check=False).split()
    times = []
    for n in names:
        stem = Path(n).stem
        if stem.isdigit() and len(stem) == 6:
            times.append(datetime.datetime.strptime(day + stem, "%Y%m%d%H%M%S").replace(tzinfo=JST))
    state = odds_live_state(runs, times, now)
    log("odds_live_state", state=state, lists_today=len(times),
        active=[r.get("databaseId") for r in runs if r.get("status") in ACTIVE])
    if state == "dispatch":
        run(["gh", "workflow", "run", "run_odds_live.yml", "--ref", "main", "-f", f"date={now.date().isoformat()}"])
        log("odds_live_dispatched", date=now.date().isoformat())
    return 0


def cmd_tickets(now: datetime.datetime) -> int:
    wt = prepare_worktree()
    races, missing = targets(wt, now)
    if missing:
        log("main_race_snapshot_missing", races=missing)
    todo = []
    for rid in races:
        snap = race_snapshot(wt, rid)
        recs = sorted((wt / TICKETS_DIR / rid).glob("*.json")) if (wt / TICKETS_DIR / rid).exists() else []
        last = json.loads(recs[-1].read_text(encoding="utf-8")) if recs else None
        why = ticket_needed(snap, last, now, post_at(rid, snap.get("post_time")))
        log("ticket_check", race_id=rid, frozen_at=snap.get("frozen_at"), skip=why)
        if why is None:
            todo.append(rid)
    rc = 1 if missing else 0
    if not todo:
        return rc
    out = run([str(PYTHON), "-m", "research.chat_tickets", "make", "--race-id", *todo], cwd=wt)
    written = [json.loads(line)["record"] for line in out.splitlines() if line.startswith("{")]
    run([str(PYTHON), "-m", "research.chat_tickets", "validate"], cwd=wt)
    pushed = push(wt, written, f"research: {now.date().isoformat()} メインレースのチャットの券の記録（自動・Mac mini）")
    if pushed:
        late = [r for r in todo
                if (p := post_at(r, race_snapshot(wt, r).get("post_time"))) is not None and pushed[1] >= p]
        log("tickets_pushed", commit=pushed[0], records=written, late_for_post=late)
        rc = rc or (1 if late else 0)
    return rc


def _scratched(wt: Path, rid: str, snap: dict[str, Any]) -> tuple[list[int] | None, str]:
    """その時点の単勝の表から取消・除外。（馬番の一覧 or None, 確かめた内容）。"""
    week = snap.get("week_id")
    raw = json.loads((wt / "raw" / f"{week}.json").read_text(encoding="utf-8")) if week else {}
    race = next((r for r in raw.get("races") or [] if r.get("id") == rid), None)
    ref = ((race or {}).get("source_refs") or {}).get("netkeiba")
    entries = sorted(int(e["num"]) for e in (race or {}).get("entries") or [] if isinstance(e.get("num"), int))
    if not ref or not entries:
        return None, "race_ref_or_entries_missing"
    sys.path.insert(0, str(REPO))
    from scraper.fetchers import b2_odds   # noqa: PLC0415
    try:
        odds = b2_odds.fetch_win_odds(ref)
    except Exception as exc:  # noqa: BLE001
        return None, f"odds_fetch_failed:{type(exc).__name__}"
    meta = (odds.get("market_meta") or {}).get("win") or {}
    scratched = scratched_from_odds(entries, odds.get("by_num") or {}, meta.get("status") == "ok")
    return scratched, f"win_odds source_time={meta.get('source_time')} status={meta.get('status')}"


def cmd_v1(now: datetime.datetime) -> int:
    wt = prepare_worktree()
    races, missing = targets(wt, now)
    rc = 1 if missing else 0
    if missing:
        log("main_race_snapshot_missing", races=missing)
    written = []
    for rid in races:
        if (wt / V1_DIR / rid).exists() and any((wt / V1_DIR / rid).glob("*.json")):
            log("v1_exists", race_id=rid)
            continue
        snap = race_snapshot(wt, rid)
        post = post_at(rid, snap.get("post_time"))
        if post is None or post - now < TICKET_MARGIN:
            log("v1_skip", race_id=rid, reason="too_close_to_post_or_unknown")
            rc = 1
            continue
        scratched, checked = _scratched(wt, rid, snap)
        if scratched is None:
            log("v1_unconfirmed", race_id=rid, reason=checked)   # 取消を確かめられないので書かない
            rc = 1
            continue
        out = subprocess.run([str(PYTHON), "data/chat_experiments/scenario-frame/reference_v1.py", "--repo", ".",
                              "--race-id", rid, "--status-confirmed", "--scratched", ",".join(map(str, scratched)),
                              "--author", AUTHOR, "--write"], cwd=wt, capture_output=True, text=True, timeout=300)
        if out.returncode != 0:
            log("v1_failed", race_id=rid, error=out.stderr.strip()[-300:])
            rc = 1
            continue
        paths = sorted(str(p.relative_to(wt)) for p in (wt / V1_DIR / rid).glob("*.json"))
        check = subprocess.run([str(PYTHON), "-m", "research.chat_experiment", "validate", *paths], cwd=wt,
                               capture_output=True, text=True, timeout=300)
        if check.returncode != 0:
            log("v1_invalid", race_id=rid, output=check.stdout.strip()[-300:])
            run(["git", "clean", "-fdq", f"{V1_DIR}/{rid}"], cwd=wt, check=False)
            rc = 1
            continue
        log("v1_written", race_id=rid, scratched=scratched, checked=checked)
        written.extend(paths)
    pushed = push(wt, written, f"chat-experiment: {now.date().isoformat()} メインレースの scenario-frame/v1 記録"
                               "（自動・Mac mini）\n\n取消は書く直前の単勝オッズの表で確認。"
                               "user_no_report=true・official_checked=false")
    if pushed:
        ver = subprocess.run([str(PYTHON), "-m", "research.chat_experiment", "verify", *written], cwd=wt,
                             capture_output=True, text=True, timeout=300)
        log("v1_pushed", commit=pushed[0], records=written, verify_rc=ver.returncode)
        rc = rc or (1 if ver.returncode else 0)
    return rc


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
        with locked():
            return COMMANDS[args.command](now)
    except Exception as exc:  # noqa: BLE001 — launchd のログに残して失敗で終わる
        log("failed", command=args.command, error=str(exc)[-500:])
        return 1


if __name__ == "__main__":
    sys.exit(main())
