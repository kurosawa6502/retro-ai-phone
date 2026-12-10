"""レトロAI電話 会場スピーカー用の再生プログラム（Macで動かす）

中継サーバー（Docker）から会話の音を受け取って、Macの音声出力から鳴らします。
AIの声・電話の音（発信音や呼び出し音）と、受話器に話した人の声を混ぜて出します。

使い方:
  python3 monitor.py --list              出力先（音声装置）の一覧
  python3 monitor.py                     いつもの出力先で鳴らす
  python3 monitor.py --device 3          3番の装置で鳴らす
  python3 monitor.py --ai 1.0 --caller 0.8   音量（AI／話した人）
  python3 monitor.py --caller 0          話した人の声は出さない
止めるとき: このウィンドウを閉じる（または Ctrl+C）
"""
import argparse
import asyncio
import sys
import threading

import numpy as np
import sounddevice as sd
import aiohttp

RATE = 24000          # 再生のサンプリング周波数
BLOCK = 480           # 20ミリ秒ずつ鳴らす
START_MS = 120        # たまってから鳴らし始める量（音の途切れ防止）
MAX_MS = 300          # これ以上たまったら古い音を捨てる（遅れ防止）


class Track:
    """受け取った音をためておいて、少しずつ取り出す"""

    def __init__(self):
        self.buf = np.zeros(0, dtype=np.float32)
        self.lock = threading.Lock()
        self.started = False

    def add(self, x: np.ndarray):
        with self.lock:
            self.buf = np.concatenate([self.buf, x])
            limit = RATE * MAX_MS // 1000
            if self.buf.size > limit:
                self.buf = self.buf[-limit:]

    def take(self, n: int) -> np.ndarray:
        with self.lock:
            if not self.started:
                if self.buf.size < RATE * START_MS // 1000:
                    return np.zeros(n, dtype=np.float32)
                self.started = True
            out = self.buf[:n]
            self.buf = self.buf[n:]
            if out.size < n:  # 音が尽きた＝話が途切れた
                self.started = False
                out = np.concatenate([out, np.zeros(n - out.size, dtype=np.float32)])
            return out


def up_16k_to_24k(x: np.ndarray) -> np.ndarray:
    n = x.size * 3 // 2
    return np.interp(np.linspace(0, x.size - 1, n), np.arange(x.size), x).astype(np.float32)


async def receive(url: str, ai: Track, caller: Track):
    while True:
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(url, heartbeat=30) as ws:
                    print("中継サーバーにつながりました。電話の音をここから鳴らします。", flush=True)
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.BINARY or len(msg.data) < 3:
                            continue
                        tag = msg.data[0]
                        x = np.frombuffer(msg.data[1:], dtype=np.int16).astype(np.float32) / 32768
                        if tag == 0:
                            ai.add(x)
                        elif tag == 1:
                            caller.add(up_16k_to_24k(x))
        except Exception as e:
            print(f"中継サーバーにつながりません（{e}）。3秒後にやり直します…", flush=True)
        await asyncio.sleep(3)


def main():
    p = argparse.ArgumentParser(description="レトロAI電話 会場スピーカー用の再生")
    p.add_argument("--list", action="store_true", help="出力先の一覧を表示")
    p.add_argument("--device", default=None, help="出力先の番号（--list で確認）")
    p.add_argument("--ai", type=float, default=2.5, help="AIの声・電話の音の音量（1がもとの大きさ。0〜4）")
    p.add_argument("--caller", type=float, default=0.0, help="受話器に話した人の声の音量（1がもとの大きさ。0〜4）")
    p.add_argument("--url", default="ws://localhost:8000/monitor", help="中継サーバーの場所")
    a = p.parse_args()

    if a.list:
        for i, d in enumerate(sd.query_devices()):
            if d["max_output_channels"] > 0:
                mark = "  ← いつもの出力先" if i == sd.default.device[1] else ""
                print(f"{i:3d}: {d['name']}{mark}")
        return

    device = int(a.device) if a.device is not None else None
    ai, caller = Track(), Track()

    def callback(outdata, frames, _time, _status):
        mix = ai.take(frames) * a.ai + caller.take(frames) * a.caller
        mix = np.tanh(mix)  # 大きくしすぎても音が割れないよう、やわらかく頭打ちにする
        outdata[:] = np.repeat(mix[:, None], outdata.shape[1], axis=1)

    info = sd.query_devices(device, "output")
    channels = min(2, int(info["max_output_channels"]))
    print(f"出力先：{info['name']}（AI {a.ai:g} ／ 話した人 {a.caller:g}）", flush=True)
    with sd.OutputStream(samplerate=RATE, blocksize=BLOCK, channels=channels,
                         dtype="float32", device=device, callback=callback):
        try:
            asyncio.run(receive(a.url, ai, caller))
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    sys.exit(main())
