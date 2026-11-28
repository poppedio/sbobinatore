"""Trascrizione a blocchi con mlx-whisper o faster-whisper, con progresso, annullamento e ripresa."""
from __future__ import annotations

import os
import platform
from pathlib import Path
import re
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

from .audio import AudioChunk, detect_speech_regions, fixed_chunks, plan_chunks, SAMPLE_RATE

Segment = Dict
ProgressFn = Callable[[str, float, float, str], None]

FASTER_WHISPER_MODELS = ["tiny", "base", "small", "medium", "large-v3", "large-v3-turbo"]
MLX_MODELS = {
    "tiny": "mlx-community/whisper-tiny",
    "base": "mlx-community/whisper-base",
    "small": "mlx-community/whisper-small",
    "medium": "mlx-community/whisper-medium",
    "large-v3": "mlx-community/whisper-large-v3",
    "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
}
MODEL_OPTIONS = ["large-v3-turbo", "large-v3", "medium", "small", "base", "tiny"]

HALLUCINATION_PATTERNS = [
    r"sottotitol", r"amara\.org", r"www\.", r"grazie per aver guardato", r"iscriviti al canale",
    r"subtitles by", r"thanks for watching", r"trascrizione a cura", r"a cura di qtss",
]
_HALLUCINATION_RE = re.compile("|".join(HALLUCINATION_PATTERNS), flags=re.IGNORECASE)


class TranscriptionCancelled(Exception):
    pass


def is_apple_silicon_mac() -> bool:
    return platform.system() == "Darwin" and platform.machine() == "arm64"


def mlx_available() -> bool:
    if not is_apple_silicon_mac():
        return False
    try:
        import mlx_whisper  # noqa: F401
        return True
    except Exception:
        return False


def resolve_backend(backend: str) -> str:
    if backend == "auto":
        return "mlx-whisper" if mlx_available() else "faster-whisper"
    return backend


def mlx_repo_for(model_size: str) -> str:
    if model_size.startswith("mlx-community/"):
        return model_size
    return MLX_MODELS.get(model_size, MLX_MODELS["large-v3-turbo"])


def faster_model_for(model_size: str) -> str:
    if model_size in FASTER_WHISPER_MODELS:
        return model_size
    tail = model_size.split("/")[-1].replace("whisper-", "")
    return tail if tail in FASTER_WHISPER_MODELS else "large-v3-turbo"


def choose_default_model() -> str:
    return "large-v3-turbo" if is_apple_silicon_mac() else "medium"


# dimensione approssimativa del download (GB) per avvisare l'utente al primo uso
MODEL_DOWNLOAD_GB = {
    "tiny": 0.08, "base": 0.15, "small": 0.5, "medium": 1.5, "large-v3": 3.1, "large-v3-turbo": 1.6,
}

FASTER_WHISPER_REPOS = {
    "tiny": "Systran/faster-whisper-tiny", "base": "Systran/faster-whisper-base",
    "small": "Systran/faster-whisper-small", "medium": "Systran/faster-whisper-medium",
    "large-v3": "Systran/faster-whisper-large-v3", "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
}


def hf_hub_cache_dir() -> Path:
    env = os.environ.get("HF_HUB_CACHE")
    if env:
        return Path(env).expanduser()
    home = os.environ.get("HF_HOME")
    base = Path(home).expanduser() if home else Path.home() / ".cache" / "huggingface"
    return base / "hub"


def model_repo_for(model_size: str, backend: str) -> str:
    if resolve_backend(backend) == "mlx-whisper":
        return mlx_repo_for(model_size)
    return FASTER_WHISPER_REPOS.get(faster_model_for(model_size), FASTER_WHISPER_REPOS["large-v3-turbo"])


MODEL_WEIGHT_FILES = ("model.bin", "weights.safetensors", "weights.npz")


def model_cache_folder(model_size: str, backend: str = "auto") -> Path:
    repo = model_repo_for(model_size, backend)
    return hf_hub_cache_dir() / ("models--" + repo.replace("/", "--"))


def model_is_downloaded(model_size: str, backend: str = "auto") -> bool:
    """True se i pesi del modello Whisper sono già completi nella cache di Hugging Face.

    Un download interrotto lascia solo i file piccoli nello snapshot: finché mancano i pesi va ripreso.
    """
    folder = model_cache_folder(model_size, backend) / "snapshots"
    try:
        return any((snap / name).exists() for snap in folder.iterdir() if snap.is_dir() for name in MODEL_WEIGHT_FILES)
    except OSError:
        return False


# --- download del modello con avanzamento ---
def _folder_bytes(folder: Path) -> int:
    """Byte presenti su disco, compresi i file parziali. os.stat sul file: su Windows l'elenco della cartella è in ritardo."""
    total = 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            path = os.path.join(root, name)
            try:
                if not os.path.islink(path):
                    total += os.stat(path).st_size
            except OSError:
                pass
    return total


def _fmt_bytes(num_bytes: float) -> str:
    if num_bytes >= 1e9:
        return f"{num_bytes / 1e9:.1f} GB".replace(".", ",")
    return f"{num_bytes / 1e6:.0f} MB"


FASTER_WHISPER_FILES = ["config.json", "preprocessor_config.json", "model.bin", "tokenizer.json", "vocabulary.*"]


class _NullWriter:
    def write(self, _text: str) -> int:
        return 0

    def flush(self) -> None:
        pass


def _byte_bars(bars: list):
    """Classe tqdm muta che registra le proprie istanze: huggingface_hub vi riporta i byte ricevuti dalla rete."""
    from tqdm import tqdm

    class _Recorder(tqdm):
        def __init__(self, *args, **kwargs):
            kwargs.pop("name", None)
            kwargs.update(file=_NullWriter(), disable=False)
            super().__init__(*args, **kwargs)
            bars.append(self)

    return _Recorder


def _reported_bytes(bars: list) -> int:
    return int(max((getattr(bar, "n", 0) or 0 for bar in list(bars) if getattr(bar, "unit", "") == "B"), default=0))


def _fetch_model_files(model_size: str, backend: str, bars: list) -> None:
    from huggingface_hub import snapshot_download

    patterns = None if resolve_backend(backend) == "mlx-whisper" else FASTER_WHISPER_FILES
    snapshot_download(model_repo_for(model_size, backend), allow_patterns=patterns, tqdm_class=_byte_bars(bars))


def download_model_with_progress(
    model_size: str,
    backend: str,
    progress: ProgressFn,
    cancel_event: Optional[threading.Event] = None,
    poll_seconds: float = 1.0,
    stall_seconds: float = 45.0,
    fetch: Callable[[str, str, list], None] = _fetch_model_files,
) -> None:
    """Scarica il modello nella cache di Hugging Face e ne riporta l'avanzamento.

    Si prende il maggiore tra i byte che huggingface_hub dice di aver ricevuto e quelli già nella cartella
    del modello: le versioni vecchie non riportano i byte, quelle recenti scrivono su disco a grossi scatti.
    """
    folder = model_cache_folder(model_size, backend)
    total = MODEL_DOWNLOAD_GB.get(model_size, 1.6) * 1e9
    outcome: Dict[str, BaseException] = {}
    bars: list = []

    def worker() -> None:
        try:
            fetch(model_size, backend, bars)
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=worker, name="model-download", daemon=True)
    thread.start()
    samples: List[Tuple[float, int]] = []
    last_size, last_change = -1, time.time()
    while thread.is_alive():
        if cancel_event is not None and cancel_event.is_set():
            raise TranscriptionCancelled("Trascrizione annullata.")
        now, size = time.time(), max(_folder_bytes(folder), _reported_bytes(bars))
        if size != last_size:
            last_size, last_change = size, now
        samples = [item for item in samples if now - item[0] <= 15.0] + [(now, size)]
        message = f"Scarico il modello {model_size} (solo la prima volta): {_fmt_bytes(size)} di circa {_fmt_bytes(total)}"
        span = now - samples[0][0]
        speed = (size - samples[0][1]) / span if span >= 3.0 else 0.0
        if now - last_change >= stall_seconds:
            message += f" · nessun dato da {int(now - last_change)} s: controlla la connessione a internet"
        elif speed > 0:
            message += f" · {speed / 1e6:.1f} MB/s".replace(".", ",")
            remaining = (total - size) / speed
            if remaining >= 90:
                message += f", ancora circa {int(round(remaining / 60))} min"
        progress("download", min(size, total * 0.99), total, message)
        thread.join(poll_seconds)
    if "error" in outcome:
        raise outcome["error"]


# --- cache dei modelli (un caricamento per processo) ---
_MODEL_CACHE: Dict[tuple, object] = {}
_MODEL_LOCK = threading.Lock()


def get_faster_whisper_model(model_size: str, device: str, compute_type: str):
    from faster_whisper import WhisperModel

    key = (model_size, device, compute_type)
    with _MODEL_LOCK:
        model = _MODEL_CACHE.get(key)
        if model is None:
            model = WhisperModel(model_size, device=device, compute_type=compute_type)
            _MODEL_CACHE[key] = model
    return model


# --- filtro allucinazioni ---
def _norm(text: str) -> str:
    return re.sub(r"[^\wà-ÿ]+", " ", text.lower()).strip()


def is_hallucination(text: str) -> bool:
    if _HALLUCINATION_RE.search(text):
        return True
    words = _norm(text).split()
    if len(words) >= 8:
        counts: Dict[str, int] = {}
        for w in words:
            counts[w] = counts.get(w, 0) + 1
        if max(counts.values()) / len(words) > 0.5:
            return True
    return False


def filter_segments(segments: List[Segment]) -> List[Segment]:
    kept: List[Segment] = []
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text or is_hallucination(text):
            continue
        norm = _norm(text)
        if len(kept) >= 2 and _norm(kept[-1]["text"]) == norm and _norm(kept[-2]["text"]) == norm:
            continue
        kept.append({"start": float(seg["start"]), "end": float(seg["end"]), "text": text})
    return kept


# --- backend ---
def _transcribe_chunk_mlx(audio: np.ndarray, repo: str, language: Optional[str]) -> Tuple[List[Segment], Optional[str]]:
    import mlx_whisper

    result = mlx_whisper.transcribe(
        audio,
        path_or_hf_repo=repo,
        language=language,
        condition_on_previous_text=False,
        compression_ratio_threshold=2.4,
        logprob_threshold=-1.0,
        no_speech_threshold=0.6,
        word_timestamps=False,
        verbose=None,
    )
    segments = [
        {"start": float(s.get("start", 0.0)), "end": float(s.get("end", 0.0)), "text": str(s.get("text", "")).strip()}
        for s in (result.get("segments") or [])
    ]
    return segments, result.get("language")


def _transcribe_chunk_faster(model, audio: np.ndarray, language: Optional[str], vad_filter: bool) -> Tuple[List[Segment], Optional[str]]:
    iterator, info = model.transcribe(
        audio,
        language=language,
        beam_size=5,
        vad_filter=vad_filter,
        condition_on_previous_text=False,
        word_timestamps=False,
    )
    segments = [{"start": float(s.start), "end": float(s.end), "text": s.text.strip()} for s in iterator]
    return segments, getattr(info, "language", None)


def transcribe_audio(
    audio: np.ndarray,
    *,
    backend: str = "auto",
    model_size: str = "large-v3-turbo",
    language: Optional[str] = None,
    device: str = "cpu",
    compute_type: str = "int8",
    vad_filter: bool = True,
    chunk_target_seconds: float = 480.0,
    on_progress: Optional[ProgressFn] = None,
    cancel_event: Optional[threading.Event] = None,
    chunk_store=None,
    allow_cpu_fallback: bool = False,
) -> Tuple[List[Segment], Dict]:
    """Trascrive l'intero audio (float32, 16 kHz) a blocchi e restituisce segmenti con tempi assoluti."""

    def progress(stage: str, done: float, total: float, message: str) -> None:
        if on_progress:
            on_progress(stage, done, total, message)

    def check_cancel() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise TranscriptionCancelled("Trascrizione annullata.")

    started = time.time()
    duration = len(audio) / SAMPLE_RATE
    language = None if language in (None, "", "auto") else language

    progress("vad", 0, duration, "Rilevo le pause per dividere l'audio in blocchi…")
    vad_used = True
    try:
        regions = detect_speech_regions(audio) if vad_filter else [(0.0, duration)]
        chunks = plan_chunks(regions, duration, target_seconds=chunk_target_seconds, max_seconds=chunk_target_seconds * 1.5)
    except Exception:
        vad_used = False
        chunks = fixed_chunks(duration, chunk_target_seconds)
    if not chunks:
        return [], {"duration": duration, "chunks": 0, "backend": backend, "warning": "Nessun parlato rilevato."}

    speech_seconds = sum(c.duration for c in chunks)
    resolved = resolve_backend(backend)
    fallback_reason = None
    fw_model = None
    if not model_is_downloaded(model_size, resolved):
        download_model_with_progress(model_size, resolved, progress, cancel_event)
        check_cancel()
    if resolved == "faster-whisper":
        progress("load", 0, duration, f"Carico faster-whisper {faster_model_for(model_size)} ({device}/{compute_type})…")
        fw_model = get_faster_whisper_model(faster_model_for(model_size), device, compute_type)

    plan = [c.to_dict() for c in chunks]
    if chunk_store is not None:
        chunk_store.ensure_plan(plan)

    all_segments: List[Segment] = []
    detected_language = language
    done_seconds = 0.0
    chunk_times: List[float] = []

    for chunk in chunks:
        check_cancel()
        cached = chunk_store.load(chunk.index) if chunk_store is not None else None
        if cached is not None:
            all_segments.extend(cached)
            done_seconds += chunk.duration
            progress("transcribe", done_seconds, speech_seconds,
                     f"Blocco {chunk.index + 1}/{len(chunks)} ripreso dalla cache.")
            continue

        eta = ""
        if chunk_times:
            per_second = sum(chunk_times) / max(1e-6, done_seconds)
            remaining = (speech_seconds - done_seconds) * per_second
            eta = f" · stimati {int(remaining // 60)} min {int(remaining % 60)} s"
        progress("transcribe", done_seconds, speech_seconds,
                 f"Blocco {chunk.index + 1}/{len(chunks)} ({_fmt(chunk.start)}–{_fmt(chunk.end)}) con {resolved}{eta}")

        piece = chunk.slice(audio)
        t0 = time.time()
        try:
            if resolved == "mlx-whisper":
                segs, lang = _transcribe_chunk_mlx(piece, mlx_repo_for(model_size), detected_language)
            else:
                segs, lang = _transcribe_chunk_faster(fw_model, piece, detected_language, vad_filter)
        except TranscriptionCancelled:
            raise
        except Exception as exc:
            if resolved == "mlx-whisper" and allow_cpu_fallback:
                fallback_reason = f"{type(exc).__name__}: {exc}"
                resolved = "faster-whisper"
                progress("load", done_seconds, speech_seconds, "MLX ha fallito, passo a faster-whisper su CPU…")
                fw_model = get_faster_whisper_model(faster_model_for(model_size), "cpu", "int8")
                segs, lang = _transcribe_chunk_faster(fw_model, piece, detected_language, vad_filter)
            else:
                raise RuntimeError(
                    f"Errore nel blocco {chunk.index + 1} con {resolved}: {type(exc).__name__}: {exc}"
                ) from exc
        chunk_times.append(time.time() - t0)

        if detected_language is None and lang:
            detected_language = lang
        for seg in segs:
            seg["start"] = round(seg["start"] + chunk.start, 3)
            seg["end"] = round(seg["end"] + chunk.start, 3)
        segs = filter_segments(segs)
        if chunk_store is not None:
            chunk_store.save(chunk.index, segs)
        all_segments.extend(segs)
        done_seconds += chunk.duration

    all_segments = filter_segments(all_segments)
    elapsed = time.time() - started
    meta = {
        "backend": resolved,
        "model": mlx_repo_for(model_size) if resolved == "mlx-whisper" else faster_model_for(model_size),
        "language": detected_language,
        "duration": round(duration, 2),
        "speech_seconds": round(speech_seconds, 2),
        "chunks": len(chunks),
        "vad": vad_used,
        "device": "apple-silicon" if resolved == "mlx-whisper" else device,
        "compute_type": "mlx" if resolved == "mlx-whisper" else compute_type,
        "elapsed_seconds": round(elapsed, 1),
        "realtime_factor": round(duration / elapsed, 1) if elapsed > 0 else None,
        "fallback_reason": fallback_reason,
        "segments": len(all_segments),
    }
    progress("done", speech_seconds, speech_seconds, "Trascrizione completata.")
    return all_segments, meta


def _fmt(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"
