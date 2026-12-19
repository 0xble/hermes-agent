"""Telegram uses the system temp directory for staged media."""

import asyncio
import os
import tempfile
from pathlib import Path

import pytest

from gateway.config import Platform
from gateway.platforms.base import SendResult
from plugins.platforms.telegram import telegram_audio_meta
from plugins.platforms.telegram.adapter import TelegramAdapter

@pytest.fixture
def public_tmp(tmp_path, monkeypatch):
    path = tmp_path / "public-temp"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


def _under(path, root: Path) -> bool:
    return Path(path).resolve().is_relative_to(root.resolve())


# --- Oversize copy-block document -------------------------------------------------------

@pytest.fixture
def copy_adapter():
    adapter = object.__new__(TelegramAdapter)
    seen = {}
    adapter.platform = Platform.TELEGRAM
    adapter._text_send_refusal = lambda: None
    adapter._send_flood_cooldown_remaining = lambda chat_id: None
    adapter._chat_outbound_slot_remaining = lambda chat_id: 0
    adapter._hold_chat_outbound_slot = lambda chat_id: None
    adapter._telegram_error_types = lambda: ()

    async def send_local_file(label, path, *_args, **_kwargs):
        seen["path"] = path
        seen["body"] = Path(path).read_text(encoding="utf-8")
        return SendResult(success=True, message_id="1")

    adapter._send_local_file = send_local_file
    return adapter, seen


def _send_copy(adapter):
    body = "x" * (TelegramAdapter.MAX_MESSAGE_LENGTH + 10)
    return asyncio.run(adapter._send_text_locked("c1", body, None, {"copy_block": True}))


def test_copy_block_document_uses_temp_directory(copy_adapter, public_tmp):
    adapter, seen = copy_adapter
    assert _send_copy(adapter).success
    assert _under(seen["path"], public_tmp)


# --- Large-image JPEG copy -----------------------------------------------------------------

@pytest.fixture
def big_png(tmp_path):
    PIL = pytest.importorskip("PIL.Image")
    path = tmp_path / "generated.png"
    # Random noise does not compress, so the file exceeds the 1 MB compression threshold.
    PIL.frombytes("RGB", (900, 900), os.urandom(900 * 900 * 3)).save(path, "PNG")
    assert path.stat().st_size > TelegramAdapter._IMG_COMPRESS_THRESHOLD_BYTES
    return str(path)


def _compress(path):
    adapter = object.__new__(TelegramAdapter)
    adapter.platform = Platform.TELEGRAM  # ``name`` (used in log lines) derives from it
    return adapter._compress_image_to_jpeg(path)


def test_image_compression_uses_temp_directory(big_png, public_tmp):
    compressed = _compress(big_png)
    assert compressed and _under(compressed, public_tmp)


# --- Audio cover / video thumbnail -------------------------------------------------------------

@pytest.fixture
def fake_thumbnail(monkeypatch):
    import subprocess
    from types import SimpleNamespace

    def run(command, **_kwargs):
        Path(command[-1]).write_bytes(b"jpeg")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(telegram_audio_meta.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(telegram_audio_meta.subprocess, "run", run)
    assert subprocess  # keep the real module importable for the patched attribute


def test_thumbnail_uses_temp_directory(fake_thumbnail, public_tmp):
    thumb = telegram_audio_meta.fit_thumbnail_jpeg("clip.mp4", seek=1)
    assert thumb and _under(thumb, public_tmp)
