"""Desktop shortcut helper for Windows."""

from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
from pathlib import Path

from .main import APP_DIR, APP_NAME, PROJECT_DIR


SHORTCUT_NAME = f"{APP_NAME}.lnk"
LEGACY_SHORTCUT_NAMES = ("英语材料整理.lnk", "材料整理.lnk")
ICON_PATH = APP_DIR / "static" / "app.ico"


def _notify_shell_dir_updated(directory: Path) -> None:
    """Notify Windows Explorer that a directory changed so stale ghost icons clear."""
    if os.name != "nt":
        return
    try:
        shcne_updatedir = 0x00001000
        shcnf_pathw = 0x0005
        ctypes.windll.shell32.SHChangeNotify(
            shcne_updatedir,
            shcnf_pathw,
            ctypes.c_wchar_p(str(directory)),
            None,
        )
    except Exception:
        pass


def remove_legacy_shortcuts(target_dir: Path, *, keep_name: str = SHORTCUT_NAME) -> list[Path]:
    """Remove obsolete desktop shortcut files left over from older app names."""
    removed: list[Path] = []
    for legacy_name in LEGACY_SHORTCUT_NAMES:
        if legacy_name == keep_name:
            continue
        legacy_path = target_dir / legacy_name
        if legacy_path.is_file():
            try:
                legacy_path.unlink()
                removed.append(legacy_path)
            except OSError:
                pass
    return removed


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def resolve_pythonw(project_dir: Path = PROJECT_DIR) -> Path:
    """Return the preferred pythonw.exe (or fallback python.exe) inside .venv."""
    candidates = [
        project_dir / ".venv" / "Scripts" / "pythonw.exe",
        project_dir / ".venv" / "Scripts" / "python.exe",
        Path(sys.executable),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("未找到可用的 Python 解释器，请先创建 .venv 虚拟环境。")


def resolve_desktop_dir() -> Path:
    """Resolve the active Windows Desktop folder (handles OneDrive redirection)."""
    if os.name == "nt":
        try:
            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; [Environment]::GetFolderPath('Desktop')",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            resolved = result.stdout.strip()
            if resolved:
                return Path(resolved)
        except Exception:
            pass
    return Path.home() / "Desktop"


def create_desktop_shortcut(
    *,
    desktop_dir: Path | None = None,
    project_dir: Path = PROJECT_DIR,
    shortcut_name: str = SHORTCUT_NAME,
    icon_path: Path | None = ICON_PATH,
) -> Path:
    """Create a Windows .lnk shortcut that starts the windowless auto-exit launcher."""
    if os.name != "nt":
        raise RuntimeError("桌面快捷方式仅支持在 Windows 环境下创建。")

    target_dir = desktop_dir or resolve_desktop_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    shortcut_path = target_dir / shortcut_name
    pythonw = resolve_pythonw(project_dir)

    lines = [
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
        "$ws = New-Object -ComObject WScript.Shell",
        f"$sc = $ws.CreateShortcut({_ps_quote(str(shortcut_path))})",
        f"$sc.TargetPath = {_ps_quote(str(pythonw))}",
        "$sc.Arguments = '-X utf8 -m anki_app.launcher'",
        f"$sc.WorkingDirectory = {_ps_quote(str(project_dir))}",
        f"$sc.Description = {_ps_quote(APP_NAME + ' - 英语和日语学习工具')}",
    ]
    if icon_path and icon_path.is_file():
        lines.append(f"$sc.IconLocation = {_ps_quote(f'{icon_path},0')}")
    lines.append("$sc.Save()")

    command = "; ".join(lines)
    completed = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            command,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip() or f"退出码 {completed.returncode}"
        raise RuntimeError(f"创建快捷方式失败：{detail}")
    remove_legacy_shortcuts(target_dir, keep_name=shortcut_name)
    _notify_shell_dir_updated(target_dir)
    return shortcut_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="创建 Windows 桌面快捷方式")
    parser.add_argument("--desktop-dir", type=Path, default=None, help="自定义快捷方式保存目录（默认桌面）")
    args = parser.parse_args(argv)
    try:
        shortcut_path = create_desktop_shortcut(desktop_dir=args.desktop_dir)
    except Exception as error:
        print(f"[失败] {error}", file=sys.stderr)
        return 1
    print(f"[完成] 已在桌面创建快捷方式：{shortcut_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
