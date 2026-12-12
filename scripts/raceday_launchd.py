"""scripts/raceday_auto.py を、手元の Mac の launchd に開催日（土日）の決まった時刻で登録する。

使い方（リポジトリのフォルダで）:
    .venv/bin/python scripts/raceday_launchd.py install    # 登録（同じ名前があれば入れ替える）
    .venv/bin/python scripts/raceday_launchd.py status     # 登録の状態
    .venv/bin/python scripts/raceday_launchd.py uninstall  # 全部外す

登録先は ~/Library/LaunchAgents/com.weekend3cards.raceday.*.plist。ログは ~/Library/Logs/weekend3cards/。
launchd が動かすのは、利用者の作業ツリーではなく、origin/main に固定した置き場（RUNNER）の raceday_auto.py
（開発でブランチを切り替えても本番の作業に響かない）。python は利用者のリポジトリの .venv のもの。
時刻は Mac の時計（日本時間）で、土曜・日曜だけ動く。月曜の祝日開催は登録しない（その日は手で動かす）。
status は、ジョブごとに読み込まれているか・動いているか・最後の終了コードを出す。
"""
from __future__ import annotations

import argparse
import plistlib
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PYTHON = REPO / ".venv" / "bin" / "python"
# launchd が動かすスクリプトの置き場。利用者の作業ツリー（開発でブランチを切り替える）とは別にし、
# origin/main に固定する（raceday_auto.py が動くたびに origin/main に追従する）
RUNNER = REPO.parent / "Predict-horse-race-runner"
AGENTS = Path.home() / "Library" / "LaunchAgents"
LOGS = Path.home() / "Library" / "Logs" / "weekend3cards"
PREFIX = "com.weekend3cards.raceday"
WEEKDAYS = (6, 0)   # launchd の曜日：0 と 7 が日曜、6 が土曜
JOBS = {
    # 名前: (コマンド, [(時, 分), ...])。時刻はもとのワークフローの定時（GitHub の遅れが無い場合の時刻）
    # odds-live は1つの実行で1日じゅう取り続ける。後の時刻は、止まっていたときのつなぎ直し（動いていれば何もしない）
    "odds-live": ("odds-live", [(6, 40), (8, 10), (9, 40), (11, 10), (12, 40), (14, 10), (15, 40), (17, 10)]),
    # 予想。10:15・13:15 は、その時刻の分がそろっていなければ作り直す
    "pipeline": ("pipeline", [(9, 47), (10, 15), (12, 47), (13, 15)]),
    "tickets": ("tickets", [(10, 5), (13, 5), (14, 40)]),
    "late-odds": ("late-odds", [(10, 15), (10, 35), (10, 55), (15, 10)]),
    "results": ("results", [(17, 0), (19, 17)]),
}
PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def plist(name: str, command: str, times: list[tuple[int, int]]) -> dict:
    return {
        "Label": f"{PREFIX}.{name}",
        "ProgramArguments": [str(PYTHON), str(RUNNER / "scripts" / "raceday_auto.py"), command],
        "WorkingDirectory": str(RUNNER),
        "EnvironmentVariables": {"PATH": PATH, "LANG": "ja_JP.UTF-8"},
        "StartCalendarInterval": [{"Weekday": w, "Hour": h, "Minute": m} for w in WEEKDAYS for h, m in times],
        "StandardOutPath": str(LOGS / f"{name}.log"),
        "StandardErrorPath": str(LOGS / f"{name}.log"),
        "RunAtLoad": False,
    }


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def prepare_runner() -> None:
    """launchd が動かすスクリプトの置き場（RUNNER）を、origin/main に固定して用意する。"""
    if REPO == RUNNER:
        raise SystemExit("install は利用者のリポジトリのフォルダ（.venv のある所）で実行する")
    git = ["git", "-C", str(REPO)]
    subprocess.run([*git, "fetch", "-q", "origin", "main"], check=True)
    if not RUNNER.exists():
        subprocess.run([*git, "worktree", "add", "-q", "--detach", str(RUNNER), "origin/main"], check=True)
    subprocess.run(["git", "-C", str(RUNNER), "checkout", "-q", "--detach", "-f", "origin/main"], check=True)
    print(f"runner: {RUNNER} @ {subprocess.run(['git', '-C', str(RUNNER), 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True).stdout.strip()}")


def install() -> int:
    """登録して、launchctl に読み込まれたかを確かめ直す。1つでも失敗したら終了コード 1。"""
    prepare_runner()
    AGENTS.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    failed = 0
    for name, (command, times) in JOBS.items():
        path = AGENTS / f"{PREFIX}.{name}.plist"
        _launchctl("unload", str(path))
        with path.open("wb") as f:
            plistlib.dump(plist(name, command, times), f)
        out = _launchctl("load", str(path))
        ok = out.returncode == 0 and not out.stderr.strip()
        failed += 0 if ok else 1
        print(f"{name}: {'ok' if ok else 'FAILED ' + out.stderr.strip()}  {[f'{h:02d}:{m:02d}' for h, m in times]}")
    missing = [name for name in JOBS if f"{PREFIX}.{name}" not in _launchctl("list").stdout]
    if missing:
        print(f"読み込まれていない: {missing}")
    # 以前の版で登録していて、今は使わないジョブ（v1）を外す
    for stale in AGENTS.glob(f"{PREFIX}.*.plist"):
        if stale.stem.removeprefix(PREFIX + ".") not in JOBS:
            _launchctl("unload", str(stale))
            stale.unlink()
            print(f"{stale.stem}: removed (no longer used)")
    return 1 if failed or missing else 0


def uninstall() -> int:
    for name in JOBS:
        path = AGENTS / f"{PREFIX}.{name}.plist"
        if path.exists():
            _launchctl("unload", str(path))
            path.unlink()
            print(f"{name}: removed")
    return 0


def list_state(listed: str) -> dict[str, tuple[str, str]]:
    """launchctl list の出力から（ラベル → (PID, 最後の終了コード)）。"""
    out = {}
    for line in listed.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            out[parts[2]] = (parts[0], parts[1])
    return out


def status() -> int:
    state = list_state(_launchctl("list").stdout)
    for name in JOBS:
        label = f"{PREFIX}.{name}"
        if label not in state:
            print(f"{name}: not loaded  log={LOGS / (name + '.log')}")
            continue
        pid, last = state[label]
        running = f"running (pid {pid})" if pid != "-" else "idle"
        print(f"{name}: loaded  {running}  last_exit={last}  log={LOGS / (name + '.log')}")
    return 0 if all(f"{PREFIX}.{n}" in state for n in JOBS) else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("action", choices=("install", "uninstall", "status"))
    return {"install": install, "uninstall": uninstall, "status": status}[p.parse_args(argv).action]()


if __name__ == "__main__":
    sys.exit(main())
