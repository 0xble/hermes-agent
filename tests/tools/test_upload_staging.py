"""Keep the requested destination or stage the upload under the system temp directory."""
import tempfile

from pathlib import Path
from types import SimpleNamespace
import os
import shutil

import pytest

import gateway.platforms.base as platform_base
import plugins.platforms.telegram.telegram_media_flood as media_flood
import terminal_backends.file_sync as file_sync
import speech.transcription.audio as transcription_audio
import speech.transcription.chunking as transcription_chunking
from hermes_constants import get_hermes_dir

@pytest.fixture
def stage(tmp_path, monkeypatch):
    folder = tmp_path / "stage"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def _write_ffmpeg_output(command, **_kwargs):
    Path(command[-1]).write_bytes(b"encoded")
    return SimpleNamespace(returncode=0, stderr=b"")


# --- Telegram deferred-upload copy -------------------------------------------------

def test_telegram_deferred_copy_uses_temp_directory(stage, tmp_path):
    source = tmp_path / "voice.ogg"
    source.write_bytes(b"voice")
    kept = media_flood._keep_private_copy(str(source))
    assert kept and Path(kept).is_relative_to(stage) and Path(kept).read_bytes() == b"voice"
    shutil.rmtree(os.path.dirname(kept))


# --- Ogg/Opus transcode default output -----------------------------------------------

@pytest.fixture
def fake_ffmpeg(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(platform_base.subprocess, "run", _write_ffmpeg_output)


def test_transcode_default_output_uses_temp_directory(stage, fake_ffmpeg, tmp_path):
    source = tmp_path / "voice.wav"
    source.write_bytes(b"wav")
    output = platform_base.transcode_to_ogg_opus(str(source))
    assert output and Path(output).is_relative_to(stage)
    os.unlink(output)


def test_transcode_explicit_output_path_is_unchanged(fake_ffmpeg, tmp_path):
    """tts_tool_delivery passes output_path; the resolver must not redirect it."""
    source = tmp_path / "voice.mp3"
    source.write_bytes(b"mp3")
    target = tmp_path / "hermes_voice" / "reply.ogg"
    target.parent.mkdir(parents=True)
    assert platform_base.transcode_to_ogg_opus(str(source), output_path=str(target)) == str(target)


# --- Cloud STT silence trim ----------------------------------------------------------

@pytest.fixture
def fake_trim(monkeypatch):
    monkeypatch.setattr(transcription_audio, "_find_ffmpeg_binary", lambda: "ffmpeg")
    monkeypatch.setattr(transcription_audio, "_probe_audio_duration",
                        lambda path: 20.0 if path.endswith("-trimmed.m4a") else 60.0)
    monkeypatch.setattr(transcription_audio, "_run_ffmpeg_stt_encode",
                        lambda _ffmpeg, _input, output, **_kwargs: Path(output).write_bytes(b"encoded"))


def test_cloud_stt_trim_uses_temp_directory(stage, fake_trim, tmp_path):
    source = tmp_path / "voice.wav"
    source.write_bytes(b"wav")
    trimmed = transcription_audio._trim_silence_for_cloud_stt(str(source), {})
    assert trimmed and Path(trimmed).is_relative_to(stage)
    shutil.rmtree(os.path.dirname(trimmed))


# --- Oversized cloud STT split -------------------------------------------------------

@pytest.fixture
def fake_split(monkeypatch):
    monkeypatch.setattr(transcription_chunking, "_find_ffmpeg_binary", lambda: "ffmpeg")
    monkeypatch.setattr(transcription_chunking, "_probe_audio_duration", lambda _path: 20.0)
    monkeypatch.setattr(transcription_chunking, "_silence_midpoints", lambda _ffmpeg, _path: [])

    def transcode(_path, work_dir):
        compact = Path(work_dir) / "compact.m4a"
        compact.write_bytes(b"compact")
        return str(compact), None

    def split(_ffmpeg, _path, work_dir, _cuts):
        part = Path(work_dir) / "part000.m4a"
        part.write_bytes(b"part")
        return [str(part)]

    monkeypatch.setattr(transcription_chunking, "_transcode_audio_for_stt", transcode)
    monkeypatch.setattr(transcription_chunking, "_split", split)


def _run_oversized(tmp_path):
    source = tmp_path / "voice.wav"
    source.write_bytes(b"source")
    uploads: list[str] = []

    def dispatch(path):
        uploads.append(path)
        return {"success": True, "transcript": "hello from the segment"}

    return transcription_chunking.transcribe_oversized(str(source), (1, None), dispatch), uploads


def test_oversized_stt_uses_temp_directory(stage, fake_split, tmp_path):
    result, uploads = _run_oversized(tmp_path)
    assert result["success"] is True
    assert uploads and all(Path(path).is_relative_to(stage) for path in uploads)


def test_sync_keeps_ordinary_cache_files():
    public_cache = get_hermes_dir("cache/documents", "document_cache")
    public_cache.mkdir(parents=True, exist_ok=True)
    public_file = public_cache / "public.pdf"
    public_file.write_bytes(b"public")
    files = file_sync.iter_sync_files()
    assert file_sync.SyncEntry(str(public_file), "/root/.hermes/cache/documents/public.pdf") in files
