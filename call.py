"""レトロAI電話 通話モード用プログラム（Macで動かす）

電話機で「9」を回すと、受話器が Mac のマイク／スピーカーになります。
LINE や Messenger などは「システム設定と同じ」マイク・スピーカーにしておいてください。

  受話器のマイクの声  → BlackHole 2ch  （Macの「入力」をこれに切り替え）
  Macの音（相手の声） → BlackHole 16ch （Macの「出力」をこれに切り替え）→ 受話器

受話器を置くと、Macのマイク・スピーカーを元に戻します。
止めるとき: このウィンドウを閉じる
"""
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import threading

import aiohttp
import numpy as np
import sounddevice as sd

URL = "ws://localhost:8000/call"
RATE = 48000                 # BlackHole の標準
MIC_DEV = "BlackHole 2ch"    # 受話器の声をここへ（LINEのマイク）
SPK_DEV = "BlackHole 16ch"   # Macの音をここから（LINEのスピーカー）
BLOCK = 960                  # 20ミリ秒
START_MS = 60
MAX_MS = 300

SWITCH = shutil.which("SwitchAudioSource") or "/opt/homebrew/bin/SwitchAudioSource"
SAVED = os.path.expanduser("~/retro-phone-bridge/.call-prev-devices.json")  # 元のマイク・スピーカーの控え


def restore_saved():
    """控えがあれば、Macのマイク・スピーカーを元に戻す（途中で落ちたときの後始末も兼ねる）"""
    try:
        with open(SAVED) as f:
            prev = json.load(f)
    except Exception:
        return
    switch_set("input", prev.get("input", ""))
    switch_set("output", prev.get("output", ""))
    try:
        os.remove(SAVED)
    except Exception:
        pass
    print("Macのマイク・スピーカーを元に戻しました", flush=True)


def switch_get(kind):
    try:
        return subprocess.run([SWITCH, "-c", "-t", kind], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


def switch_set(kind, name):
    if not name:
        return
    try:
        subprocess.run([SWITCH, "-t", kind, "-s", name], capture_output=True, timeout=5)
    except Exception as e:
        print(f"（Macの{kind}を切り替えられませんでした：{e}）", flush=True)


def find_device(name, kind):
    # 起動後に増えた装置も見えるよう、装置の一覧を読み直す
    try:
        sd._terminate()
        sd._initialize()
    except Exception:
        pass
    for i, d in enumerate(sd.query_devices()):
        if name in d["name"] and d[f"max_{kind}_channels"] > 0:
            return i
    return None


class Jitter:
    def __init__(self):
        self.buf = np.zeros(0, dtype=np.float32)
        self.lock = threading.Lock()
        self.started = False

    def add(self, x):
        with self.lock:
            self.buf = np.concatenate([self.buf, x])
            limit = RATE * MAX_MS // 1000
            if self.buf.size > limit:
                self.buf = self.buf[-limit:]

    def take(self, n):
        with self.lock:
            if not self.started:
                if self.buf.size < RATE * START_MS // 1000:
                    return np.zeros(n, dtype=np.float32)
                self.started = True
            out = self.buf[:n]
            self.buf = self.buf[n:]
            if out.size < n:
                self.started = False
                out = np.concatenate([out, np.zeros(n - out.size, dtype=np.float32)])
            return out


def up_16k_to_48k(x):
    n = x.size * 3
    return np.interp(np.linspace(0, x.size - 1, n), np.arange(x.size), x).astype(np.float32)


class Session:
    """受話器が「9」で通話モードになっている間だけ動く"""

    def __init__(self, loop, ws):
        self.loop, self.ws = loop, ws
        self.mic = Jitter()
        prev_in, prev_out = switch_get("input"), switch_get("output")
        if "BlackHole" not in prev_in + prev_out and not os.path.exists(SAVED):
            with open(SAVED, "w") as f:
                json.dump({"input": prev_in, "output": prev_out}, f)
        mic_dev = find_device(MIC_DEV, "output")
        spk_dev = find_device(SPK_DEV, "input")
        if mic_dev is None or spk_dev is None:
            names = ", ".join(d["name"] for d in sd.query_devices())
            raise RuntimeError(f"「{MIC_DEV}」か「{SPK_DEV}」が見つかりません（見えている装置：{names}）")
        switch_set("input", MIC_DEV)
        switch_set("output", SPK_DEV)
        self.out = sd.OutputStream(samplerate=RATE, blocksize=BLOCK, channels=2, dtype="float32",
                                   device=mic_dev, callback=self._play)
        self.inp = sd.InputStream(samplerate=RATE, blocksize=BLOCK, channels=2, dtype="float32",
                                  device=spk_dev, callback=self._capture)
        self.out.start()
        self.inp.start()

    def _play(self, outdata, frames, _t, _s):
        x = self.mic.take(frames)
        outdata[:] = np.repeat(x[:, None], outdata.shape[1], axis=1)

    def _capture(self, indata, frames, _t, _s):
        x = indata.mean(axis=1)
        x = (x[0::2] + x[1::2]) * 0.5          # 48kHz → 24kHz
        pcm = (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()
        self.loop.call_soon_threadsafe(self._send, pcm)

    def _send(self, pcm):
        if not self.ws.closed:
            asyncio.ensure_future(self.ws.send_bytes(pcm))

    def add_mic(self, pcm16k):
        x = np.frombuffer(pcm16k, dtype=np.int16).astype(np.float32) / 32768
        self.mic.add(up_16k_to_48k(x))

    def close(self):
        for s in (self.inp, self.out):
            try:
                s.stop(); s.close()
            except Exception:
                pass
        restore_saved()


async def main():
    restore_saved()  # 前回、通話モードのまま終わっていたら元に戻す
    loop0 = asyncio.get_running_loop()
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        loop0.add_signal_handler(sig, lambda: (restore_saved(), os._exit(0)))
    if not shutil.which(SWITCH) and not __import__("os").path.exists(SWITCH):
        print("SwitchAudioSource が見つかりません（Macのマイク・スピーカーの自動切り替えはしません）", flush=True)
    loop = asyncio.get_running_loop()
    while True:
        session = None
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(URL, heartbeat=30) as ws:
                    print("中継サーバーにつながりました。電話機で「9」を回すと通話モードになります。", flush=True)
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            t = json.loads(msg.data).get("type")
                            if t == "start" and session is None:
                                try:
                                    session = Session(loop, ws)
                                    print("通話モード開始：受話器がMacのマイク／スピーカーになりました", flush=True)
                                except Exception as e:
                                    print(f"通話モードを始められません：{e}", flush=True)
                            elif t == "stop" and session is not None:
                                session.close()
                                session = None
                                print("通話モード終了：Macのマイク／スピーカーを元に戻しました", flush=True)
                        elif msg.type == aiohttp.WSMsgType.BINARY and session is not None:
                            session.add_mic(msg.data)
        except Exception as e:
            print(f"中継サーバーにつながりません（{e}）。3秒後にやり直します…", flush=True)
        finally:
            if session is not None:
                session.close()
        await asyncio.sleep(3)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    sys.exit(0)
