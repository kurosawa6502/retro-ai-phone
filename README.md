# 幽霊電話 中継サーバー

古い黒電話（幽霊電話）を、Macを通して OpenAI のリアルタイム音声AIにつなぐためのプログラムです。

- 製品ページ：<https://sixsamana.com/blackphone/>
- 使い方の説明：<https://sixsamana.com/blackphone/manual.html>
- かんたんスタートガイド：<https://sixsamana.com/blackphone/start.html>

## Claude に頼んでセットアップする（おすすめ）

[Claude Code](https://claude.com/claude-code) を開いて、次の文をそのまま貼り付けてください。

```
https://github.com/kurosawa6502/retro-ai-phone を ~/retro-phone-bridge にダウンロードして、
幽霊電話の中継サーバーを私のMacで使えるようにしてください。
```

Claude は、このリポジトリの `CLAUDE.md` を読んで、手順どおりに進めます。
**APIキーは、Claude とのやりとりに貼らないでください。** `.env` ファイルに自分で書き込みます。

## 自分でセットアップする

必要なもの：Mac（Apple シリコン推奨）、[Docker Desktop](https://www.docker.com/products/docker-desktop/)、OpenAI の APIキー

```
git clone https://github.com/kurosawa6502/retro-ai-phone ~/retro-phone-bridge
cd ~/retro-phone-bridge
cp .env.example .env
open -e .env
```

`.env` の `OPENAI_API_KEY=` のあとに APIキーを書いて保存したら、起動します。

```
cd ~/retro-phone-bridge && docker compose up -d --build
```

電話機の USB-OTG 側のケーブルを Mac につなぐと、中継サーバー方式で動きます。

| したいこと | コマンド |
|---|---|
| 記録を見る | `cd ~/retro-phone-bridge && docker compose logs -f --tail 30` |
| 止める | `cd ~/retro-phone-bridge && docker compose down` |
| 会場のスピーカーに声を流す | `cd ~/retro-phone-bridge && python3 monitor.py` |
| 受話器を通話に使う（9番） | `cd ~/retro-phone-bridge && python3 call.py` |
| 電話機の記録を取る | `python3 ~/retro-phone-bridge/serial_log.py 90` |

人格や動きの設定は `data/config.yaml` で変えます（受話器を上げるたびに読み直されます）。

## ファイル

| ファイル | 内容 |
|---|---|
| `bridge.py` | 中継サーバー本体（Docker の中で動く） |
| `aec.py` | エコー消し |
| `data/config.yaml` | 人格・音量・割り込み・通話の時間などの設定 |
| `monitor.py` | 会場スピーカー用（Mac で直接動かす） |
| `call.py` | 受話器を LINE などの通話に使う（Mac で直接動かす） |
| `serial_log.py` | 電話機の記録を取る（Mac で直接動かす） |

## ライセンス

MIT License（`LICENSE` を見てください）。
