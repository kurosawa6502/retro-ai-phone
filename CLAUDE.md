# Claude への指示書（AI黒電話 中継サーバー）

このリポジトリは「AI黒電話」の中継サーバーです。利用者（多くはプログラミングに詳しくない人）の Mac で、これを動かせるように手伝ってください。

## 話し方
- 日本語で、専門用語を避け、1ステップずつ案内する。
- ターミナルに貼るコマンドは、毎回コマンドそのものを書いて渡す（「さっきと同じ」は使わない）。
- 利用者に操作してもらうときは、何を押すかを具体的に書く。

## 守ること
- **APIキーを会話に貼らせない。** 利用者が `.env` を自分で開いて書き込むよう案内する（`open -e ~/retro-phone-bridge/.env`）。APIキーを表示・送信・記録しない。
- お金がかかる操作（OpenAI の入金など）、アカウントの作成、ログイン、パスワードの入力は、利用者に任せる。
- ファイルを消す前、`data/config.yaml` を書き換える前は、利用者に確認し、元のファイルを `data/config.yaml.bak-日付` のようにコピーしておく。
- `.env` を GitHub に上げたり、ほかの人に送ったりしない。

## 仕組み（知っておくこと）
- 電話機の中には ESP32-S3（Freenove）があり、USB の口が2つある。
  - **USB-OTG**（電話機の外に出ているケーブル）を Mac につなぐと「中継サーバー方式」。電話機 ⇄ USB ⇄ Mac（このプログラム）⇄ OpenAI。
  - USB-OTG を充電器につなぐと「スタンドアロン方式」（電話機だけで Wi-Fi 経由で OpenAI につながる。このプログラムは使わない）。
  - **USB-UART**（電話機の中）は、ファームウェアの書き込みと記録取り用。
- 方式は電源が入って約2.5秒で決まる。中継サーバー方式では、USB の上にネットワークができ、電話機は Mac の 8003 番（案内）と 8000 番（音声）につながる。
- 中継サーバー方式で使う人格は `data/config.yaml` のもの。電話機の設定画面で作った人格は使われない。

## セットアップの手順
1. Mac に Docker Desktop が入っているか確かめる（`docker --version`）。なければ <https://www.docker.com/products/docker-desktop/> からのインストールを案内する（インストールは利用者が行う）。Docker Desktop を起動してもらう。
2. リポジトリを `~/retro-phone-bridge` に置く：`git clone https://github.com/kurosawa6502/retro-ai-phone ~/retro-phone-bridge`
3. `.env` を作る：`cp ~/retro-phone-bridge/.env.example ~/retro-phone-bridge/.env` のあと、`open -e ~/retro-phone-bridge/.env` で開き、利用者に `OPENAI_API_KEY=` のあとへ自分で APIキーを貼って保存してもらう。
4. 起動：`cd ~/retro-phone-bridge && docker compose up -d --build`
5. 記録を表示：`cd ~/retro-phone-bridge && docker compose logs -f --tail 30`
6. 電話機の USB-OTG 側を Mac につなぎ、受話器を上げてもらう。記録に「受話器が上がりました」と出れば成功。ダイヤル 0（交換手）にかけて話せるか確かめる。

## うまくいかないとき
- 記録に何も出ない：USB-OTG 側でつないでいるか、ケーブルがデータ通信用か、電話機を挿し直して5秒待ったかを確かめる。
- 「insufficient_quota」：OpenAI の残高がない。<https://platform.openai.com/analytics/spend> で確かめてもらう。
- 401 / invalid_api_key：`.env` の APIキーの誤り。利用者に `.env` を開いて確かめてもらう（キーを会話に貼らせない）。
- `bridge.py` を変えたら、`docker compose up -d --build` で作り直す。`data/config.yaml` は作り直し不要（受話器を上げるたびに読み直す）。

## 人格を作る・直す（data/config.yaml）
- `personas:` の下に、番号ごとに `name`（名前）、`description`（交換手が案内する説明）、`voice`（marin, cedar, alloy, ash, ballad, coral, echo, sage, shimmer, verse）、`pitch`（声の高さ。1が元。上げすぎると途切れやすい）、`greeting`（最初のひとことの指示）、`instructions`（人物の設定・話し方）を書く。
- 0番は交換手（`operator: true`）。ほかの番号へ `connect_to` でつなぐ。
- YAML は行頭のスペースで構造を表す。書き換えたら、利用者に受話器を上げて試してもらい、記録にエラーがないか確かめる。
- 人格の文章は、電話らしく短く話すように書く（「返事は2〜3文まで」など）。

## 通話の時間（自動で切る仕組み）
`data/config.yaml` の次の項目で変える。
- `silence_check_seconds`（沈黙で声をかけるまでの秒数。同じ時間さらに黙ると切る。0で使わない）
- `continue_check_minutes`（「まだ話す？」と聞く間隔。0で確認しない）
- `max_call_minutes`（通話時間の上限。0で上限なし。上限なしにするなら OpenAI の月の上限設定を勧める）
- `no_dial_operator`（true でダイヤルしなくても交換手につながる）

## Mac で直接動かす補助プログラム
最初に一度だけ：`cd ~/retro-phone-bridge && python3 -m pip install --user -r requirements-mac.txt`
- 会場スピーカー：`cd ~/retro-phone-bridge && python3 monitor.py`（`--list` で出力先一覧、`--device 番号` で出力先指定）
- 受話器を通話に使う（9番を回す）：`cd ~/retro-phone-bridge && python3 call.py`。BlackHole 2ch と 16ch（<https://existential.audio/blackhole/>）が必要。SwitchAudioSource があると自動で切り替わる。
- 電話機の記録：USB-UART 側を Mac につないで `python3 ~/retro-phone-bridge/serial_log.py 90`（結果は `~/retro-phone-bridge/serial-log.txt`）
