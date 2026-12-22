"""Convert all 3,503 Piper MP3 clips in Be Gau An Toan to VieNeu-TTS-Rust (base, 24kHz, 64kbps).

Features:
- Automatic resume: skips any MP3 already encoded at 24000 Hz (>= 1500 bytes).
- Atomic file writes (.tmp -> replace) so interruptions never corrupt files.
- Automatic server restart on timeout/error for rock-solid multi-hour runs.
"""
import argparse
import io
import json
import pathlib
import re
import struct
import subprocess
import time
import urllib.request
import wave

import lameenc

ROOT = pathlib.Path(r"G:\APP Be Gau An Toan")
AUDIO_DIR = ROOT / "assets" / "audio"
TEXTS_PATH = ROOT / "scripts" / "tts-texts.json"
VIENEU_DIR = pathlib.Path(r"G:\AI-Stack\TTS\VieNeu-TTS-Rust")
VIENEU_EXE = VIENEU_DIR / "vieneu.exe"

SR_MAP = {3: [44100, 48000, 32000, 0], 2: [22050, 24000, 16000, 0], 0: [11025, 12000, 8000, 0]}


def mp3_sample_rate(path: pathlib.Path) -> int:
    if not path.exists() or path.stat().st_size < 1500:
        return 0
    b = path.read_bytes()[:4096]
    i = 0
    if len(b) > 10 and b[:3] == b"ID3":
        i = 10 + (((b[6] & 0x7F) << 21) | ((b[7] & 0x7F) << 14) | ((b[8] & 0x7F) << 7) | (b[9] & 0x7F))
    for j in range(i, min(len(b) - 4, i + 2048)):
        if b[j] == 0xFF and (b[j + 1] & 0xE0) == 0xE0:
            ver = (b[j + 1] >> 3) & 3
            layer = (b[j + 1] >> 1) & 3
            br_i = (b[j + 2] >> 4) & 0xF
            sr_i = (b[j + 2] >> 2) & 3
            if ver in SR_MAP and layer == 1 and br_i not in (0, 15) and sr_i != 3:
                return SR_MAP[ver][sr_i]
    return 0


def normalize_for_tts(text: str) -> str:
    s = text.strip()
    s = re.sub(r"\bATGT\b", "an toàn giao thông", s)
    s = s.replace(" / ", " hoặc ").replace("/", " hoặc ")
    s = s.replace("—", ", ").replace("–", " đến ")
    s = re.sub(r"\s+", " ", s)
    if s and s[-1] not in ".!?":
        s += "."
    return s


def wav_bytes_to_mp3(wav_bytes: bytes, target_bitrate: int = 64) -> bytes:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if sw != 2:
        raise ValueError(f"Unsupported sample width: {sw}")
    samples = struct.unpack(f"<{len(raw)//2}h", raw)
    if ch == 2:
        samples = [(samples[i] + samples[i + 1]) // 2 for i in range(0, len(samples) - 1, 2)]
    if sr == 48000:
        samples = [(samples[i] + samples[i + 1]) // 2 for i in range(0, len(samples) - 1, 2)]
        sr = 24000
    pcm = struct.pack(f"<{len(samples)}h", *samples)
    enc = lameenc.Encoder()
    enc.set_bit_rate(target_bitrate)
    enc.set_in_sample_rate(sr)
    enc.set_channels(1)
    enc.set_quality(2)
    return bytes(enc.encode(pcm) + enc.flush())


def start_server(port: int):
    proc = subprocess.Popen(
        [str(VIENEU_EXE), "serve", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(VIENEU_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}/health"
    t0 = time.time()
    while time.time() - t0 < 90.0:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    return proc
        except Exception:
            time.sleep(0.5)
    proc.kill()
    raise RuntimeError(f"VieNeu server failed to start on port {port}")


def stop_server(proc):
    if not proc:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def synthesize(port: int, text: str, voice: str) -> bytes:
    payload = json.dumps(
        {
            "model": "vieneu",
            "voice": voice,
            "input": text,
            "response_format": "wav",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/audio/speech",
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", default="ngoc_huyen")
    ap.add_argument("--port", type=int, default=18767)
    args = ap.parse_args()

    items = json.loads(TEXTS_PATH.read_text(encoding="utf-8"))
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)

    todo = []
    already_done = 0
    for it in items:
        key = it["key"]
        mp3_path = AUDIO_DIR / f"{key}.mp3"
        if mp3_sample_rate(mp3_path) == 24000:
            already_done += 1
        else:
            todo.append((key, mp3_path, it["text"]))

    print(
        f"Total items: {len(items)} | Already 24kHz VieNeu-TTS: {already_done} | To convert: {len(todo)}",
        flush=True,
    )
    if not todo:
        print("ALL ALREADY CONVERTED!", flush=True)
        return

    proc = start_server(args.port)
    print(f"VieNeu-TTS-Rust (base) ready on port {args.port} (voice={args.voice})", flush=True)
    t_start = time.time()
    converted = 0
    try:
        for idx, (key, mp3_path, raw_text) in enumerate(todo, 1):
            tts_text = normalize_for_tts(raw_text)
            for attempt in range(3):
                try:
                    t0 = time.time()
                    wav_data = synthesize(args.port, tts_text, args.voice)
                    mp3_data = wav_bytes_to_mp3(wav_data, target_bitrate=64)
                    tmp = mp3_path.with_suffix(".mp3.tmp")
                    tmp.write_bytes(mp3_data)
                    tmp.replace(mp3_path)
                    dt = time.time() - t0
                    converted += 1
                    break
                except Exception as e:
                    print(f"  WARN [{key}] attempt {attempt+1}: {e} -> restarting server...", flush=True)
                    stop_server(proc)
                    time.sleep(1.0)
                    proc = start_server(args.port)
            else:
                raise RuntimeError(f"Failed to synthesize {key} after 3 attempts")

            if idx <= 3 or idx % 50 == 0 or idx == len(todo):
                elapsed = time.time() - t_start
                eta_min = ((elapsed / idx) * (len(todo) - idx)) / 60.0
                print(
                    f"[{idx:4d}/{len(todo)}] {key:32s} | {len(mp3_data)/1024:5.1f} KB | {dt:.2f}s | elapsed {elapsed/60:.1f}m | ETA {eta_min:.1f}m",
                    flush=True,
                )
        print(
            f"ALL DONE: converted {converted} clips to VieNeu-TTS (base, 24kHz) in {(time.time()-t_start)/60:.1f} min.",
            flush=True,
        )
    finally:
        stop_server(proc)


if __name__ == "__main__":
    main()
