# 開催日の自動作業（手元の Mac mini の launchd）

- 書いた日：2026-12-06
- 書いた人：Claude
- 位置づけ：運用。予想・正式成績・UI・事前登録した評価は変えない。

## なぜ手元の Mac で動かすか

GitHub の定時実行（schedule）は、朝の分が数時間遅れたり動かなかったりする（2026-11-14・15、11-28・29、12-06 の朝の odds-live）。
手元の Mac のタイマー（launchd）は時刻どおりに動くので、開催日の「起動ボタンを押す」作業と「チャットの券の記録を作る」作業をここから行う。
odds-live・成績集計そのものは、まだ GitHub Actions で動く。

**予想パイプラインは 2026-12-13 から Mac mini で動かす**（`pipeline`）。2026-12-12 から、GitHub Actions から頼むと
リーディング（騎手・調教師）の API が 403 を返す（Mac mini からは取れる）。12/12 の予想は騎手・調教師の成績が全頭抜けた。
run_pipeline.yml の定時は外し、Mac mini が作れなかったときの保険（`kick_pipeline.py` が 10:50・13:50 に起動）と手での実行に残す。
保険で作った予想はリーディングが欠ける。データの取得は、順に Mac mini へ移す（odds-live・直前オッズ・成績集計・手動の取り直し）。

## 何がいつ動くか（土曜・日曜）

| 時刻 | 作業（`scripts/raceday_auto.py`） | 中身 |
|---|---|---|
| 08:30・09:20・10:00 | `ensure-odds-live` | **今日を対象にして進んでいる** odds-live の実行が無ければ起動する。odds-live の実行は、始めに `{日付}/runs/{run_id}-{attempt}.started.json` を、観測のたびに `odds-live: {日付} の記録 (run {run_id}-{attempt})` というコミットを残す。実行は run id と attempt の組で見分ける（やり直しの実行を前の attempt の印と混ぜない）。実行中の実行のうち、今日の始まりの印があり、終わりの印が無く、最後の進みが90分以内（今より先の時刻の進みは証拠にしない）のものがあれば「動いている」。それ以外（待ちだけ・止まっている・前日の対象・印が無い・Git が読めない）は起動する。odds-live は1つずつしか動かず、どの実行も「その日の、まだ取っていない予定」を続けるだけなので、多めに起動しても取り直しにはならない |
| 09:47・10:15・12:47・13:15 | `pipeline` | 予想パイプライン（run_pipeline.yml と同じ手順。`scripts/local_pipeline.py`）を専用の作業ツリーで動かし、raw/ と data/ をコミットして main に push する。今の時刻の分（9:47 か 12:47）の凍結版（pre_race で、その時刻の5分前から今までの凍結、発走前）が対象の全レースにそろっていれば何もしない（10:15・13:15 は作れなかったときの取り直し）。対象は odds-live の今日の一覧から予想パイプラインと同じ規則で決める。止める手順（テスト・raw・オッズ観測・予想・品質ゲート）が失敗したら push しない。観測だけの手順はワークフローと同じく失敗しても進むが、その手順の書きかけは捨てる。公開の前に、対象の全レース（分からなければこの実行で選んだレース）が**この実行で取れ**（raw の取得記録 built、取得の失敗なし）、凍結版がこの実行の中・発走前にできたかを確かめ、足りなければ公開しない（build_raw は取れなかったレースの前回の版を残すため）。9:47 の分は 10:45、12:47 の分は 13:45 を過ぎたら公開しない（GitHub 側の保険と重ねない）。push が重なったとき、予想の生成物（raw・predictions・snapshots）がほかの経路で先に変わっていたら送らない。公開できたら、続けて `tickets` を行う。失敗・公開しなかった・対象が分からないときは終了コード 1 |
| 10:05・13:05・14:40 | `tickets` | **レースごとに** main の版（SHA）を取り直して固定し、その版だけで判定（凍結版・発走時刻・既存の記録）と券の計算を行い、作った記録がその判定と同じレース・版・凍結版・発走時刻かを照合してから、メインレースの本線の券（chat-ticket-v1）を **レースごとに** commit・push する。push が競合したら、固定した版から origin/main までにそのレースの凍結版か券の記録が変わっていないかを見て、変わっていれば古い券を送らずに失敗（終了コード 1）、変わっていなければ載せ直して送る。対象は odds-live の今日の一覧から予想パイプラインと同じ規則で決める。一覧が分からない・凍結版の無いレースがある・凍結版がおかしい（凍結が今より後・発走より後・pre_race でない・発走時刻が分からない）ときは報告して失敗（終了コード 1）。最後の記録と同じ凍結版・発走まで15分を切ったレースは正常な見送り。commit と push（やり直しを含む）の直前に時計を見直し、発走まで5分を切っていたら送らずにやめる。push の後、main に入った時刻が発走前かを確かめ直す |
| 17:00 | `results` | 成績集計（run_results.yml）を起動する |

- 記録の作業は、利用者の作業ツリーを触らないよう、専用の作業ツリー `~/apps/Predict-horse-race-auto` で行う。
- 全部の作業を1つのロック（`~/apps/.predict-horse-race-auto.lock`）で順番にする。30分待っても取れなければ失敗にする（予想パイプラインを待てるように）。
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
- ログ：`~/Library/Logs/weekend3cards/{odds-live,pipeline,tickets,results}.log`（1行1件の JSON）
- `install` は、ジョブごとの読み込みの失敗と、最後に launchctl に読み込まれたかの両方を見て、1つでも失敗したら終了コード 1。以前の版で登録した v1 のジョブは外す。マージしただけでは Mac に入らないので、マージ後に `install` と `status` を実行する。
- launchd は、リポジトリのフォルダの `scripts/raceday_auto.py` を実行する。フォルダを別のブランチにしたままにすると、そのブランチの版が動くので、ふだんは main にしておく。

## 前提

- Mac mini がスリープしない・ログインしたまま（gh と git の認証がキーチェーンにある）。
- `gh auth login` 済み、`git` が HTTPS で push できる。
- `.venv` に requirements-dev.txt が入っている（予想パイプラインは、GitHub Actions と違って依存を入れ直さない）。
- 作業ツリーのコミットの名義は、この Mac の git の設定（user.name・user.email）を使う。
