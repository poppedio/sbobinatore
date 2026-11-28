from transcriptor.transcribe import faster_model_for, filter_segments, is_hallucination, mlx_repo_for


def test_hallucination_filter():
    assert is_hallucination("Sottotitoli creati dalla comunità Amara.org")
    assert is_hallucination("si si si si si si si si si si")
    assert not is_hallucination("La derivata di una funzione misura la pendenza della tangente.")


def test_filter_segments_drops_triple_repeats_and_empty():
    segs = [
        {"start": 0, "end": 1, "text": "ciao"},
        {"start": 1, "end": 2, "text": "ciao"},
        {"start": 2, "end": 3, "text": "ciao"},
        {"start": 3, "end": 4, "text": "  "},
        {"start": 4, "end": 5, "text": "fine"},
    ]
    out = filter_segments(segs)
    assert [s["text"] for s in out] == ["ciao", "ciao", "fine"]


def test_model_name_mapping():
    assert mlx_repo_for("large-v3-turbo") == "mlx-community/whisper-large-v3-turbo"
    assert mlx_repo_for("mlx-community/whisper-small") == "mlx-community/whisper-small"
    assert faster_model_for("mlx-community/whisper-large-v3") == "large-v3"
    assert faster_model_for("medium") == "medium"


def test_model_is_downloaded_uses_hf_cache(tmp_path, monkeypatch):
    from transcriptor.transcribe import model_is_downloaded, model_repo_for

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    assert model_is_downloaded("medium", "faster-whisper") is False
    repo = model_repo_for("medium", "faster-whisper")
    snap = tmp_path / ("models--" + repo.replace("/", "--")) / "snapshots" / "abc"
    snap.mkdir(parents=True)
    assert model_is_downloaded("medium", "faster-whisper") is False  # snapshot vuoto
    (snap / "model.bin").write_bytes(b"x")
    assert model_is_downloaded("medium", "faster-whisper") is True


def test_model_is_downloaded_false_while_weights_are_missing(tmp_path, monkeypatch):
    from transcriptor.transcribe import model_cache_folder, model_is_downloaded

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    snap = model_cache_folder("medium", "faster-whisper") / "snapshots" / "abc"
    snap.mkdir(parents=True)
    (snap / "config.json").write_text("{}")  # download interrotto: solo i file piccoli
    assert model_is_downloaded("medium", "faster-whisper") is False


def test_download_model_with_progress_reports_bytes_on_disk(tmp_path, monkeypatch):
    import time

    from transcriptor.transcribe import download_model_with_progress, model_cache_folder

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    blobs = model_cache_folder("tiny", "faster-whisper") / "blobs"

    def fetch(model_size, backend, bars):
        blobs.mkdir(parents=True)
        with open(blobs / "abc.incomplete", "wb") as handle:
            for _ in range(4):
                handle.write(b"x" * 10_000_000)
                handle.flush()
                time.sleep(0.05)

    calls = []
    download_model_with_progress("tiny", "faster-whisper", lambda *a: calls.append(a), poll_seconds=0.02, fetch=fetch)
    assert {c[0] for c in calls} == {"download"}
    done = [c[1] for c in calls]
    assert done == sorted(done) and done[-1] > done[0]
    assert all(c[1] < c[2] for c in calls)  # mai 100% finché il download non è finito
    assert "Scarico il modello tiny" in calls[-1][3] and "MB di circa 80 MB" in calls[-1][3]


def test_download_model_with_progress_propagates_errors_and_cancel(tmp_path, monkeypatch):
    import threading
    import time

    import pytest

    from transcriptor.transcribe import TranscriptionCancelled, download_model_with_progress

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))

    def failing(model_size, backend, bars):
        raise ConnectionError("huggingface.co irraggiungibile")

    with pytest.raises(ConnectionError):
        download_model_with_progress("tiny", "faster-whisper", lambda *a: None, poll_seconds=0.02, fetch=failing)

    cancel = threading.Event()
    cancel.set()
    with pytest.raises(TranscriptionCancelled):
        download_model_with_progress("tiny", "faster-whisper", lambda *a: None, cancel_event=cancel,
                                     poll_seconds=0.02, fetch=lambda m, b, bars: time.sleep(0.3))


def test_download_progress_keeps_one_log_line():
    from transcriptor.jobs import Job

    job = Job("transcribe", "k")
    job.set_progress("vad", 0, 1, "Rilevo le pause…")
    for mb in (10, 20, 30):
        job.set_progress("download", mb, 100, f"Scarico il modello: {mb} MB")
    job.set_progress("load", 0, 1, "Carico il modello…")
    assert job.log == ["Rilevo le pause…", "Scarico il modello: 30 MB", "Carico il modello…"]


def test_download_progress_uses_bytes_reported_by_the_library(tmp_path, monkeypatch):
    import time

    from transcriptor.transcribe import _byte_bars, download_model_with_progress

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))

    def fetch(model_size, backend, bars):
        cls = _byte_bars(bars)
        files = cls(total=5, desc="Fetching 5 files")  # barra dei file: non conta come byte
        transfer = cls(total=0, unit="B", desc="Downloading bytes")
        for _ in range(4):
            transfer.update(5_000_000)
            files.update(1)
            time.sleep(0.05)

    calls = []
    download_model_with_progress("tiny", "faster-whisper", lambda *a: calls.append(a), poll_seconds=0.02, fetch=fetch)
    assert max(c[1] for c in calls) >= 5_000_000  # niente su disco: l'avanzamento viene dalla libreria
    assert all(c[1] != 4 for c in calls)
