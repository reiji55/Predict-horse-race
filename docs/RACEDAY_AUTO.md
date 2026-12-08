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
| 08:30・09:20・10:00 | `ensure-odds-live` | **今日を対象にして進んでいる** odds-live の実行が無ければ起動する。odds-live の実行は、始めに `{日付}/runs/{run_id}-{attempt}.started.json` を、観測のたびに `odds-live: {日付} の記録 (run {run_id})` というコミットを残す。実行中の実行のうち、今日の始まりの印があり、終わりの印が無く、最後の進みが90分以内のものがあれば「動いている」。それ以外（待ちだけ・止まっている・前日の対象・印が無い・Git が読めない）は起動する。odds-live は1つずつしか動かず、どの実行も「その日の、まだ取っていない予定」を続けるだけなので、多めに起動しても取り直しにはならない |
| 10:05・13:05・14:40 | `tickets` | 作業の始めに固定した main の版の発走前の凍結版から、メインレースの本線の券（chat-ticket-v1）を作り、**レースごとに** commit・push する。対象は odds-live の今日の一覧から予想パイプラインと同じ規則で決める。一覧が分からない・凍結版の無いレースがある・凍結版がおかしい（凍結が今より後・発走より後・pre_race でない・発走時刻が分からない）ときは報告して失敗（終了コード 1）。最後の記録と同じ凍結版・発走まで15分を切ったレースは正常な見送り。commit と push（やり直しを含む）の直前に時計を見直し、発走まで5分を切っていたら送らずにやめる。push の後、main に入った時刻が発走前かを確かめ直す |
| 17:00 | `results` | 成績集計（run_results.yml）を起動する |

- 記録の作業は、利用者の作業ツリーを触らないよう、専用の作業ツリー `~/apps/Predict-horse-race-auto` で行う。
- 全部の作業を1つのロック（`~/apps/.predict-horse-race-auto.lock`）で順番にする。10分待っても取れなければ失敗にする。
- 履歴の浅いクローンでは作業しない。push が重なったら origin/main に載せ直して3回までやり直す（載せ直せなければ止める）。
- 月曜の祝日開催は登録していない。その日は手で動かす（`.venv/bin/python scripts/raceday_auto.py tickets` など）。

## scenario-frame/v1 は自動にしない

固定の規則（`data/chat_experiments/scenario-frame/rule_v1.md` §2.4–5・§6）は、公式の取消・除外の確認を求め、疑わしいときは作らないことを求める。
単勝オッズの欠けは取消の証拠にならない（取れなかっただけのこともある）ので、v1 は人が取消を確かめてから作る。

- 12:30 ごろ、JRA の出馬表で取消・除外を確かめてから、`reference_v1.py --status-confirmed --scratched <馬番>` で作る（Claude に頼む場合は、取消の有無を伝える）。
- 12:30 に作れなければ、規則 §2.8 のとおり 15:00 に一度だけ作り直しを試す。発走後のレースは作らない。既存の記録は作り直さない。

## 入れ方・外し方

リポジトリのフォルダ（`~/apps/Predict-horse-race`、main を checkout した状態）で：

```
.venv/bin/python scripts/raceday_launchd.py install    # 登録（入れ替え）
.venv/bin/python scripts/raceday_launchd.py status     # 状態
.venv/bin/python scripts/raceday_launchd.py uninstall  # 全部外す
```

- 登録先：`~/Library/LaunchAgents/com.weekend3cards.raceday.*.plist`
- ログ：`~/Library/Logs/weekend3cards/{odds-live,tickets,results}.log`（1行1件の JSON）
- `install` は、ジョブごとの読み込みの失敗と、最後に launchctl に読み込まれたかの両方を見て、1つでも失敗したら終了コード 1。以前の版で登録した v1 のジョブは外す。マージしただけでは Mac に入らないので、マージ後に `install` と `status` を実行する。
- launchd は、リポジトリのフォルダの `scripts/raceday_auto.py` を実行する。フォルダを別のブランチにしたままにすると、そのブランチの版が動くので、ふだんは main にしておく。

## 前提

- Mac mini がスリープしない・ログインしたまま（gh と git の認証がキーチェーンにある）。
- `gh auth login` 済み、`git` が HTTPS で push できる。
- `.venv` に requirements-dev.txt が入っている。
