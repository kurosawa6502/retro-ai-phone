"""
エコーキャンセラー（libspeexdsp を ctypes で直接使う）

電話機のマイクには、受話器のスピーカーから出たAIの声が回り込んで入ってくる。
中継サーバーは「AIの声として何を流したか」を知っているので、それを手本（参照信号）にして、
マイクの音から同じ成分を差し引く。

  - 16kHz・20ms単位で処理（マイクの1フレーム60ms＝3回）
  - 参照信号は「電話機に送った時刻」つきで記録し、マイクの音が届いた時刻から
    delay_ms だけ前の参照を合わせる（大まかな位置合わせ）。細かいずれは Speex が吸収する。
  - 実際の遅れを自動で測る機能つき（相互相関）。測った値はログに出す。
"""

import ctypes
import ctypes.util
import collections

import numpy as np

RATE = 16000
SUB = 320  # 20ms（マイクの1フレーム60ms＝3回）

SPEEX_ECHO_SET_SAMPLING_RATE = 24
SPEEX_PREPROCESS_SET_DENOISE = 0
SPEEX_PREPROCESS_SET_ECHO_SUPPRESS = 20
SPEEX_PREPROCESS_SET_ECHO_SUPPRESS_ACTIVE = 22
SPEEX_PREPROCESS_SET_ECHO_STATE = 24

_lib = None


def _load():
    global _lib
    if _lib is None:
        name = ctypes.util.find_library("speexdsp") or "libspeexdsp.so.1"
        lib = ctypes.CDLL(name)
        lib.speex_echo_state_init.restype = ctypes.c_void_p
        lib.speex_echo_state_init.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.speex_echo_cancellation.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(ctypes.c_int16)] * 3
        lib.speex_echo_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        lib.speex_echo_state_destroy.argtypes = [ctypes.c_void_p]
        lib.speex_preprocess_state_init.restype = ctypes.c_void_p
        lib.speex_preprocess_state_init.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.speex_preprocess_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        lib.speex_preprocess_run.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16)]
        lib.speex_preprocess_state_destroy.argtypes = [ctypes.c_void_p]
        _lib = lib
    return _lib


class EchoCanceller:
    def __init__(self, tail_ms=300, delay_ms=300, suppress_db=-40, suppress_active_db=-25):
        lib = _load()
        self.lib = lib
        self.delay = delay_ms / 1000
        self.st = lib.speex_echo_state_init(SUB, int(RATE * tail_ms / 1000))
        rate = ctypes.c_int(RATE)
        lib.speex_echo_ctl(self.st, SPEEX_ECHO_SET_SAMPLING_RATE, ctypes.byref(rate))
        self.pp = lib.speex_preprocess_state_init(SUB, RATE)
        off = ctypes.c_int(0)
        lib.speex_preprocess_ctl(self.pp, SPEEX_PREPROCESS_SET_DENOISE, ctypes.byref(off))
        lib.speex_preprocess_ctl(self.pp, SPEEX_PREPROCESS_SET_ECHO_STATE, ctypes.c_void_p(self.st))
        s1 = ctypes.c_int(int(suppress_db))
        s2 = ctypes.c_int(int(suppress_active_db))
        lib.speex_preprocess_ctl(self.pp, SPEEX_PREPROCESS_SET_ECHO_SUPPRESS, ctypes.byref(s1))
        lib.speex_preprocess_ctl(self.pp, SPEEX_PREPROCESS_SET_ECHO_SUPPRESS_ACTIVE, ctypes.byref(s2))
        # 参照信号の記録：(送った時刻, 16kHz PCM の numpy 配列)
        self.ref = collections.deque()
        # 遅れの自動測定用
        self.meas_mic = []
        self.meas_ref = []

    def close(self):
        if self.st:
            self.lib.speex_preprocess_state_destroy(self.pp)
            self.lib.speex_echo_state_destroy(self.st)
            self.st = self.pp = None

    # ---- 参照信号（電話機に送った音） ----
    def add_reference(self, t_sent: float, pcm16k: np.ndarray):
        self.ref.append((t_sent, pcm16k.astype(np.int16)))
        while self.ref and self.ref[0][0] < t_sent - 5.0:
            self.ref.popleft()

    def reference_for(self, t_end: float, n: int, delay: float) -> np.ndarray:
        """マイクの音（t_end に届いた n サンプル）に対応する参照信号を取り出す"""
        out = np.zeros(n, dtype=np.int16)
        start = t_end - delay - n / RATE
        for t0, pcm in self.ref:
            # pcm は t0 から t0+len/RATE まで
            a = int(round((t0 - start) * RATE))
            b = a + len(pcm)
            lo, hi = max(a, 0), min(b, n)
            if lo < hi:
                out[lo:hi] = pcm[lo - a:hi - a]
        return out

    # ---- マイクの音を処理 ----
    def process(self, t_arrival: float, mic: np.ndarray) -> np.ndarray:
        n = len(mic)
        far = self.reference_for(t_arrival, n, self.delay)
        # 遅れ測定用（位置合わせなしの参照も記録）
        self.meas_mic.append(mic.copy())
        self.meas_ref.append(self.reference_for(t_arrival, n, 0.0))
        out = np.empty(n, dtype=np.int16)
        p = ctypes.POINTER(ctypes.c_int16)
        for i in range(0, n - SUB + 1, SUB):
            rec = np.ascontiguousarray(mic[i:i + SUB], dtype=np.int16)
            ply = np.ascontiguousarray(far[i:i + SUB], dtype=np.int16)
            res = np.empty(SUB, dtype=np.int16)
            self.lib.speex_echo_cancellation(self.st, rec.ctypes.data_as(p), ply.ctypes.data_as(p),
                                             res.ctypes.data_as(p))
            self.lib.speex_preprocess_run(self.pp, res.ctypes.data_as(p))
            out[i:i + SUB] = res
        return out

    def measure_delay(self, max_ms=1500):
        """これまでのマイク音と参照信号から、回り込みの遅れ（ミリ秒）と相関の強さを推定する"""
        if not self.meas_mic:
            return None
        mic = np.concatenate(self.meas_mic).astype(np.float64)
        ref = np.concatenate(self.meas_ref).astype(np.float64)
        self.meas_mic, self.meas_ref = [], []
        if len(mic) < RATE or np.std(ref) < 1:
            return None
        max_lag = int(RATE * max_ms / 1000)
        n = 1
        while n < len(mic) + max_lag:
            n *= 2
        M = np.fft.rfft(mic - mic.mean(), n)
        R = np.fft.rfft(ref - ref.mean(), n)
        cc = np.fft.irfft(M * np.conj(R), n)[:max_lag]
        lag = int(np.argmax(np.abs(cc)))
        norm = np.sqrt(np.sum((mic - mic.mean()) ** 2) * np.sum((ref - ref.mean()) ** 2)) + 1e-9
        return lag * 1000 / RATE, float(abs(cc[lag]) / norm)
