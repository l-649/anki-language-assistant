"""Generate Japanese headword audio with the VOICEVOX Nemo Engine."""

import os
import re
import subprocess
import time
from pathlib import Path
from threading import Lock

import httpx

from .deepseek import Voice
from .japanese_pitch import Accent


DEFAULT_URL = "http://127.0.0.1:50021"
NEMO_SPEAKERS: dict[Voice, int] = {"stella": 10005, "tide": 10001}
CREDIT = "VOICEVOX Nemo"
LOCAL_EXECUTABLE = Path(__file__).resolve().parent.parent / ".tools/voicevox-nemo/windows-cpu/run.exe"
_process: subprocess.Popen | None = None
_process_lock = Lock()


class VoicevoxError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def stop_engine() -> None:
    """Stop only an engine launched by this application."""
    global _process
    with _process_lock:
        if _process is not None:
            if _process.poll() is None:
                # The Windows PyInstaller launcher starts the HTTP server as
                # a child process. Terminating only the launcher leaves its port open.
                subprocess.run(
                    ["taskkill.exe", "/PID", str(_process.pid), "/T", "/F"],
                    capture_output=True, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW,
                )
                if _process.poll() is None:
                    _process.terminate()
            _process.wait(timeout=5)
            _process = None


def _start_local_engine(client: httpx.Client) -> None:
    global _process
    with _process_lock:
        if _engine_ready(client):
            return
        if _process is None or _process.poll() is not None:
            _process = subprocess.Popen(
                [str(LOCAL_EXECUTABLE), "--host", "127.0.0.1", "--port", "50021",
                 "--cpu_num_threads", "2", "--disable_mutable_api"],
                cwd=LOCAL_EXECUTABLE.parent, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        deadline = time.monotonic() + 15
        while _process.poll() is None and time.monotonic() < deadline:
            if _engine_ready(client):
                return
            time.sleep(0.25)
    raise VoicevoxError("VOICEVOX Nemo 启动失败，请检查引擎能否运行以及 50021 端口是否可用。", 503)


def _engine_ready(client: httpx.Client) -> bool:
    try:
        return client.get("/version", timeout=0.5).is_success
    except httpx.RequestError:
        return False


def _post(client: httpx.Client, route: str, params: dict, **options) -> httpx.Response:
    response = client.post(route, params=params, **options)
    response.raise_for_status()
    return response


def _apply_accent(client: httpx.Client, params: dict, query: dict, text: str, accent: Accent) -> None:
    phrases = query["accent_phrases"]
    moras = [mora for phrase in phrases for mora in phrase["moras"]]
    if len(moras) != accent.moras and re.fullmatch(r"[ぁ-ゖァ-ヶ]+", text):
        # Open JTalk can split a foreign-sound mora such as グァ. The explicit
        # kana format preserves it. Long-vowel dashes are handled by audio_query.
        kana = re.sub(r"[ぁ-ゖ]", lambda match: chr(ord(match[0]) + 0x60), text)
        phrases = _post(client, "/accent_phrases", {**params, "text": kana + "'", "is_kana": "true"}).json()
        moras = [mora for phrase in phrases for mora in phrase["moras"]]
    if len(moras) != accent.moras or any(phrase.get("pause_mora") for phrase in phrases):
        raise VoicevoxError("VOICEVOX 识别的读音与音调标注不匹配，请核对词条注音和音调。", 400)
    # The engine uses a 1-based index. In isolation, a final drop and a flat
    # accent use the same contour: there is no following mora to carry the drop.
    phrase = {"moras": moras, "accent": accent.drop or len(moras), "is_interrogative": False}
    query["accent_phrases"] = _post(client, "/mora_data", params, json=[phrase]).json()


def synthesize_headword(text: str, voice: Voice, accent: Accent | None) -> bytes:
    """Request WAV audio, applying an explicit Tokyo accent when one is available."""
    base_url = os.getenv("VOICEVOX_URL", "").strip().rstrip("/") or DEFAULT_URL
    params = {"speaker": NEMO_SPEAKERS[voice]}
    try:
        with httpx.Client(base_url=base_url, timeout=httpx.Timeout(45, connect=3), trust_env=False) as client:
            query_params = {**params, "text": text}
            try:
                query = _post(client, "/audio_query", query_params).json()
            except httpx.ConnectError:
                if base_url != DEFAULT_URL or os.name != "nt" or not LOCAL_EXECUTABLE.is_file():
                    raise
                _start_local_engine(client)
                query = _post(client, "/audio_query", query_params).json()

            if not query["accent_phrases"]:
                raise VoicevoxError("VOICEVOX 无法朗读此词条，请核对词条或填写假名读音。", 400)
            if accent:
                _apply_accent(client, params, query, text, accent)
            query.update(outputStereo=False, outputSamplingRate=24000)
            wav = _post(client, "/synthesis", {**params, "enable_interrogative_upspeak": "false"}, json=query)
            return wav.content
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 422:
            raise VoicevoxError("VOICEVOX 拒绝合成请求，请确认连接的是 VOICEVOX Nemo 引擎。") from error
        raise VoicevoxError(f"VOICEVOX 合成失败（HTTP {error.response.status_code}），请重试。") from error
    except httpx.TimeoutException as error:
        raise VoicevoxError("VOICEVOX 响应超时，请检查引擎是否正在运行后重试。", 503) from error
    except (httpx.RequestError, OSError, httpx.InvalidURL) as error:
        raise VoicevoxError("无法连接 VOICEVOX Nemo。请启动引擎，或检查 .env 中的 VOICEVOX_URL。", 503) from error
    except (ValueError, KeyError, TypeError, IndexError) as error:
        raise VoicevoxError("VOICEVOX 返回了无效的合成数据，请检查引擎版本。") from error
