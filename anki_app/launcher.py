"""Windowless auto-exit launcher for the local FastAPI web application."""

from __future__ import annotations

import argparse
import ctypes
import io
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

import uvicorn

from .main import APP_ID, APP_NAME, PROJECT_DIR, app, session_tracker
from .session_tracker import DEFAULT_IDLE_GRACE_SECONDS, DEFAULT_INITIAL_GRACE_SECONDS


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
MAX_PORT_ATTEMPTS = 50
STATE_FILE = PROJECT_DIR / "data" / "launcher_state.json"
LOG_FILE = PROJECT_DIR / "data" / "launcher.log"


class _NullStream(io.TextIOBase):
    """Fallback stream when launched via pythonw.exe where stdout/stderr are None."""

    def write(self, s: str) -> int:
        return len(s)

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False


def _ensure_standard_streams() -> None:
    if sys.stdout is None:
        sys.stdout = _NullStream()
    if sys.stderr is None:
        sys.stderr = _NullStream()


def _notify_error(title: str, message: str) -> None:
    """Show a native Windows error dialog when running without a console."""
    if os.name == "nt":
        try:
            mb_icon_error = 0x10
            ctypes.windll.user32.MessageBoxW(None, message, title, mb_icon_error)
            return
        except Exception:
            pass
    print(f"[{title}] {message}", file=sys.stderr)


def _local_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def check_app_health(host: str, port: int, timeout: float = 0.6) -> bool:
    """Return True if an instance of this app responds healthy on host:port."""
    url = f"http://{host}:{port}/api/health"
    try:
        with _local_opener().open(url, timeout=timeout) as response:
            if response.status != 200:
                return False
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, ValueError):
        return False
    return isinstance(payload, dict) and payload.get("status") == "ok" and payload.get("app") == APP_ID


def read_runtime_state(state_file: Path = STATE_FILE) -> tuple[str, int] | None:
    """Read last saved host and port if present and valid."""
    try:
        payload = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    host = payload.get("host")
    port = payload.get("port")
    if isinstance(host, str) and host and isinstance(port, int) and 1 <= port <= 65535:
        return host, port
    return None


def write_runtime_state(host: str, port: int, state_file: Path = STATE_FILE) -> None:
    """Persist the active launcher host/port/pid so repeated clicks reuse it."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {"host": host, "port": port, "pid": os.getpid()}
    state_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def clear_runtime_state(host: str, port: int, state_file: Path = STATE_FILE) -> None:
    """Remove runtime state if it belongs to this launcher instance."""
    try:
        payload = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(payload, dict):
        return
    if payload.get("pid") == os.getpid() or (payload.get("host") == host and payload.get("port") == port):
        try:
            state_file.unlink(missing_ok=True)
        except OSError:
            pass


def find_running_url(
    host: str = DEFAULT_HOST,
    start_port: int = DEFAULT_PORT,
    state_file: Path = STATE_FILE,
) -> str | None:
    """Check whether this application is already running locally."""
    candidates: list[tuple[str, int]] = []
    saved = read_runtime_state(state_file)
    if saved is not None:
        candidates.append(saved)
    default_pair = (host, start_port)
    if default_pair not in candidates:
        candidates.append(default_pair)

    for cand_host, cand_port in candidates:
        if check_app_health(cand_host, cand_port):
            return f"http://{cand_host}:{cand_port}"
    return None


def is_port_available(host: str, port: int) -> bool:
    """Check whether host:port can be bound cleanly without reusing an active listener."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def find_available_port(
    host: str = DEFAULT_HOST,
    start_port: int = DEFAULT_PORT,
    max_attempts: int = MAX_PORT_ATTEMPTS,
) -> int:
    """Find the first free TCP port starting at start_port."""
    for offset in range(max_attempts):
        port = start_port + offset
        if port > 65535:
            break
        if is_port_available(host, port):
            return port
    raise RuntimeError(f"未能找到可用端口（已尝试 {start_port}-{start_port + max_attempts - 1}）。")


class _EmbeddedUvicornServer(uvicorn.Server):
    """Uvicorn server safe to run on a worker thread."""

    def install_signal_handlers(self) -> None:
        return None


class ServerController:
    """Manages an in-process Uvicorn server with SSE auto-shutdown and file logging."""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        *,
        state_file: Path = STATE_FILE,
        log_file: Path = LOG_FILE,
        idle_grace_seconds: float = DEFAULT_IDLE_GRACE_SECONDS,
        initial_grace_seconds: float = DEFAULT_INITIAL_GRACE_SECONDS,
        asgi_app: Any = app,
    ) -> None:
        self.host = host
        self.port = port
        self.state_file = state_file
        self.log_file = log_file
        self.idle_grace_seconds = idle_grace_seconds
        self.initial_grace_seconds = initial_grace_seconds
        self.asgi_app = asgi_app
        self._server: _EmbeddedUvicornServer | None = None
        self._thread: threading.Thread | None = None
        self._error: Exception | None = None
        self._stop_event = threading.Event()
        self._handlers: list[tuple[logging.Logger, logging.Handler]] = []
        self._file_handler: logging.FileHandler | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def error(self) -> Exception | None:
        return self._error

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _configure_logging(self) -> None:
        handlers: list[logging.Handler] = []
        try:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.FileHandler(self.log_file, mode="w", encoding="utf-8")
            file_handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
            )
            self._file_handler = file_handler
            handlers.append(file_handler)
        except OSError:
            self._file_handler = None

        for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access", "anki_app"):
            logger = logging.getLogger(logger_name)
            logger.setLevel(logging.INFO)
            if logger_name.startswith("uvicorn"):
                logger.handlers.clear()
                logger.propagate = False
            for handler in handlers:
                logger.addHandler(handler)
                self._handlers.append((logger, handler))

    def _cleanup_logging(self) -> None:
        for logger, handler in self._handlers:
            logger.removeHandler(handler)
        self._handlers.clear()
        if self._file_handler is not None:
            try:
                self._file_handler.close()
            except OSError:
                pass
            self._file_handler = None

    def request_shutdown(self) -> None:
        """Signal the embedded server and active SSE streams to exit gracefully."""
        session_tracker.disable()
        self._stop_event.set()
        if self._server is not None:
            self._server.should_exit = True

    def start(self) -> None:
        self._stop_event.clear()
        self._configure_logging()
        session_tracker.enable(
            self.request_shutdown,
            idle_grace_seconds=self.idle_grace_seconds,
            initial_grace_seconds=self.initial_grace_seconds,
        )
        config = uvicorn.Config(
            self.asgi_app,
            host=self.host,
            port=self.port,
            log_config=None,
            access_log=True,
        )
        self._server = _EmbeddedUvicornServer(config)

        def _run() -> None:
            try:
                assert self._server is not None
                self._server.run()
            except BaseException as exc:  # noqa: BLE001
                self._error = exc if isinstance(exc, Exception) else RuntimeError(str(exc))
                logging.getLogger("anki_app").error("服务运行异常：%s", exc)
            finally:
                self._stop_event.set()

        self._thread = threading.Thread(target=_run, name="anki-uvicorn", daemon=False)
        self._thread.start()

    def wait_until_ready(self, timeout: float = 15.0) -> bool:
        """Wait until server starts and passes health check."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._error is not None:
                return False
            if self._thread is not None and not self._thread.is_alive():
                return False
            if self._server is not None and self._server.started and check_app_health(self.host, self.port, timeout=0.5):
                write_runtime_state(self.host, self.port, self.state_file)
                return True
            time.sleep(0.12)
        return False

    def wait_until_stopped(self) -> None:
        """Block until auto-shutdown fires or the server thread exits."""
        while self.is_alive and not self._stop_event.is_set():
            self._stop_event.wait(timeout=0.5)

    def stop(self, timeout: float = 6.0) -> None:
        self.request_shutdown()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
            if self._thread.is_alive() and self._server is not None:
                self._server.force_exit = True
                self._thread.join(timeout=2.0)
        clear_runtime_state(self.host, self.port, self.state_file)
        self._cleanup_logging()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} - 无窗口自动退出启动器")
    parser.add_argument("--host", default=DEFAULT_HOST, help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="优先监听端口（默认 8000）")
    parser.add_argument("--no-browser", action="store_true", help="启动就绪后不自动打开浏览器")
    parser.add_argument(
        "--idle-grace",
        type=float,
        default=DEFAULT_IDLE_GRACE_SECONDS,
        help="所有页面关闭后等待自动退出的秒数（默认 6 秒）",
    )
    parser.add_argument(
        "--initial-grace",
        type=float,
        default=DEFAULT_INITIAL_GRACE_SECONDS,
        help="启动后等待首个页面连接的超时秒数（默认 45 秒）",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _ensure_standard_streams()
    args = parse_args(argv)

    existing_url = find_running_url(host=args.host, start_port=args.port)
    if existing_url is not None:
        if not args.no_browser:
            webbrowser.open(existing_url)
        return 0

    try:
        port = find_available_port(host=args.host, start_port=args.port)
    except RuntimeError as error:
        _notify_error(f"{APP_NAME} - 启动失败", str(error))
        return 1

    controller = ServerController(
        host=args.host,
        port=port,
        idle_grace_seconds=args.idle_grace,
        initial_grace_seconds=args.initial_grace,
    )

    def _handle_signal(_signum: int, _frame: Any) -> None:
        controller.request_shutdown()

    for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except (OSError, ValueError):
                pass

    controller.start()
    try:
        if not controller.wait_until_ready(timeout=15.0):
            reason = str(controller.error) if controller.error else "服务未能在 15 秒内启动。"
            _notify_error(f"{APP_NAME} - 启动失败", f"{reason}\n\n日志文件：{controller.log_file}")
            return 1
        if not args.no_browser:
            webbrowser.open(controller.url)
        controller.wait_until_stopped()
    finally:
        controller.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
