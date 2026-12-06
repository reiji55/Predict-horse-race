# 開催日の自動作業（手元の Mac mini の launchd）

- 書いた日：2026-12-06
- 書いた人：Claude
- 位置づけ：運用。予想・正式成績・UI・事前登録した評価は変えない。

## なぜ手元の Mac で動かすか

GitHub の定時実行（schedule）は、朝の分が数時間遅れたり動かなかったりする（2026-11-14・15、11-28・29、12-06 の朝の odds-live）。
手元の Mac のタイマー（launchd）は時刻どおりに動くので、開催日の「起動ボタンを押す」作業と「チャットの券の記録を作る」作業をここから行う。
予想パイプライン・odds-live・成績集計そのものは、これまでどおり GitHub Actions で動く（Mac が止まっても本番の予想は止まらない）。

## 何がいつ動くか（土曜・日曜）

| 時刻 | 作業（`scripts/raceday_auto.py`） | 中身 |
|---|---|---|
| 08:30・09:20・10:00 | `ensure-odds-live` | **今日を対象にした** odds-live が動いていなければ起動する。今日を対象にしているかは、実行中の実行の開始より後に今日のレース一覧（odds-live ブランチの {日付}/races/）が書かれたかで確かめる。前日の定時実行が日をまたいで動いているだけ・失敗・取消・終了は「動いていない」。作られたばかり（15分以内）で一覧がまだのときは重ねず、次の枠で確かめ直す |
| 10:05・13:05・14:40 | `tickets` | main の最新の発走前の凍結版から、メインレースの本線の券（chat-ticket-v1）を作って main に push する。対象は odds-live の今日の一覧から予想パイプラインと同じ規則で決め、凍結版の無いレースは欠けとして報告して失敗（終了コード 1）にする。最後の記録と同じ凍結版・凍結が今より後か発走より後・発走まで15分を切ったレースは作らない。push の後、main に入った時刻が発走前かを確かめ直す |
| 12:30 | `v1` | scenario-frame/v1 の記録を、まだ無いメインレースについて作る。取消・除外は、書く直前に単勝オッズの表（netkeiba）を取り直して確かめ、オッズの無い馬を `--scratched` に渡す。表が取れない・出走馬とそろわないときは書かない（確かめられない取消を「確認済み」にしない）。push の前に `chat_experiment validate`、後に `verify` |
| 17:00 | `results` | 成績集計（run_results.yml）を起動する |

- 記録の作業は、利用者の作業ツリーを触らないよう、専用の作業ツリー `~/apps/Predict-horse-race-auto`（origin/main を detach）で行う。
- 全部の作業を1つのロック（`~/apps/.predict-horse-race-auto.lock`）で順番にする。10分待っても取れなければ失敗にする。
- v1 の作成者は「Claude（Mac mini の自動作業）」と記録する。
- 履歴の浅いクローンでは券を作らない。
- push が重なったら origin/main に載せ直して3回までやり直す。
- 月曜の祝日開催は登録していない。その日は手で動かす（`.venv/bin/python scripts/raceday_auto.py tickets` など）。

## 入れ方・外し方

リポジトリのフォルダ（`~/apps/Predict-horse-race`、main を checkout した状態）で：

```
.venv/bin/python scripts/raceday_launchd.py install    # 登録（入れ替え）
.venv/bin/python scripts/raceday_launchd.py status     # 状態
.venv/bin/python scripts/raceday_launchd.py uninstall  # 全部外す
```

- 登録先：`~/Library/LaunchAgents/com.weekend3cards.raceday.*.plist`
- ログ：`~/Library/Logs/weekend3cards/{odds-live,tickets,v1,results}.log`（1行1件の JSON）
- `install` は、launchctl に読み込まれたかを確かめ直し、1つでも失敗したら終了コード 1。マージしただけでは Mac に入らないので、マージ後に `install` と `status` を実行する。
- launchd は、リポジトリのフォルダの `scripts/raceday_auto.py` を実行する。フォルダを別のブランチにしたままにすると、そのブランチの版が動くので、ふだんは main にしておく。

## 前提

- Mac mini がスリープしない・ログインしたまま（gh と git の認証がキーチェーンにある）。
- `gh auth login` 済み、`git` が HTTPS で push できる。
- `.venv` に requirements-dev.txt が入っている。
