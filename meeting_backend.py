import os
import queue
import sqlite3
import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import librosa
import numpy as np
import sounddevice as sd
import soundfile as sf
import torch
from dotenv import load_dotenv
from langchain_openai import ChatOpenAI
from pyannote.audio import Inference, Model, Pipeline
from qwen_asr import Qwen3ASRModel
from silero_vad import collect_chunks, get_speech_timestamps, load_silero_vad

# 0. 핵심 설정
load_dotenv()
HF_TOKEN = os.getenv("HF_TOKEN")
if not HF_TOKEN:
    raise ValueError(".env에 HF_TOKEN이 없습니다.")

SR = 16000
ASR_MODEL_PATH = os.getenv("ASR_MODEL_PATH", "Qwen/Qwen3-ASR-1.7B")
ASR_LANGUAGE = os.getenv("ASR_LANGUAGE", "Korean")
MATCH_THRESHOLD = 0.60      # 등록 화자 매칭 기준
VAD_THRESHOLD = 0.50        # 발화 감지 기준
PAUSE_SEC = 0.7             # 침묵 분할 기준 (초)
MAX_CHUNK_SEC = 20.0        # 연속 발화 최대 길이 (초)
DB_PATH = Path(__file__).resolve().parent / "speakers.db"
DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")


# 1. 오디오 유틸 및 ASR 로더 (asr.py 코드 재사용)
def load_audio_file(path):
    try:
        wav, sr = sf.read(str(path), dtype="float32", always_2d=True)
        wav = wav.mean(axis=1)
        if sr != SR:
            dur = len(wav) / sr
            wav = np.interp(np.linspace(0, dur, max(1, int(round(dur * SR))), endpoint=False), np.arange(len(wav)) / sr, wav)
        return wav.astype(np.float32)
    except Exception:
        return librosa.load(str(path), sr=SR, mono=True)[0].astype(np.float32)

def compute_rms(wav):
    return float(np.sqrt(np.mean(wav.astype(np.float64) ** 2))) if wav.size else 0.0

def peak_normalize(wav, target=0.9):
    peak = float(np.max(np.abs(wav))) if wav.size else 0.0
    return (wav * (target / peak)).astype(np.float32) if 1e-6 <= peak < target else wav.astype(np.float32)

def _get_qwen_model():
    device = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = (torch.float16 if os.getenv("ASR_DTYPE", "bfloat16").lower() == "float16" else torch.bfloat16) if device == "cuda" else torch.float32
    return Qwen3ASRModel.from_pretrained(ASR_MODEL_PATH, dtype=dtype, device_map=device, max_inference_batch_size=1, max_new_tokens=256)


# 2. 모델 로딩
print(f"[INFO] device={DEVICE} / 모델 로딩 중...")
embedder = Inference(Model.from_pretrained("pyannote/embedding", token=HF_TOKEN).to(DEVICE), window="whole")
diarization = Pipeline.from_pretrained("pyannote/speaker-diarization-community-1", token=HF_TOKEN).to(DEVICE)
asr_model = _get_qwen_model()
vad_model = load_silero_vad()
LOCK = threading.RLock()
print("[INFO] 모델 로딩 완료")


# 3. 화자 등록 및 관리 (db.py SQLite 패턴 재사용 -> speakers.db CRUD)
def get_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with get_connection() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS speakers ("
            "name TEXT PRIMARY KEY, embedding BLOB NOT NULL, updated_at TEXT NOT NULL)"
        )

def load_speakers():
    with get_connection() as conn:
        rows = conn.execute("SELECT name, embedding FROM speakers ORDER BY name").fetchall()
    return {r["name"]: np.frombuffer(r["embedding"], dtype=np.float32).copy() for r in rows}

init_db()
registered = load_speakers()

def embedding_of(wave):
    wave = np.asarray(wave, np.float32).reshape(-1)
    if len(wave) < SR:
        raise ValueError("최소 1초 이상의 발화가 필요합니다.")
    with LOCK, torch.inference_mode():
        vec = np.asarray(embedder({"waveform": torch.from_numpy(wave).unsqueeze(0), "sample_rate": SR})).reshape(-1)
    norm = np.linalg.norm(vec)
    if norm < 1e-10:
        raise ValueError("화자 특징을 추출하지 못했습니다.")
    return (vec / norm).astype(np.float32)

def _file_to_vec(path):
    if not path:
        raise ValueError("음성을 녹음하거나 업로드하세요.")
    wav = torch.from_numpy(load_audio_file(path))
    with LOCK:
        ts = get_speech_timestamps(wav, vad_model, sampling_rate=SR, threshold=VAD_THRESHOLD)
    speech = collect_chunks(ts, wav).numpy() if ts else np.array([], np.float32)
    if len(speech) < SR:
        raise ValueError("유효 발화가 1초 미만입니다. 5초 이상 말해 주세요.")
    return embedding_of(peak_normalize(speech) if compute_rms(speech) >= 0.003 else speech), len(speech) / SR

def enroll_speaker(name, path):
    name = (name or "").strip()
    if not name or name in registered:
        raise ValueError("이름이 비어 있거나 이미 등록된 화자입니다.")
    vec, sec = _file_to_vec(path)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with get_connection() as conn:
        conn.execute("INSERT INTO speakers (name, embedding, updated_at) VALUES (?, ?, ?)", (name, vec.tobytes(), now))
    registered[name] = vec
    return name, sec

def update_speaker(name, new_name=None, path=None):
    if name not in registered:
        raise ValueError("수정할 화자를 선택하세요.")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if path:
        vec, sec = _file_to_vec(path)
        with get_connection() as conn:
            conn.execute("UPDATE speakers SET embedding = ?, updated_at = ? WHERE name = ?", (vec.tobytes(), now, name))
        registered[name] = vec
        return name, sec
    target = (new_name or "").strip()
    if not target or (target != name and target in registered):
        raise ValueError(f"사용할 수 없는 이름입니다: {target}")
    with get_connection() as conn:
        conn.execute("UPDATE speakers SET name = ?, updated_at = ? WHERE name = ?", (target, now, name))
    registered[target] = registered.pop(name)
    return target, 0.0

def delete_speaker(name):
    if name not in registered:
        raise ValueError("삭제할 화자를 선택하세요.")
    with get_connection() as conn:
        conn.execute("DELETE FROM speakers WHERE name = ?", (name,))
    del registered[name]


# 4. 화자 분리 -> 식별 -> ASR -> 전사 기록
meeting_logs, unknown_refs, meeting_base = [], [], None

def fmt_time(sec):
    if meeting_base:
        return f"{meeting_base + timedelta(seconds=sec):%H:%M:%S}"
    s = int(sec)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"

def get_transcript():
    return "\n".join(f"[{fmt_time(r['start'])} ~ {fmt_time(r['end'])}] {r['speaker']}: {r['text']}" for r in meeting_logs)

def match_speaker(vec):
    scores = {n: float(np.dot(ref, vec)) for n, ref in registered.items()}
    if scores and max(scores.values()) >= MATCH_THRESHOLD:
        return max(scores, key=scores.get)
    u = [float(np.dot(r, vec)) for r in unknown_refs]
    if u and max(u) >= 0.55:
        return f"미등록{int(np.argmax(u)) + 1}"
    unknown_refs.append(vec)
    return f"미등록{len(unknown_refs)}"

def dedup_overlap(prev, curr):
    p, c = prev.rstrip(" .?!,"), curr.lstrip(" .?!,")
    for n in range(min(len(p), len(c), 30), 1, -1):
        if p.endswith(c[:n]):
            return c[n:].lstrip(" .?!,")
    return curr

def process_chunk(audio, offset, has_overlap=False):
    audio = np.asarray(audio, np.float32)
    whole = [{"start": 0.0, "end": len(audio) / SR, "label": "SPEAKER_00"}]

    # (1) 화자 분리 (2초 미만 짧은 청크는 추론 생략)
    turns = whole
    if len(audio) / SR >= 2.0:
        with LOCK:
            out = diarization({"waveform": torch.from_numpy(audio).unsqueeze(0), "sample_rate": SR})
        tracks = list(out.exclusive_speaker_diarization.itertracks(yield_label=True)) or list(out.speaker_diarization.itertracks(yield_label=True))
        turns = []
        for seg, _, spk in tracks:
            label = str(spk)
            if turns and (seg.end - seg.start < 0.3 or (turns[-1]["label"] == label and seg.start - turns[-1]["end"] <= 0.4)):
                turns[-1]["end"] = max(turns[-1]["end"], float(seg.end))
            else:
                turns.append({"start": float(seg.start), "end": float(seg.end), "label": label})
        turns = turns or whole

    # (2) 화자 식별
    clips, names = {}, {}
    for t in turns:
        a, b = max(0, int(t["start"] * SR)), min(len(audio), int(t["end"] * SR))
        if b > a:
            clips.setdefault(t["label"], []).append(audio[a:b])
    for label, parts in clips.items():
        speech = np.concatenate(parts)
        if int(0.3 * SR) <= len(speech) < SR:
            speech = np.tile(speech, int(np.ceil(SR / len(speech))))
        try:
            names[label] = match_speaker(embedding_of(speech))
        except ValueError:
            names[label] = "미등록"

    # (3) 화자별 ASR 전사 (+0.12초 패딩, 정규화, 오버랩 중복 제거)
    for idx, t in enumerate(turns):
        left = turns[idx - 1]["end"] if idx > 0 else 0.0
        right = turns[idx + 1]["start"] if idx + 1 < len(turns) else len(audio) / SR
        clip = audio[int(min(t["start"], max(left, t["start"] - 0.12, 0.0)) * SR):int(max(t["end"], min(right, t["end"] + 0.12)) * SR)]
        if len(clip) < int(0.2 * SR):
            continue
        if compute_rms(clip) >= 0.005:
            clip = peak_normalize(clip)
        with LOCK:
            res = asr_model.transcribe(audio=(clip, SR), language=ASR_LANGUAGE)
        text = res[0].text.strip() if res else ""
        spk = names.get(t["label"], "미등록")
        if text and has_overlap and idx == 0 and meeting_logs and meeting_logs[-1]["speaker"] == spk:
            text = dedup_overlap(meeting_logs[-1]["text"], text)
        if text:
            row = {"speaker": spk, "start": offset + t["start"], "end": offset + t["end"], "text": text}
            meeting_logs.append(row)
            print(f"[{fmt_time(row['start'])} ~ {fmt_time(row['end'])}] {spk}: {text}")


# 5. 실시간 마이크 (Silero VAD 동적 분할 + 백그라운드 처리)
class LiveMeeting:
    FRAME = 512
    FSEC = FRAME / SR

    def __init__(self):
        self._vad = self._stream = self._worker = None
        self._ready, self._pre = queue.Queue(), deque(maxlen=10)
        self.running, self.error, self._clock, self._frames = False, "", 0, []
        self._reset()

    def _reset(self, overlap=False):
        self._frames = self._frames[-16:] if overlap else []
        self._speaking = self._overlap = overlap
        self._voiced = self._silent = 0
        if not overlap:
            self._pre.clear()

    def _push(self, frames):
        if self._voiced * self.FSEC >= 0.4:
            self._ready.put((np.concatenate(frames), (self._clock - len(self._frames)) * self.FSEC, self._overlap))

    def _on_audio(self, indata, frames, time_info, status):
        blk = indata[:, 0].copy()
        if len(blk) != self.FRAME:
            return
        self._clock += 1
        with torch.no_grad():
            prob = float(self._vad(torch.from_numpy(blk), SR).item())
        if not self._speaking:
            if prob >= VAD_THRESHOLD:
                self._speaking, self._voiced, self._frames = True, 1, list(self._pre) + [blk]
                self._pre.clear()
            else:
                self._pre.append(blk)
            return
        self._frames.append(blk)
        self._voiced, self._silent = (self._voiced + 1, 0) if prob >= max(0.2, VAD_THRESHOLD - 0.15) else (self._voiced, self._silent + 1)
        dur, sil = len(self._frames) * self.FSEC, self._silent * self.FSEC
        hard = dur >= MAX_CHUNK_SEC
        if not (sil >= PAUSE_SEC or (dur >= 12.0 and sil >= 0.25) or hard):
            return
        trim = 0 if hard else max(0, self._silent - 5)
        self._push(self._frames[:-trim] if 0 < trim < len(self._frames) else self._frames)
        self._reset(overlap=hard)

    def _loop(self):
        while self.running or not self._ready.empty():
            try:
                process_chunk(*self._ready.get(timeout=0.2))
            except queue.Empty:
                continue
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"

    def start(self):
        global meeting_base
        if self.running or not registered:
            return "[알림] 이미 진행 중이거나 등록된 화자가 없습니다."
        self._vad = self._vad or load_silero_vad()
        self._vad.reset_states()
        self._clock, self.error = 0, ""
        self._reset()
        while not self._ready.empty():
            self._ready.get_nowait()
        meeting_logs.clear()
        unknown_refs.clear()
        meeting_base = datetime.now()
        self._stream = sd.InputStream(samplerate=SR, channels=1, dtype="float32", blocksize=self.FRAME, callback=self._on_audio)
        self._stream.start()
        self.running = True
        self._worker = threading.Thread(target=self._loop, daemon=True)
        self._worker.start()
        return "[녹음 중] 회의 녹음을 시작했습니다."

    def stop(self):
        if not self.running:
            return "[대기] 진행 중인 회의가 없습니다."
        self._stream.stop()
        self._stream.close()
        self._stream = None
        if self._speaking and self._frames:
            self._push(self._frames)
        self._reset()
        self.running = False
        self._worker.join()
        return "[종료] 회의를 종료했습니다."

    def status(self):
        if not self.running:
            return "[대기] 녹음 대기 중"
        return f"[녹음 중] 대기 {self._ready.qsize()}건 | 발화 {len(meeting_logs)}건" + (f" | [오류] {self.error}" if self.error else "")

LIVE = LiveMeeting()


# 6. 파일 회의록 및 LLM 요약
def run_file(path):
    global meeting_base
    if LIVE.running or not path:
        yield "", "[알림] 실시간 회의를 종료하고 오디오 파일을 업로드하세요."
        return
    wav = load_audio_file(path)
    meeting_logs.clear()
    unknown_refs.clear()
    meeting_base = None
    with LOCK:
        segs = get_speech_timestamps(
            torch.from_numpy(wav), vad_model, sampling_rate=SR, threshold=VAD_THRESHOLD,
            min_silence_duration_ms=int(PAUSE_SEC * 1000), speech_pad_ms=150, max_speech_duration_s=MAX_CHUNK_SEC,
        )
    sp, tot = sum(s["end"] - s["start"] for s in segs) / SR, len(wav) / SR
    head = f"전체 {tot:.1f}초 중 발화 {sp:.1f}초만 추론 (비음성 {tot - sp:.1f}초 생략)"
    for i, s in enumerate(segs, 1):
        process_chunk(wav[s["start"]:s["end"]], s["start"] / SR)
        yield get_transcript(), f"{head} | 진행 {i}/{len(segs)}"
    yield get_transcript(), f"{head} | [완료] 발화 {len(meeting_logs)}건"

def make_minutes():
    if not meeting_logs or not os.getenv("OPENAI_API_KEY"):
        return "기록된 발화가 없거나 OPENAI_API_KEY가 없습니다."
    prompt = (
        "아래 회의 전사록에서 단순 의견과 최종 합의를 엄격히 구분해 Markdown으로 정리하세요. "
        "전사록에 없는 내용은 만들지 말고, 결정이 없으면 '확정된 결정 사항 없음'이라고 쓰세요.\n"
        "형식: ## 1. 회의 전체 요약 / ## 2. 주요 논의 / ## 3. 최종 결정 사항 / ## 4. 후속 조치\n\n"
        f"{get_transcript()}"
    )
    return ChatOpenAI(model=os.getenv("OPENAI_MODEL") or "gpt-4o-mini", temperature=0).invoke(prompt).content
