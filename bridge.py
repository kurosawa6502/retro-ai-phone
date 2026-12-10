"""
レトロAI電話用 中継サーバー（xiaozhi-esp32 ⇄ OpenAI Realtime API）

電話機（ESP32）からは、xiaozhi-esp32-server と同じように見える。
  - HTTP  :8003  /xiaozhi/ota/   … 接続先（WebSocketのURL）を教える
  - WS    :8000  /xiaozhi/v1/    … 会話の音声をやり取りする

通話の流れ
  受話器を上げる → 発信音（ツー）
  ダイヤルを回す → 呼び出し音（プルルル）→ その番号のキャラクターが出る
  使われていない番号 → 話中音（ツーツー）→ もう一度発信音
  通話中にダイヤルを回す → 別のキャラクターにかけ直す
  しばらく回さない → 交換手（既定の番号）につながる
  交換手は、頼まれた番号にAI自身が「おつなぎ」できる

音声の形式
  電話機 → 中継 : Opus 16kHz モノラル 60ms
  中継 → OpenAI : PCM16 24kHz（base64）
  OpenAI → 中継 : PCM16 24kHz（base64）
  中継 → 電話機 : Opus 24kHz モノラル 60ms
"""

import asyncio
import base64
import json
import re
import logging
import os
import time
import uuid

import aiohttp
import numpy as np

from aec import EchoCanceller
import opuslib
import yaml
from aiohttp import web

CONFIG_PATH = os.environ.get("BRIDGE_CONFIG", "/app/data/config.yaml")
API_KEY = os.environ.get("OPENAI_API_KEY", "")
REALTIME_URL = os.environ.get("OPENAI_REALTIME_URL", "wss://api.openai.com/v1/realtime")

IN_RATE = 16000          # 電話機のマイク
OUT_RATE = 24000         # OpenAI と電話機のスピーカー
FRAME_MS = 60
IN_FRAME = IN_RATE * FRAME_MS // 1000     # 960
OUT_FRAME = OUT_RATE * FRAME_MS // 1000   # 1440
PREBUFFER_FRAMES = 5     # 最初にまとめて送るフレーム数（音切れ防止）

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("bridge")


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def resample_16k_to_24k(pcm16: bytes) -> bytes:
    """16kHz → 24kHz（線形補間。会話の声には十分）"""
    x = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32)
    if x.size == 0:
        return b""
    n_out = x.size * 3 // 2
    t_in = np.arange(x.size, dtype=np.float32)
    t_out = np.arange(n_out, dtype=np.float32) * (2.0 / 3.0)
    y = np.interp(t_out, t_in, x)
    return np.clip(y, -32768, 32767).astype(np.int16).tobytes()


def downsample_24k_to_16k(pcm24: bytes) -> np.ndarray:
    x = np.frombuffer(pcm24, dtype=np.int16).astype(np.float32)
    n_out = x.size * 2 // 3
    y = np.interp(np.arange(n_out) * 1.5, np.arange(x.size), x)
    return np.clip(y, -32768, 32767).astype(np.int16)


# ---------------------------------------------------------------------------
# 電話の音（日本の電話と同じ 400Hz）
# ---------------------------------------------------------------------------
TONE_LEVEL = 0.18


def _sine(seconds, freq=400.0):
    t = np.arange(int(OUT_RATE * seconds)) / OUT_RATE
    return np.sin(2 * np.pi * freq * t)


def _silence(seconds):
    return np.zeros(int(OUT_RATE * seconds))


def _pcm(x):
    return (np.clip(x * TONE_LEVEL, -1, 1) * 32767).astype(np.int16).tobytes()


def dial_tone(seconds):
    """発信音：ツーーー（連続音）"""
    return _pcm(_sine(seconds))


def ringback(rings):
    """呼び出し音：400Hzを16Hzで揺らした音が1秒、休み2秒（最後の休みは短め）"""
    # 16Hzで深く（約85%）なめらかに強弱をつける＝日本の「プルルル」
    t = np.arange(OUT_RATE) / OUT_RATE
    depth = 0.85
    ring = _sine(1.0) * (1 + depth * np.sin(2 * np.pi * 16 * t)) / (1 + depth)
    parts = []
    for i in range(rings):
        parts.append(ring)
        parts.append(_silence(2.0 if i < rings - 1 else 0.6))
    return _pcm(np.concatenate(parts))


def busy_tone(seconds):
    """話中音：ツー・ツー・ツー（0.5秒鳴って0.5秒休む）"""
    unit = np.concatenate([_sine(0.5), _silence(0.5)])
    reps = max(1, int(seconds))
    return _pcm(np.tile(unit, reps))


# ---------------------------------------------------------------------------
# HTTP: OTA（接続先の案内）
# ---------------------------------------------------------------------------
async def handle_ota(request: web.Request) -> web.Response:
    cfg = load_config()
    host_ip = cfg.get("host_ip", "127.0.0.1")
    # 電話機が実際に使った住所（家のWi-Fiでも、iPhoneのテザリングでも、そのまま返す）
    req_host = (request.host or "").rsplit(":", 1)[0].strip("[]")
    if req_host and req_host not in ("localhost", "127.0.0.1"):
        host_ip = req_host
    ws_port = cfg.get("ws_port", 8000)
    body = {
        "server_time": {
            "timestamp": int(time.time() * 1000),
            "timezone_offset": 540,  # 日本時間（分）
        },
        "websocket": {
            "url": f"ws://{host_ip}:{ws_port}/xiaozhi/v1/",
            "token": "retro-phone",
        },
    }
    log.info("OTA: 電話機に接続先を案内しました ws://%s:%s/xiaozhi/v1/", host_ip, ws_port)
    return web.json_response(body)


# ---------------------------------------------------------------------------
# WebSocket: 1回の通話（受話器を上げてから置くまで）
# ---------------------------------------------------------------------------

NUM_WORDS = {
    "0": 0, "０": 0, "〇": 0, "零": 0, "ぜろ": 0, "れい": 0, "ゼロ": 0,
    "1": 1, "１": 1, "一": 1, "いち": 1, "イチ": 1,
    "2": 2, "２": 2, "二": 2, "に": 2, "ニ": 2,
    "3": 3, "３": 3, "三": 3, "さん": 3, "サン": 3,
    "4": 4, "４": 4, "四": 4, "よん": 4, "し": 4, "ヨン": 4,
    "5": 5, "５": 5, "五": 5, "ご": 5, "ゴ": 5,
    "6": 6, "６": 6, "六": 6, "ろく": 6, "ロク": 6,
    "7": 7, "７": 7, "七": 7, "なな": 7, "しち": 7, "ナナ": 7,
    "8": 8, "８": 8, "八": 8, "はち": 8, "ハチ": 8,
    "9": 9, "９": 9, "九": 9, "きゅう": 9, "く": 9, "キュウ": 9,
}


def number_from_text(text: str, personas: dict):
    """文字起こしから「○番」の番号（または名前）を探す。1つに決まらなければ None"""
    if not text:
        return None
    alts = "|".join(sorted((re.escape(k) for k in NUM_WORDS), key=len, reverse=True))
    found = {NUM_WORDS[m] for m in re.findall(r"(" + alts + r")\s*(?:番|ばん|バン)", text)}
    if not found:
        bare = re.sub(r"[\s、。,.!！?？]", "", text)
        bare = re.sub(r"(です|でお願いします|をお願いします|お願いします|へ|に)$", "", bare)
        if bare in NUM_WORDS:
            found = {NUM_WORDS[bare]}
    if not found:
        for no, p in personas.items():
            name = str(p.get("name", ""))
            if name and name in text:
                found.add(int(no))
    found = {n for n in found if str(n) in {str(k) for k in personas}}
    return found.pop() if len(found) == 1 else None



# ---------------------------------------------------------------------------
# 会場スピーカー用：会話の音を Mac の再生プログラム（monitor.py）へ流す
#   1バイト目 0 = AIの声・電話の音（24kHz）、1 = 受話器に話した声（16kHz）
# ---------------------------------------------------------------------------
MONITORS: set = set()


def monitor_send(tag: int, pcm: bytes):
    if not MONITORS or not pcm:
        return
    msg = bytes([tag]) + pcm
    for ws in list(MONITORS):
        if ws.closed:
            MONITORS.discard(ws)
            continue
        try:
            asyncio.ensure_future(ws.send_bytes(msg))
        except Exception:
            MONITORS.discard(ws)


async def handle_monitor(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    MONITORS.add(ws)
    log.info("会場スピーカー用の再生プログラムがつながりました（%s）", request.remote)
    try:
        async for _ in ws:
            pass
    finally:
        MONITORS.discard(ws)
        log.info("会場スピーカー用の再生プログラムが切れました")
    return ws


# ---- 通話モード（受話器をMacのLINE・Messengerなどのマイク／スピーカーにする） ----
CALL_CLIENTS: set = set()   # Macの call.py
ACTIVE_CALL = None          # 通話モード中の Call


def call_clients_send(data):
    for ws in list(CALL_CLIENTS):
        if ws.closed:
            CALL_CLIENTS.discard(ws)
            continue
        try:
            if isinstance(data, (bytes, bytearray)):
                asyncio.ensure_future(ws.send_bytes(bytes(data)))
            else:
                asyncio.ensure_future(ws.send_str(json.dumps(data)))
        except Exception:
            CALL_CLIENTS.discard(ws)


async def handle_call(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=30, max_msg_size=0)
    await ws.prepare(request)
    CALL_CLIENTS.add(ws)
    log.info("通話モード用のプログラムがつながりました")
    try:
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.BINARY:
                c = ACTIVE_CALL
                if c is not None and c.call_mode:
                    c.call_audio_from_mac(msg.data)
    finally:
        CALL_CLIENTS.discard(ws)
        log.info("通話モード用のプログラムが切れました")
    return ws


class Call:
    def __init__(self, device_ws: web.WebSocketResponse, http: aiohttp.ClientSession):
        self.dev = device_ws
        self.http = http
        self.cfg = load_config()
        self.personas = {str(k): v for k, v in (self.cfg.get("personas") or {}).items()}
        self.session_id = str(uuid.uuid4())
        self.oa = None                      # OpenAI の WebSocket（キャラクターにつながっている間だけ）
        self.oa_reader = None
        self.persona_no = None
        self.decoder = opuslib.Decoder(IN_RATE, 1)
        self.encoder = opuslib.Encoder(OUT_RATE, 1, opuslib.APPLICATION_VOIP)
        self.out_q: asyncio.Queue = asyncio.Queue()
        self.out_pcm = bytearray()          # Opus にする前の PCM の端数
        self.speaking = False               # 電話機に「音を流している」と伝えたか
        self.current_response = None        # 再生中の応答ID
        self.cancelled = set()              # 打ち切った応答ID
        self.pending_transfer = None        # 交換手が「おつなぎ」する番号
        self.last_user_text = ""            # いちばん新しい「あなた」の文字起こし
        self.responding = False             # OpenAI が応答を作っている最中か
        self.tones = False                  # 発信音・呼び出し音などを流している最中か
        self.ai_audio_started = 0.0         # AIの声を流し始めた時刻（割り込みの誤動作よけ）
        self.duplex = bool(self.cfg.get("barge_in", False))  # AIの話の途中で割り込めるか
        self.play_end = 0.0                 # 電話機がAIの声を流し終わる見込みの時刻
        self.gate_open_until = 0.0          # 割り込みの声として通す期限
        self.echo_peak = -120.0             # AIが話している間に入った音の最大（ログ用）
        self.voice_peak = -120.0            # 割り込みとして通した音の最大（ログ用）
        self.raw_peak = -120.0              # エコー消し前の回り込みの最大（ログ用）
        self.aec = None
        if self.duplex and self.cfg.get("echo_cancel", True):
            self.aec = EchoCanceller(tail_ms=int(self.cfg.get("echo_tail_ms", 300)),
                                     delay_ms=int(self.cfg.get("echo_delay_ms", 300)))
        self.dial_timer = None
        self.call_mode = False              # 通話モード中か
        self.ai_text = ""
        self.started = time.time()
        # ---- 自動で切る仕組み（沈黙・「まだ話す？」・通話時間の上限） ----
        self.locked = False                 # 電話機の側で切った：受話器を置くまで話し中
        self.call_start = None              # 最初につながった時刻（交換手の転送後も数え続ける）
        self.quiet_since = time.monotonic() # 最後に声（あなた／AI）がした時刻
        self.silence_stage = 0              # 1：沈黙で一度声をかけた
        self.next_check = None              # 次に「まだ話す？」と聞く時刻
        self.check_pending = False          # 「まだ話す？」の返事待ち
        self.check_answered = False
        self.last_words = 0.0               # 最後にあなたが言葉を話した時刻
        self.caller_speaking = False        # あなたが話している途中か
        self.closing = False                # 別れのあいさつを頼んだ：言い終わったら切る
        self.closing_deadline = 0.0
        self.limit_sent = False
        self.watch_task = None
        self.usage_in = 0
        self.usage_out = 0

    # ---- 電話機への送信（音声のペース配分つき） -------------------------
    async def sender(self):
        t0 = None
        idx = 0
        while True:
            kind, payload = await self.out_q.get()
            if kind == "json":
                if payload.get("type") == "tts" and payload.get("state") == "start":
                    t0, idx = time.monotonic(), 0
                await self.dev.send_str(json.dumps(payload, ensure_ascii=False))
            elif kind == "audio":
                payload, pcm24 = payload
                if t0 is None:
                    t0, idx = time.monotonic(), 0
                target = t0 + max(0, idx - PREBUFFER_FRAMES) * FRAME_MS / 1000
                delay = target - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                elif delay < -0.5:
                    # 音が途切れていた（流すものがなかった）ので、時計を合わせ直す
                    t0, idx = time.monotonic(), PREBUFFER_FRAMES
                await self.dev.send_bytes(payload)
                if not self.call_mode:
                    monitor_send(0, pcm24)
                if self.aec is not None:
                    self.aec.add_reference(time.monotonic(), downsample_24k_to_16k(pcm24))
                idx += 1
                # 電話機の中に少したまるぶん（約0.4秒）を見込んで、流し終わる時刻を記録
                self.play_end = time.monotonic() + max(0, PREBUFFER_FRAMES) * FRAME_MS / 1000 + 0.1
            elif kind == "quit":
                return

    def send_json(self, obj):
        self.out_q.put_nowait(("json", obj))

    def tts(self, state, **extra):
        self.send_json({"session_id": self.session_id, "type": "tts", "state": state, **extra})

    def clear_outgoing(self):
        while not self.out_q.empty():
            try:
                self.out_q.get_nowait()
            except asyncio.QueueEmpty:
                break
        self.out_pcm.clear()

    def begin_sound(self):
        if not self.speaking:
            self.speaking = True
            self.tts("start")

    def end_sound(self):
        self.tones = False
        if self.speaking:
            self.flush_audio()
            self.speaking = False
            self.tts("stop")

    _rp_tail = None
    _rp_pos = 0.0

    def repitch(self, pcm: bytes, f: float) -> bytes:
        """声の高さを f 倍にする（テープの回転を変えるのと同じ。1より小さいと低く・ゆっくりになる）"""
        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        if x.size == 0:
            return pcm
        if self._rp_tail is not None:
            x = np.concatenate([[self._rp_tail], x])
            pos = self._rp_pos
        else:
            pos = 0.0
        if x.size < 2:
            self._rp_tail, self._rp_pos = float(x[-1]), pos
            return b""
        at = np.arange(pos, x.size - 1, f)
        y = np.interp(at, np.arange(x.size), x)
        self._rp_pos = (at[-1] + f) - (x.size - 1) if at.size else pos - (x.size - 1)
        self._rp_tail = float(x[-1])
        return np.clip(y, -32768, 32767).astype(np.int16).tobytes()

    _rm_phase = 0.0

    def robotize(self, pcm: bytes, amount: float, freq: float = 45.0) -> bytes:
        """ロボット声：低い周波数の波を掛け合わせて金属っぽい声にする（amount 0〜1）"""
        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        if x.size == 0:
            return pcm
        ph = self._rm_phase + 2 * np.pi * freq / OUT_RATE * np.arange(x.size)
        self._rm_phase = float((ph[-1] + 2 * np.pi * freq / OUT_RATE) % (2 * np.pi))
        a = min(max(amount, 0.0), 1.0)
        y = x * (1 - a) + x * np.sin(ph) * a * 1.4
        return np.clip(y, -32768, 32767).astype(np.int16).tobytes()

    def push_audio(self, pcm: bytes):
        gain = float(self.cfg.get("volume", 1.0))
        if gain != 1.0:
            x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) * gain
            pcm = np.clip(x, -32768, 32767).astype(np.int16).tobytes()
        self.out_pcm.extend(pcm)
        step = OUT_FRAME * 2
        while len(self.out_pcm) >= step:
            frame = bytes(self.out_pcm[:step])
            del self.out_pcm[:step]
            self.out_q.put_nowait(("audio", (self.encoder.encode(frame, OUT_FRAME), frame)))

    def flush_audio(self):
        if self.out_pcm:
            step = OUT_FRAME * 2
            frame = bytes(self.out_pcm) + b"\x00" * (step - len(self.out_pcm))
            self.out_pcm.clear()
            self.out_q.put_nowait(("audio", (self.encoder.encode(frame, OUT_FRAME), frame)))

    def play_tone(self, pcm: bytes):
        self.tones = True
        self.begin_sound()
        self.push_audio(pcm)
        self.flush_audio()

    # ---- 発信音・ダイヤル ---------------------------------------------
    def start_dial_tone(self):
        seconds = float(self.cfg.get("dial_tone_seconds", 20))
        log.info("発信音（%d秒以内にダイヤルしてください）", seconds)
        self.play_tone(dial_tone(seconds))
        self.cancel_dial_timer()
        self.dial_timer = asyncio.create_task(self.dial_timeout(seconds))

    def cancel_dial_timer(self):
        if self.dial_timer and not self.dial_timer.done():
            self.dial_timer.cancel()
        self.dial_timer = None

    async def dial_timeout(self, seconds):
        await asyncio.sleep(seconds)
        default = self.cfg.get("no_dial_persona")
        if not self.cfg.get("no_dial_operator", False):
            # 本物の電話と同じ：ダイヤルされなかったので、受話器を置くまで話し中
            log.info("ダイヤルされなかったので、受話器を置くまで話し中にします")
            self.dial_timer = None
            self.lock_busy()
            return
        if default is None:
            self.end_sound()
            return
        log.info("ダイヤルされなかったので %s 番につなぎます", default)
        self.dial_timer = None
        await self.dial(int(default))

    async def dial(self, digit: int, keep_audio=False):
        """digit 番のキャラクターにかける（今の相手とは切る）"""
        if self.locked:
            log.info("ダイヤル %d：いったん受話器を置いてください（無視します）", digit)
            return
        self.cancel_dial_timer()
        if not keep_audio:
            self.clear_outgoing()
        await self.close_openai()
        persona = self.personas.get(str(digit))
        call_digit = self.cfg.get("call_mode_digit", 9)
        if persona is None and call_digit is not None and digit == int(call_digit):
            await self.start_call_mode()
            return
        if persona is None:
            log.info("ダイヤル %d：この番号は使われていません", digit)
            self.play_tone(busy_tone(3))
            self.start_dial_tone()
            return
        log.info("ダイヤル %d：%s に発信中…", digit, persona.get("name", ""))
        self.play_tone(ringback(int(self.cfg.get("rings", 2))))
        try:
            await self.connect_persona(digit, persona)
        except Exception:
            log.exception("OpenAI への接続に失敗しました")
            self.play_tone(busy_tone(3))
            self.end_sound()

    # ---- 通話モード -------------------------------------------------------
    async def start_call_mode(self):
        global ACTIVE_CALL
        if not CALL_CLIENTS:
            log.info("通話モード：Macの通話用プログラムが動いていません")
            self.play_tone(busy_tone(3))
            self.start_dial_tone()
            return
        self.end_sound()
        self.clear_outgoing()
        self.call_mode = True
        ACTIVE_CALL = self
        self.tones = False
        self.begin_sound()
        call_clients_send({"type": "start"})
        log.info("===== 通話モード：受話器がMacのマイク／スピーカーになりました =====")

    def stop_call_mode(self):
        global ACTIVE_CALL
        if self.call_mode:
            self.call_mode = False
            call_clients_send({"type": "stop"})
            log.info("===== 通話モードを終わりました =====")
        if ACTIVE_CALL is self:
            ACTIVE_CALL = None

    def call_audio_from_mac(self, pcm24: bytes):
        # 遅れがたまりすぎたら（約0.6秒以上）捨てて追いつく
        if self.out_q.qsize() > 10:
            return
        self.push_audio(pcm24)

    # ---- OpenAI ---------------------------------------------------------
    async def oa_send(self, obj):
        if self.oa is not None and not self.oa.closed:
            await self.oa.send_str(json.dumps(obj, ensure_ascii=False))

    def build_instructions(self, digit, persona):
        parts = []
        common = self.cfg.get("common_instructions")
        if common:
            parts.append(common.strip())
        parts.append(str(persona.get("instructions", "")).strip())
        if persona.get("operator"):
            lines = []
            for no, p in sorted(self.personas.items()):
                if str(no) == str(digit):
                    continue
                desc = p.get("description") or p.get("name", "")
                lines.append(f"・{no}番：{desc}")
            parts.append(
                "【つなげる番号の一覧】\n" + "\n".join(lines) +
                "\n相手がどこかにつないでほしいと言ったら、「2番ですね、おつなぎします」のように番号を復唱してから、"
                "connect_to ツールでその番号につないでください。一覧にない番号にはつながりません。"
            )
        t = time.localtime()
        wd = "月火水木金土日"[t.tm_wday]
        parts.append(f"【今日の日付】今日は{t.tm_year}年{t.tm_mon}月{t.tm_mday}日（{wd}）です。")
        parts.append(("【通話の決まり】end_call は電話を切る機能です。次のどちらかのときだけ、あなたらしく短く別れを告げてから end_call を呼んでください。"
                "(1) 相手が「もう切るね」「またかけます」「さようなら」のように、電話を終えたいとはっきり言ったとき。"
                "(2) システムの指示で「まだ話す？」と確認したあと、相手の返事が「まだ話したい」のように続ける気持ちをはっきり示していないとき。"
                "それ以外では end_call を呼ばないでください。システムの指示がないのに、自分から「まだ話す？」と聞いたり、会話を終わらせようとしたりしないでください。"))
        return "\n\n".join(p for p in parts if p)

    def turn_detection(self, oc):
        vad = oc.get("turn_detection", {})
        td = {
            # 雑音で勝手に返事しないよう、文字起こしで言葉が取れたときだけ返事させる
            "create_response": not oc.get("respond_only_to_words", True),
            "interrupt_response": self.duplex,
        }
        if vad.get("type", "semantic_vad") == "semantic_vad":
            # 話の中身から「言い終わったか」を判断する。low だと、言葉の途中の間（ま）では割り込まない
            td.update({"type": "semantic_vad", "eagerness": vad.get("eagerness", "low")})
        else:
            td.update({
                "type": "server_vad",
                "threshold": vad.get("threshold", 0.6),
                "prefix_padding_ms": vad.get("prefix_padding_ms", 300),
                "silence_duration_ms": vad.get("silence_duration_ms", 1000),
            })
        return td

    async def connect_persona(self, digit, persona):
        oc = self.cfg.get("openai", {})
        model = oc.get("model", "gpt-realtime-2.1")
        voice = persona.get("voice") or oc.get("voice", "marin")
        self.oa = await self.http.ws_connect(
            f"{REALTIME_URL}?model={model}",
            headers={"Authorization": f"Bearer {API_KEY}"},
            max_msg_size=0,
            heartbeat=20,
        )
        vad = oc.get("turn_detection", {})
        session = {
            "type": "realtime",
            "model": model,
            "output_modalities": ["audio"],
            "instructions": self.build_instructions(digit, persona),
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": OUT_RATE},
                    "noise_reduction": {"type": "near_field"},
                    "transcription": {
                        "model": oc.get("transcribe_model", "gpt-4o-mini-transcribe"),
                        "language": "ja",
                    },
                    "turn_detection": self.turn_detection(oc),
                },
                "output": {
                    "format": {"type": "audio/pcm", "rate": OUT_RATE},
                    "voice": voice,
                },
            },
        }
        session["tools"] = [{
            "type": "function",
            "name": "end_call",
            "description": "電話を切る。相手が電話を終えたいとはっきり言ったとき、または「まだ話す？」の確認に相手が続けたいとはっきり答えなかったときだけ、別れを告げてから使う",
            "parameters": {"type": "object", "properties": {}},
        }]
        session["tool_choice"] = "auto"
        if persona.get("operator"):
            session["tools"] += [{
                "type": "function",
                "name": "connect_to",
                "description": "相手が希望した番号のキャラクターに電話をつなぐ",
                "parameters": {
                    "type": "object",
                    "properties": {"number": {"type": "integer", "description": "つなぐ番号（0〜9）"}},
                    "required": ["number"],
                },
            }]
        await self.oa_send({"type": "session.update", "session": session})
        self.persona_no = digit
        now = time.monotonic()
        if self.call_start is None:
            self.call_start = now
            m = float(self.cfg.get("continue_check_minutes", 5) or 0)
            self.next_check = now + m * 60 if m > 0 else None
        self.quiet_since = now
        self.silence_stage = 0
        self.check_pending = self.check_answered = False
        self.closing = False
        self.last_words = 0.0
        self.caller_speaking = False
        self.oa_reader = asyncio.create_task(self.openai_reader(self.oa))
        log.info("===== %d番「%s」につながりました（声 %s） =====", digit, persona.get("name", ""), voice)
        greeting = persona.get("greeting")
        if greeting:
            # あいさつのときも、キャラクターの性格・声と話し方の説明をすべて渡す
            # （あいさつの文だけを渡すと、ふつうの明るい調子で言ってしまうため）
            full = self.build_instructions(digit, persona)
            directive = ("\n\n【今すること】あなたは今、電話に出たところです。"
                         "上に書いた【声と話し方】のとおりの声と調子で、次のあいさつだけを言ってください。"
                         "ほかのことは言わないでください。\n" + str(greeting).strip())
            await self.oa_send({"type": "response.create",
                                "response": {"instructions": full + directive}})
        else:
            self.end_sound()  # 呼び出し音のあと、相手が話すのを待つ

    async def close_openai(self):
        if self.current_response:
            self.cancelled.add(self.current_response)
        self.current_response = None
        self.pending_transfer = None
        self.responding = False
        self.ai_text = ""
        if self.oa_reader is not None:
            self.oa_reader.cancel()
            self.oa_reader = None
        if self.oa is not None:
            await self.oa.close()
            self.oa = None
            log.info("（%s番との通話を切りました）", self.persona_no)
        self.persona_no = None

    async def openai_reader(self, oa):
        async for msg in oa:
            if msg.type != aiohttp.WSMsgType.TEXT:
                if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break
                continue
            ev = json.loads(msg.data)
            t = ev.get("type", "")

            if t in ("response.output_audio.delta", "response.audio.delta"):
                rid = ev.get("response_id")
                if rid in self.cancelled:
                    continue
                if self.current_response != rid:
                    self.ai_audio_started = time.monotonic()
                    self._rp_tail = None  # 新しい返事：声の高さ変換をリセット
                self.current_response = rid
                self.tones = False
                self.begin_sound()
                pcm = base64.b64decode(ev["delta"])
                persona = self.personas.get(str(self.persona_no)) or {}
                pitch = float(persona.get("pitch", 1.0) or 1.0)
                if pitch != 1.0:
                    pcm = self.repitch(pcm, pitch)
                robot = float(persona.get("robot", 0) or 0)
                if robot > 0:
                    pcm = self.robotize(pcm, robot, float(persona.get("robot_freq", 120) or 120))
                self.push_audio(pcm)

            elif t in ("response.output_audio_transcript.delta", "response.audio_transcript.delta"):
                self.ai_text += ev.get("delta", "")

            elif t in ("response.output_audio_transcript.done", "response.audio_transcript.done"):
                text = ev.get("transcript") or self.ai_text
                self.ai_text = ""
                if text:
                    log.info("AI   : %s", text)
                    self.tts("sentence_start", text=text)

            elif t == "conversation.item.input_audio_transcription.completed":
                text = ev.get("transcript", "").strip()
                words = "".join(ch for ch in text if ch.isalnum())
                if words:
                    log.info("あなた: %s", text)
                    self.last_user_text = text
                    self.last_words = self.quiet_since = time.monotonic()
                    self.silence_stage = 0
                    if self.check_pending:
                        self.check_answered = True
                    self.send_json({"session_id": self.session_id, "type": "stt", "text": text})
                    if self.cfg.get("openai", {}).get("respond_only_to_words", True) and not self.responding:
                        await self.oa_send({"type": "response.create"})
                else:
                    log.info("（言葉にならない音だったので、返事をしません）")

            elif t == "input_audio_buffer.speech_started":
                self.quiet_since = time.monotonic()  # 誰か（何か）が話している：沈黙ではない
                self.caller_speaking = True
                self.silence_stage = 0
                guard = float(self.cfg.get("barge_in_guard_ms", 600)) / 1000
                # AIの声は実際より速く届くので、応答が終わっていても、まだ流している途中のことがある
                if (self.duplex and self.ai_playing() and self.ai_audio_started
                        and time.monotonic() - self.ai_audio_started > guard):
                    log.info("（割り込み：AIの話を止めます）")
                    if self.current_response:
                        self.cancelled.add(self.current_response)
                        self.current_response = None
                    self.clear_outgoing()
                    self.speaking = False
                    self.ai_audio_started = 0.0
                    self.tts("stop")

            elif t == "input_audio_buffer.speech_stopped":
                self.caller_speaking = False
                self.quiet_since = time.monotonic()  # 沈黙は話し終わってから数える

            elif t == "response.created":
                self.responding = True

            elif t == "response.function_call_arguments.done":
                if ev.get("name") == "connect_to":
                    try:
                        number = int(json.loads(ev.get("arguments") or "{}").get("number"))
                        heard = number_from_text(self.last_user_text, self.personas)
                        if heard is not None and heard != number:
                            log.info("（交換手は %d番と聞き取りましたが、文字起こし「%s」の %d番を使います）",
                                     number, self.last_user_text, heard)
                            number = heard
                        self.pending_transfer = number
                        log.info("（交換手が %d番におつなぎします）", self.pending_transfer)
                    except (TypeError, ValueError):
                        pass
                elif ev.get("name") == "end_call":
                    recent = self.last_words and time.monotonic() - self.last_words < 30
                    if (self.check_pending and self.check_answered) or recent:
                        log.info("（キャラクターが電話を切ります）")
                        self.closing_deadline = time.monotonic() + 25
                        self.closing = True
                    else:
                        log.info("（end_call は無視：最近あなたが話していません）")

            elif t == "response.done":
                resp = ev.get("response", {})
                usage = resp.get("usage") or {}
                self.usage_in += usage.get("input_tokens", 0)
                self.usage_out += usage.get("output_tokens", 0)
                rid = resp.get("id")
                self.current_response = None
                self.responding = False
                if self.check_pending and self.check_answered and not self.closing:
                    log.info("（まだ話したいそうです）")
                    self.check_pending = self.check_answered = False
                if resp.get("status") == "failed":
                    log.warning("応答に失敗: %s", json.dumps(resp.get("status_details"), ensure_ascii=False))
                if self.pending_transfer is not None:
                    number = self.pending_transfer
                    self.pending_transfer = None
                    asyncio.create_task(self.dial(number, keep_audio=True))
                    return
                if rid not in self.cancelled:
                    self.end_sound()

            elif t == "error":
                log.error("OpenAI エラー: %s", json.dumps(ev.get("error"), ensure_ascii=False))

            elif t in ("session.created", "session.updated"):
                log.info("OpenAI: %s", t)

    # ---- 自動で切る仕組み ------------------------------------------------
    ASK_SILENCE = ("（システムからの指示）相手がしばらく黙っています。あなたらしく、ひとことで相手の様子をうかがってください"
                   "（例：「聞いてる？」「寝ちゃった？」「あれっ、いる？」）。")
    BYE_SILENCE = ("（システムからの指示）相手から返事がありません。あなたらしく「いないみたいだから、いったん切るね」のように、"
                   "ひとことで別れを告げてください。質問はしないでください。")
    ASK_CONTINUE = ("（システムからの指示）通話がしばらく続いています。あなたらしい理由（忙しい、用事がある、眠くなってきた など）を"
                    "ひとこと添えて、「まだ話す？」と短く確認してください。end_call はまだ呼ばないでください。")
    BYE_LIMIT = ("（システムからの指示）通話を終える時間です。あなたらしい理由（用事、来客、忙しい など）で、"
                 "短く謝って、電話を切ると伝えてください。質問はしないでください。")

    async def say_now(self, instructions):
        """この1回の返事だけ、指示を足して話させる（キャラクターの性格はそのまま）"""
        await self.oa_send({"type": "conversation.item.create", "item": {
            "type": "message", "role": "system",
            "content": [{"type": "input_text", "text": instructions}]}})
        await self.oa_send({"type": "response.create"})

    async def request_goodbye(self, why, instructions):
        log.info("（自動で切ります：%s → 別れのあいさつ）", why)
        self.closing_deadline = time.monotonic() + 25
        self.closing = True
        await self.say_now(instructions)

    def lock_busy(self):
        self.locked = True
        self.clear_outgoing()
        self.play_tone(busy_tone(120))
        self.end_sound()

    async def auto_hangup(self, why):
        log.info("===== 電話機の側で切りました（%s）：受話器を置くまで話し中 =====", why)
        self.locked = True
        self.closing = False
        self.check_pending = self.check_answered = False
        await self.close_openai()
        self.lock_busy()

    async def watch(self):
        while True:
            await asyncio.sleep(0.5)
            try:
                if self.oa is None or self.locked or self.call_mode:
                    continue
                cfg = self.cfg
                now = time.monotonic()
                if self.responding or self.ai_playing() or self.caller_speaking:
                    self.quiet_since = now  # 沈黙は、誰も話していないときだけ数える
                idle = not self.responding and not self.ai_playing() and not self.caller_speaking
                if self.closing:
                    if idle and now - self.quiet_since > 0.4:
                        await self.auto_hangup("別れのあいさつが終わった")
                    elif now > self.closing_deadline:
                        await self.auto_hangup("別れのあいさつが終わらない")
                    continue
                limit = float(cfg.get("max_call_minutes", 15) or 0)
                if limit > 0 and self.call_start and now - self.call_start >= limit * 60:
                    if not self.limit_sent and idle:
                        self.limit_sent = True
                        await self.request_goodbye("通話時間の上限", self.BYE_LIMIT)
                    elif now - self.call_start >= limit * 60 + 60:
                        await self.auto_hangup("通話時間の上限（話が途切れない）")
                    continue
                m = float(cfg.get("continue_check_minutes", 5) or 0)
                if m > 0 and self.next_check and now >= self.next_check and idle and not self.check_pending:
                    self.next_check = now + m * 60
                    self.check_pending, self.check_answered = True, False
                    self.silence_stage = 0
                    self.quiet_since = now
                    log.info("（「まだ話す？」と聞きます）")
                    await self.say_now(self.ASK_CONTINUE)
                    continue
                sil = float(cfg.get("silence_check_seconds", 10) or 0)
                if sil > 0 and idle and now - self.quiet_since >= sil:
                    if self.silence_stage == 0:
                        self.silence_stage = 1
                        self.quiet_since = now
                        log.info("（%d秒黙っているので、声をかけます）", sil)
                        await self.say_now(self.ASK_SILENCE)
                    else:
                        await self.request_goodbye("返事がない", self.BYE_SILENCE)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("自動で切る仕組みでエラー")

    # ---- 電話機から -----------------------------------------------------
    async def on_device_text(self, data: str):
        try:
            msg = json.loads(data)
        except json.JSONDecodeError:
            return
        t = msg.get("type")
        if self.call_mode and t == "listen":
            return
        if self.call_mode and t == "abort":
            # 通話モード中の「打ち切り」＝受話器が置かれた：通話モードを終えて、電話機を待機に戻す
            log.info("（通話モード中に受話器が置かれました）")
            self.stop_call_mode()
            self.clear_outgoing()
            self.speaking = False
            self.tts("stop")
            return
        if t == "listen" and msg.get("state") == "start":
            if not self.duplex:
                await self.oa_send({"type": "input_audio_buffer.clear"})
        elif t == "mcp":
            payload = msg.get("payload") or {}
            if payload.get("method") == "notifications/dial":
                digit = (payload.get("params") or {}).get("digit")
                if isinstance(digit, int):
                    await self.dial(digit)
        elif t == "abort":
            log.info("（電話機から打ち切り）")
            self.report_levels()
            self.cancel_dial_timer()
            if self.current_response:
                self.cancelled.add(self.current_response)
                await self.oa_send({"type": "response.cancel"})
                self.current_response = None
            self.clear_outgoing()
            # 送りかけの「tts stop」も消えているので、必ず送り直す（電話機を「話し中」から戻す）
            self.speaking = False
            self.tts("stop")

    async def on_device_audio(self, data: bytes):
        if self.call_mode:
            try:
                call_clients_send(self.decoder.decode(data, IN_FRAME))  # 16kHz の声をMacへ
            except opuslib.OpusError:
                pass
            return
        if self.oa is None or self.tones:
            return  # 発信音・呼び出し音の間はマイクの音を捨てる
        if not self.duplex:
            # 半二重：AIが話している間と、電話機が流し終わってから少しの間は、
            # マイク音を捨てる（受話器の回り込みを相手の声と間違えないため）
            # 会場スピーカー（monitor.py）が動いているときは、スピーカーの音の残りを拾わないよう長めに待つ
            if MONITORS:
                tail = float(self.cfg.get("half_duplex_tail_speaker_ms", 1200)) / 1000
            else:
                tail = float(self.cfg.get("half_duplex_tail_ms", 600)) / 1000
            if (self.speaking or not self.out_q.empty()
                    or time.monotonic() < self.play_end + tail):
                return
        try:
            pcm = self.decoder.decode(data, IN_FRAME)
        except opuslib.OpusError:
            return
        if not self.ai_playing():
            monitor_send(1, pcm)  # 会場スピーカーへ（AIが話していない間だけ）
        if self.aec is not None:
            raw = np.frombuffer(pcm, dtype=np.int16)
            if self.ai_playing():
                r = float(np.sqrt(np.mean(raw.astype(np.float32) ** 2)))
                self.raw_peak = max(self.raw_peak, 20 * np.log10(max(r, 1.0) / 32768))
            cleaned = self.aec.process(time.monotonic(), raw)
            pcm = cleaned.tobytes()
        if self.duplex:
            pcm = self.echo_gate(pcm)
        pcm24 = resample_16k_to_24k(pcm)
        await self.oa_send({"type": "input_audio_buffer.append",
                            "audio": base64.b64encode(pcm24).decode()})

    def ai_playing(self):
        return not self.tones and (self.speaking or not self.out_q.empty()
                                   or time.monotonic() < self.play_end)

    def report_levels(self):
        if self.echo_peak > -120 or self.voice_peak > -120:
            log.info("（音の大きさ：回り込み エコー消し前 最大 %.0f dB → 後 最大 %.0f dB／割り込みの声 最大 %.0f dB）",
                     self.raw_peak, self.echo_peak, self.voice_peak)
            self.echo_peak = self.voice_peak = self.raw_peak = -120.0
            if self.aec is not None:
                m = self.aec.measure_delay()
                if m:
                    lag_ms, corr = m
                    log.info("（エコーの遅れ 推定 %.0f ミリ秒・一致度 %.2f）", lag_ms, corr)
                    if self.cfg.get("echo_delay_auto", True) and corr >= 0.2:
                        self.aec.delay = max(0.0, (lag_ms - 80) / 1000)

    def echo_gate(self, pcm: bytes) -> bytes:
        """AIが話している間は、小さい音（スピーカーの回り込み）を無音にして、大きい声だけ通す"""
        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
        db = 20 * np.log10(max(rms, 1.0) / 32768)
        now = time.monotonic()
        if not self.ai_playing():
            self.report_levels()
            self.quiet_peak = max(getattr(self, "quiet_peak", -120.0), db)
            return pcm
        level = float(self.cfg.get("barge_in_level_db", -30))
        if db >= level:
            self.gate_open_until = now + float(self.cfg.get("barge_in_hold_ms", 1200)) / 1000
        if now < self.gate_open_until:
            self.voice_peak = max(self.voice_peak, db)
            return pcm
        self.echo_peak = max(self.echo_peak, db)
        return b"\x00" * len(pcm)

    # ---- 通話全体 -------------------------------------------------------
    async def run(self):
        first = await self.dev.receive(timeout=10)
        if first.type != aiohttp.WSMsgType.TEXT or json.loads(first.data).get("type") != "hello":
            log.warning("hello が来ませんでした")
            return
        await self.dev.send_str(json.dumps({
            "type": "hello",
            "transport": "websocket",
            "session_id": self.session_id,
            "audio_params": {"format": "opus", "sample_rate": OUT_RATE,
                             "channels": 1, "frame_duration": FRAME_MS},
        }))
        log.info("===== 受話器が上がりました =====")

        sender = asyncio.create_task(self.sender())
        self.watch_task = asyncio.create_task(self.watch())
        if self.cfg.get("dial_mode", True) and self.personas:
            self.start_dial_tone()
        else:
            await self.dial(int(self.cfg.get("no_dial_persona", 1)))
        try:
            async for msg in self.dev:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    await self.on_device_audio(msg.data)
                elif msg.type == aiohttp.WSMsgType.TEXT:
                    await self.on_device_text(msg.data)
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                    break
        finally:
            self.report_levels()
            if getattr(self, "quiet_peak", -120.0) > -120:
                log.info("（音の大きさ：AIが黙っている間（あなたの声を含む） 最大 %.0f dB）", self.quiet_peak)
            self.cancel_dial_timer()
            if self.watch_task is not None:
                self.watch_task.cancel()
            self.stop_call_mode()
            if self.aec is not None:
                self.aec.close()
                self.aec = None
            self.out_q.put_nowait(("quit", None))
            await self.close_openai()
            sender.cancel()
            minutes = (time.time() - self.started) / 60
            log.info("===== 受話器が置かれました（%.1f分・トークン 入力%d / 出力%d） =====",
                     minutes, self.usage_in, self.usage_out)


async def handle_ws(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=30, max_msg_size=0)
    await ws.prepare(request)
    log.info("電話機が接続しました（%s）", request.remote)
    try:
        await Call(ws, request.app["http"]).run()
    except Exception:
        log.exception("通話中にエラー")
    finally:
        await ws.close()
    return ws


async def main():
    if not API_KEY:
        raise SystemExit("OPENAI_API_KEY が設定されていません（.env を確認してください）")
    cfg = load_config()
    http = aiohttp.ClientSession()

    ws_app = web.Application()
    ws_app["http"] = http
    ws_app.router.add_get("/xiaozhi/v1/", handle_ws)
    ws_app.router.add_get("/xiaozhi/v1", handle_ws)
    ws_app.router.add_get("/monitor", handle_monitor)
    ws_app.router.add_get("/call", handle_call)

    ota_app = web.Application()
    ota_app.router.add_route("*", "/xiaozhi/ota/", handle_ota)
    ota_app.router.add_route("*", "/xiaozhi/ota", handle_ota)

    ws_runner = web.AppRunner(ws_app)
    ota_runner = web.AppRunner(ota_app)
    await ws_runner.setup()
    await ota_runner.setup()
    await web.TCPSite(ws_runner, "0.0.0.0", cfg.get("ws_port", 8000)).start()
    await web.TCPSite(ota_runner, "0.0.0.0", cfg.get("ota_port", 8003)).start()
    log.info("中継サーバー起動：会話 :%s / 接続案内 :%s（MacのIP %s）",
             cfg.get("ws_port", 8000), cfg.get("ota_port", 8003), cfg.get("host_ip"))
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
