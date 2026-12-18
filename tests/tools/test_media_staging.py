"""Exercise temporary audio, image, document and screenshot staging with real filesystem writes."""
import asyncio
import base64
import json
import shutil
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import speech.transcription.audio as transcription_audio
import speech.transcription.cloud as transcription_cloud
import speech.transcription.command as transcription_command
import speech.transcription.local as transcription_local
import speech.transcription.transcriber as transcription_tools
import speech.command_provider as tts_command_provider
import speech.synthesis.delivery as tts_tool_delivery
import speech.synthesis.speaker as tts_tool_speaker
@pytest.fixture
def public_tmp(tmp_path, monkeypatch):
    """The OS temp directory, redirected so leaks into it can be listed."""
    path = tmp_path / "public-temp"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


def _under(path, root):
    return Path(path).resolve().is_relative_to(root.resolve())


# --- Local command STT ---------------------------------------------------------------

@pytest.fixture
def local_stt(monkeypatch):
    monkeypatch.setenv(transcription_local.LOCAL_STT_COMMAND_ENV, "stt {input_path} {output_dir}")
    seen = {}

    def fake_run(argv, **_kwargs):
        seen["output_dir"] = argv[2]
        (Path(argv[2]) / "out.txt").write_text("private transcript")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(transcription_local, "_run_quiet", fake_run)
    return seen


def test_local_command_stt_uses_temp_directory(local_stt, public_tmp, tmp_path):
    source = tmp_path / "voice.wav"
    source.write_bytes(b"wav")
    result = transcription_local._transcribe_local_command(str(source), "base")
    assert result["success"] and _under(local_stt["output_dir"], public_tmp)


# --- Command STT / command TTS (disposable_path_for_current_session used to return None) ----

@pytest.fixture
def command_stt(monkeypatch):
    seen = {}

    def fake_run(command, _timeout, **_kwargs):
        import shlex
        output = Path(shlex.split(command)[1])
        seen["dir"] = str(output.parent)
        output.write_text("private transcript")
        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setattr(transcription_command, "_run_command_stt", fake_run)
    return seen


def _command_stt(tmp_path):
    source = tmp_path / "voice.wav"
    source.write_bytes(b"wav")
    return transcription_command._transcribe_command_stt(
        str(source), "cmd", {"command": "stt {output_path}"}, {})


def test_command_stt_uses_temp_directory(command_stt, public_tmp, tmp_path):
    assert _command_stt(tmp_path)["success"]
    assert _under(command_stt["dir"], public_tmp)


@pytest.fixture
def command_tts(monkeypatch):
    seen = {}

    def fake_run(command, _timeout, **_kwargs):
        import shlex
        input_path, output_path = shlex.split(command)[1:3]
        seen["dir"] = str(Path(input_path).parent)
        Path(output_path).write_bytes(b"audio")

    monkeypatch.setattr(tts_command_provider, "run_command_provider", fake_run)
    return seen


def _command_tts(tmp_path):
    return tts_command_provider._generate_command_tts(
        "secret words", str(tmp_path / "out" / "reply.mp3"), "cmd",
        {"command": "tts {input_path} {output_path}"}, {})


def test_command_tts_uses_temp_directory(command_tts, public_tmp, tmp_path):
    _command_tts(tmp_path)
    assert _under(command_tts["dir"], public_tmp)


# --- Cloud STT container retry -------------------------------------------------------

@pytest.fixture
def cloud_retry(monkeypatch):
    import httpx
    from openai import APIStatusError

    seen = {}
    request = httpx.Request("POST", "https://stt.example/v1/audio/transcriptions")
    rejection = APIStatusError("unsupported container", response=httpx.Response(400, request=request), body=None)

    def create(file, **_kwargs):
        if "dir" not in seen:
            seen["first"] = True
            raise rejection
        return "hello"

    client = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)))

    def fake_transcode(path, work_dir):
        seen["dir"] = work_dir
        out = Path(work_dir) / "retry.m4a"
        out.write_bytes(b"m4a")
        return str(out), None

    monkeypatch.setattr(transcription_tools, "_HAS_OPENAI", True)
    monkeypatch.setattr(transcription_cloud, "_transcode_audio_for_stt", fake_transcode)
    monkeypatch.setattr(transcription_cloud, "_with_openai_client",
                        lambda _key, _url, _path, _label, body: body(client))
    return seen


def _cloud(tmp_path):
    source = tmp_path / "voice.ogg"
    source.write_bytes(b"ogg")
    return transcription_cloud._transcribe_openai(
        str(source), "gpt-4o-transcribe", api_key="k", base_url="https://stt.example/v1",
        provider_label="deepinfra", language="en")


def test_cloud_retry_uses_temp_directory(cloud_retry, public_tmp, tmp_path):
    assert _cloud(tmp_path)["success"]
    assert _under(cloud_retry["dir"], public_tmp)


# --- CAF conversion for a remote provider -----------------------------------------------

@pytest.fixture
def caf_stt(monkeypatch):
    seen = {}

    def fake_convert(path, work_dir):
        seen["dir"] = work_dir
        out = Path(work_dir) / "voice.wav"
        out.write_bytes(b"wav")
        return str(out)

    monkeypatch.setattr(transcription_tools, "_load_stt_config", lambda: {})
    monkeypatch.setattr(transcription_tools, "is_stt_enabled", lambda _cfg=None: True)
    monkeypatch.setattr(transcription_tools, "_get_provider", lambda _cfg: "mistral")
    monkeypatch.setattr(transcription_tools, "_is_local_stt_provider", lambda *_a: False)
    monkeypatch.setattr(transcription_tools, "_convert_caf_to_wav", fake_convert)
    monkeypatch.setattr(transcription_tools, "_trim_silence_for_cloud_stt", lambda *_a: None)
    monkeypatch.setattr(transcription_tools, "_dispatch_stt_provider", lambda *_a: {"success": True})
    return seen


def _caf(tmp_path):
    source = tmp_path / "voice.caf"
    source.write_bytes(b"caf")
    return transcription_tools._transcribe_prepared_audio(str(source))


def test_caf_conversion_uses_temp_directory(caf_stt, public_tmp, tmp_path):
    assert _caf(tmp_path)["success"]
    assert _under(caf_stt["dir"], public_tmp)


# --- SILK conversion ---------------------------------------------------------------------

@pytest.fixture
def silk(monkeypatch):
    seen = {}

    def silk_to_wav(_source, target):
        seen["dir"] = str(Path(target).parent)
        Path(target).write_bytes(b"wav")

    monkeypatch.setitem(sys.modules, "pilk", SimpleNamespace(silk_to_wav=silk_to_wav))
    monkeypatch.setattr(transcription_tools, "_HAS_PILK", True)
    return seen


def _silk(tmp_path):
    source = tmp_path / "voice.silk"
    source.write_bytes(b"silk")
    return transcription_audio._prepare_audio_for_transcription(str(source))


def test_silk_conversion_uses_temp_directory(silk, public_tmp, tmp_path):
    converted, cleanup, error = _silk(tmp_path)
    assert error is None and _under(converted, public_tmp)
    shutil.rmtree(cleanup)


# --- TTS WAV staging and the local speaker --------------------------------------------------

@pytest.fixture
def wav_stage(monkeypatch):
    seen = {}

    def fake_ffmpeg(_ffmpeg, args, **_kwargs):
        seen["wav"] = args[1]
        Path(args[-1]).write_bytes(b"encoded")
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(tts_tool_delivery.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(tts_tool_delivery, "_ffmpeg_run", fake_ffmpeg)
    return seen


def test_tts_wav_staging_uses_temp_directory(wav_stage, public_tmp, tmp_path):
    tts_tool_delivery._write_wav_bytes_as(b"RIFF", str(tmp_path / "reply.mp3"))
    assert _under(wav_stage["wav"], public_tmp)


@pytest.fixture
def speaker(monkeypatch):
    seen = {}

    def play(path):
        seen["played"] = path

    def fake_tts(*, text, output_path):
        seen["requested"] = output_path
        return json.dumps({"success": True, "file_path": output_path})

    monkeypatch.setattr("speech.voice.mode.play_audio_file", play)
    monkeypatch.setattr(tts_tool_speaker, "_origin", lambda: SimpleNamespace(text_to_speech_tool=fake_tts))
    return seen


def _speak():
    tts_tool_speaker._play_via_tempfile([b"\x00\x00" * 8], threading.Event())
    pipeline = object.__new__(tts_tool_speaker._SyncSentencePipeline)
    pipeline._stop = threading.Event()
    return pipeline._synthesize_to_tmp("secret words")


def test_speaker_uses_temp_directory(speaker, public_tmp):
    _speak()
    assert _under(speaker["requested"], public_tmp)


# --- Document extraction / image download / data-URL staging ---------------------------------

def test_document_copy_uses_temp_directory(public_tmp):
    from tools.builtin.files.extract import _temp_copy
    with _temp_copy(b"{}", ".json") as path:
        assert _under(path, public_tmp)


@pytest.fixture
def image_download(monkeypatch):
    seen = {}

    async def fake_download(_url, destination):
        seen["path"] = str(destination)
        Path(destination).write_bytes(b"image")
        return destination

    monkeypatch.setattr("tools.vision_tools._download_image", fake_download)
    return seen


def test_image_download_uses_temp_directory(image_download, public_tmp):
    from tools.image_source import _download_to_bytes
    asyncio.run(_download_to_bytes("https://example.test/a.png"))
    assert _under(image_download["path"], public_tmp)


_DATA_URL = "data:image/png;base64," + base64.b64encode(b"\x89PNG-private").decode()


def test_vision_data_url_uses_temp_directory(public_tmp):
    from agent.vision_message_prep import VisionMessagePrepMixin
    source, cleanup = VisionMessagePrepMixin._materialize_data_url_for_vision(_DATA_URL)
    assert _under(source, public_tmp)
    cleanup.unlink()


@pytest.fixture
def shrink(monkeypatch):
    seen = {}

    def resize(path, **_kwargs):
        seen["path"] = str(path)
        return "data:image/jpeg;base64,AAAA"

    return seen, resize


def _shrink(resize):
    from agent.conversation_compression_image_shrink import _shrink_data_url
    big = "data:image/png;base64," + "A" * (5 * 1024 * 1024)
    return _shrink_data_url(big, max_dimension=2000, resize_fn=resize)


def test_image_shrink_uses_temp_directory(shrink, public_tmp):
    seen, resize = shrink
    assert _shrink(resize)[0]
    assert _under(seen["path"], public_tmp)


# --- Relay media download -------

@pytest.fixture
def relay_download(monkeypatch):
    class _Response:
        headers = {"Content-Length": "5", "Content-Type": "image/png"}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self, _limit):
            return b"bytes"

    monkeypatch.setattr("gateway.relay.media.open_credentialed_url", lambda *_a, **_k: _Response())


def _relay():
    from gateway.relay.media import RelayMediaClient
    return asyncio.run(RelayMediaClient("https://relay.test", "g", "s").download_with_name(
        "https://cdn.example/a.png", suggested_name="a.png"))


def test_relay_download_uses_temp_directory(relay_download, public_tmp):
    path, _name = _relay()
    assert _under(path, public_tmp) and Path(path).read_bytes() == b"bytes"


# --- /save export staging -------------------------------------------------------------------

def _run_save(runner):
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource
    source = SessionSource(platform=Platform.TELEGRAM, user_id="u1", chat_id="c1", user_name="t", chat_type="dm")
    event = MessageEvent(text="/save md out.md", source=source, message_id="m1")
    return asyncio.run(runner._handle_save_command(event))


@pytest.fixture
def save_runner(tmp_path):
    from gateway.config import Platform
    from tests.gateway.fixtures.storage_handles import _HANDLES
    from tests.gateway.test_save_command_delivery import _entry, _runner
    seen = {}

    async def capture(*, file_path, **_kwargs):
        seen["path"] = file_path
        seen["body"] = Path(file_path).read_text(encoding="utf-8")

    adapter = MagicMock()
    adapter.send_document = AsyncMock(side_effect=capture)
    home = tmp_path / "save-home"
    home.mkdir()
    try:
        yield _runner(_entry(Platform.TELEGRAM), {Platform.TELEGRAM: adapter}, home), seen
    finally:
        while _HANDLES:
            _HANDLES.pop().close()


def test_save_export_uses_temp_directory(save_runner, public_tmp):
    runner, seen = save_runner
    assert _run_save(runner) == "Export complete."
    assert _under(seen["path"], public_tmp)


# --- Auto-TTS output path and its real call sites ---------------------------------------------

def test_auto_tts_output_path(public_tmp):
    from gateway.platforms.base import build_auto_tts_output_path
    assert _under(build_auto_tts_output_path("discord"), public_tmp)
    assert [p for p in public_tmp.rglob("*") if p.is_file()] == []


def _telegram_voice_event():
    from tests.gateway.test_base_auto_tts_output_format import _make_voice_event
    from gateway.config import Platform
    return _make_voice_event(Platform.TELEGRAM)


def test_runner_voice_reply_public_lane_is_unchanged(public_tmp, monkeypatch):
    from tests.gateway.test_auto_voice_reply_format import _make_adapter, _make_runner
    from gateway.config import Platform
    runner = _make_runner()
    runner.adapters[Platform.TELEGRAM] = _make_adapter(Platform.TELEGRAM)
    requested = []

    def fake_tts(*, text, output_path):
        requested.append(output_path)
        Path(output_path).write_bytes(b"audio")
        return json.dumps({"success": True, "file_path": output_path})

    monkeypatch.setattr("tools.tts_tool.text_to_speech_tool", fake_tts)
    asyncio.run(runner._send_voice_reply(_telegram_voice_event(), "a public reply"))
    assert requested and _under(requested[0], public_tmp)


# --- Computer-use screenshot spool ---------------------------------------------------------------

@pytest.fixture
def cua_cli(monkeypatch):
    import tools.computer_use.cua_backend_session as cua
    seen = {}

    def fake_run(cmd, _env, _name, _timeout):
        arguments = json.loads(cmd[3])
        seen["shot"] = arguments.get("screenshot_out_file")
        return {"isError": False}

    monkeypatch.setattr(cua._driver, "resolve_cua_driver_cmd", lambda: "cua-driver")
    monkeypatch.setattr(cua, "_cli_run_json", fake_run)
    monkeypatch.setattr(cua, "_cli_result", lambda parsed, shot: {"ok": True})
    monkeypatch.setattr("tools.computer_use.cua_backend.cua_driver_child_env", lambda: {})
    return cua, seen


def _cua(cua):
    session = object.__new__(cua._CuaDriverSession)
    return session._call_tool_via_cli("get_window_state", {}, 5.0)


def test_cua_screenshot_spool_uses_temp_directory(cua_cli, public_tmp):
    cua, seen = cua_cli
    _cua(cua)
    assert _under(seen["shot"], public_tmp)


# --- Inbound media caches -------------------------------------------------------------------------

def test_inbound_media_uses_configured_caches(tmp_path, monkeypatch):
    """Telegram's photo/PDF path uses these shared cache helpers, not tempfile directly."""
    import gateway.platforms.base as platform_base
    public_images = tmp_path / "public-images"
    public_audio = tmp_path / "public-audio"
    public_documents = tmp_path / "public-documents"
    monkeypatch.setattr(platform_base, "IMAGE_CACHE_DIR", public_images)
    monkeypatch.setattr(platform_base, "AUDIO_CACHE_DIR", public_audio)
    monkeypatch.setattr(platform_base, "DOCUMENT_CACHE_DIR", public_documents)
    monkeypatch.setattr(platform_base, "_looks_like_image", lambda _data: True)

    public_photo = Path(platform_base.cache_image_from_bytes(b"public-photo", ".jpg"))
    public_audio = Path(platform_base.cache_audio_from_bytes(b"public-audio", ".ogg"))
    public_pdf = Path(platform_base.cache_document_from_bytes(b"public-pdf", "private.pdf"))
    assert public_photo.is_relative_to(public_images)
    assert public_audio.is_relative_to(tmp_path / "public-audio")
    assert public_pdf.is_relative_to(public_documents)
