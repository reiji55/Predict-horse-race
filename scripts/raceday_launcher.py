"""launchd の入口：origin/main の版の、変わらない写し（版ごとのフォルダ）から raceday_auto.py を動かす。

なぜ：利用者のリポジトリのフォルダは開発でブランチを切り替える。そこから本番の作業を動かすと、そのブランチの版が動く。
1つの置き場を checkout し直す形では、同時に始まった作業（10:15 の pipeline と late-odds など）が、片方の checkout の
途中の版を読み込み得る。そこで、版ごとに写しを作り（作り終えてから名前を付ける）、写しは書き換えない。

1. 入口のロック（LAUNCH_LOCK）を取り、origin/main を fetch して版（SHA）を決め、その版の写しが無ければ作る
   （git archive を一時フォルダに展開してから rename）。fetch できなければ、手元の origin/main の版で続ける。
2. ロックを放し、その写しの scripts/raceday_auto.py を、同じ python で exec する。リポジトリの場所は
   環境変数 WEEKEND3CARDS_REPO で渡す（写しは Git の作業ツリーではないので）。
3. KEEP_DAYS より古い写しは消す（今の版と、使い中かもしれない新しいものは残す）。

このファイルは install（scripts/raceday_launchd.py）が、リポジトリの外（APP_DIR）に写して使う。標準ライブラリだけで動く。
"""
from __future__ import annotations

import fcntl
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
            subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin", "main"], capture_output=True,
                           timeout=120)
            sha = _git(repo, "rev-parse", "origin/main").strip()
            dest = root / sha
            if not dest.exists():
                tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=root))
                archive = subprocess.run(["git", "-C", str(repo), "archive", sha], check=True,
                                         capture_output=True).stdout
                subprocess.run(["tar", "-x", "-C", str(tmp)], input=archive, check=True)
                tmp.rename(dest)
            _prune(root, keep=dest)
            return dest
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _prune(root: Path, keep: Path) -> None:
    limit = time.time() - KEEP_DAYS * 86400
    for d in root.iterdir():
        if d != keep and d.is_dir() and d.stat().st_mtime < limit:
            shutil.rmtree(d, ignore_errors=True)


def main(argv: list[str]) -> int:
    repo = Path(os.environ["WEEKEND3CARDS_REPO"])
    code = snapshot(repo)
    os.utime(code)          # 使った写しは新しいものとして残す
    os.execv(sys.executable, [sys.executable, str(code / "scripts" / "raceday_auto.py"), *argv])
    return 1   # exec は戻らない


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
