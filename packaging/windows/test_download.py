"""Prova del pacchetto: il download del modello riporta l'avanzamento e il modello risulta poi presente.

Va lanciato dalla cartella dell'app con il Python incluso; scarica il modello tiny (circa 80 MB) in una cartella temporanea.
"""
import os
import sys
import tempfile

sys.path.insert(0, os.getcwd())
os.environ["HF_HUB_CACHE"] = tempfile.mkdtemp(prefix="sbobinatore-hf-")

from transcriptor.transcribe import download_model_with_progress, model_is_downloaded  # noqa: E402

seen = []


def progress(stage, done, total, message):
    if not seen or done != seen[-1]:
        seen.append(done)
        print(message, flush=True)


assert not model_is_downloaded("tiny", "faster-whisper")
download_model_with_progress("tiny", "faster-whisper", progress, poll_seconds=0.1)
assert model_is_downloaded("tiny", "faster-whisper"), "modello non trovato dopo il download"
assert max(seen) > 0, "nessun avanzamento riportato durante il download"
print(f"download ok, {len(seen)} aggiornamenti")
