"""launchd の入口：origin/main の版の、変わらない写し（版ごとのフォルダ）から raceday_auto.py を動かす。

なぜ：利用者のリポジトリのフォルダは開発でブランチを切り替える。そこから本番の作業を動かすと、そのブランチの版が動く。
1つの置き場を checkout し直す形では、同時に始まった作業（10:15 の pipeline と late-odds など）が、片方の checkout の
途中の版を読み込み得る。そこで、版ごとに写しを作り（作り終えてから名前を付ける）、写しは書き換えない。

1. 入口のロック（LAUNCH_LOCK）を取り、origin/main を fetch して版（SHA）を決め、その版の写しが無ければ作る
   （git archive を一時フォルダに展開してから rename）。fetch できなければ、手元の origin/main の版で続ける。
2. ロックを放し、その写しの scripts/raceday_auto.py を、同じ python で exec する。リポジトリの場所は
   環境変数 WEEKEND3CARDS_REPO（写しは Git の作業ツリーではないので）、写しの版は WEEKEND3CARDS_CODE_SHA で渡す。
   raceday_auto.py は、作業ツリーもこの版に固定する（作業の定義と、python -m で動かすモジュールを同じ版にする）。
   ロックを取った後に main がこの版より進んでいれば、この入口から動かし直す（コードと入力のデータを同じ版にそろえる）。
   手で動かすときも、この入口から動かす：
   ``.venv/bin/python ~/Library/Application\\ Support/weekend3cards/launcher.py results --week 2026-W50``
3. KEEP_DAYS より古い写しは消す（今の版と、使い中かもしれない新しいものは残す）。

このファイルは install（scripts/raceday_launchd.py）が、リポジトリの外（APP_DIR）に写して使う。標準ライブラリだけで動く。
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

APP_DIR = Path.home() / "Library" / "Application Support" / "weekend3cards"
CODE_ROOT = APP_DIR / "code"
LAUNCH_LOCK = APP_DIR / "launch.lock"
KEEP_DAYS = 7


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def snapshot(repo: Path, root: Path = CODE_ROOT, lock: Path = LAUNCH_LOCK) -> Path:
    """origin/main の版の写しのフォルダ（無ければ作る）。入口のロックの中で行う。"""
    root.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            sha = fetch_branch(repo, "main")
            fetched = sha is not None
            if sha is None:                 # 失敗でも時間切れでも、手元の origin/main の版で続ける
                sha = _git(repo, "rev-parse", "origin/main").strip()
            print(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": "launcher_code",
                              "sha": sha, "fetched": fetched}), file=sys.stderr, flush=True)
            dest = root / sha
            if not dest.exists():
                tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=root))
                archive = subprocess.run(["git", "-C", str(repo), "archive", sha], check=True,
                                         capture_output=True).stdout
                subprocess.run(["tar", "-x", "-C", str(tmp)], input=archive, check=True)
                tmp.rename(dest)
            os.utime(dest)          # 使う写しは新しいものとして残す（ロックの中で：消す側と競合しない）
            _prune(root, keep=dest)
            return dest
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def fetch_branch(repo: Path, branch: str) -> str | None:
    """origin の branch を取り、この fetch が取った版の SHA を返す（取れなければ None）。

    共有の origin/{branch} は、ほかの作業の並行の fetch が（古い版に）書き換え得るし、その更新が重なると fetch 全体が
    失敗し得る。そこで fetch は --refmap= を付けて、この実行だけの ref にしか書かない（読んだら消す）。
    origin/{branch} は、その後に、前に進むときだけ更新する（ほかの用のため。失敗しても版は捨てない）。
    """
    run_ref = f"refs/weekend3cards/fetch/{os.getpid()}-{time.monotonic_ns()}"
    try:
        ok = subprocess.run(["git", "-C", str(repo), "fetch", "-q", "--no-tags", "--refmap=", "origin",
                             f"+refs/heads/{branch}:{run_ref}"], capture_output=True, timeout=120).returncode == 0
    except subprocess.TimeoutExpired:
        ok = False
    try:
        if not ok:
            return None
        sha = _git(repo, "rev-parse", "--verify", f"{run_ref}^{{commit}}").strip()
    finally:
        subprocess.run(["git", "-C", str(repo), "update-ref", "-d", run_ref], capture_output=True)
    shared = f"refs/remotes/origin/{branch}"
    cur = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", shared], capture_output=True,
                         text=True).stdout.strip()
    if not cur or subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", cur, sha],
                                 capture_output=True).returncode == 0:
        # 前に進むときだけ。旧値を必ず渡す（無ければゼロ＝まだ無いときだけ作る）。間にほかが書いていれば何もしない
        subprocess.run(["git", "-C", str(repo), "update-ref", shared, sha, cur or "0" * len(sha)],
                       capture_output=True)
    return sha


def _prune(root: Path, keep: Path) -> None:
    limit = time.time() - KEEP_DAYS * 86400
    for d in root.iterdir():
        if d != keep and d.is_dir() and d.stat().st_mtime < limit:
            shutil.rmtree(d, ignore_errors=True)


def repo_path() -> Path:
    """リポジトリの場所：環境変数 WEEKEND3CARDS_REPO か、install が書いた APP_DIR/repo.txt。"""
    env = os.environ.get("WEEKEND3CARDS_REPO")
    return Path(env) if env else Path((APP_DIR / "repo.txt").read_text(encoding="utf-8").strip())


def main(argv: list[str]) -> int:
    repo = repo_path()
    code = snapshot(repo)
    # 動かすコードの版（写しの名前）を渡す。作業は、main への記録の作業ツリーもこの版に固定する（定義とモジュールをそろえる）
    os.environ["WEEKEND3CARDS_REPO"] = str(repo)
    os.environ["WEEKEND3CARDS_CODE_SHA"] = code.name
    os.environ["WEEKEND3CARDS_LAUNCHER"] = str(Path(__file__).resolve())   # 版が古ければ、ここから動かし直す
    os.execv(sys.executable, [sys.executable, str(code / "scripts" / "raceday_auto.py"), *argv])
    return 1   # exec は戻らない


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
