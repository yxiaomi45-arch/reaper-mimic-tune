"""Locate the active Windows REAPER installation and its writable settings."""
import os
from pathlib import Path

_app = None
_resources = None


def configure(app_dir=None, resource_dir=None):
    global _app, _resources
    _app = app_dir
    _resources = resource_dir


def executable():
    root = _app or os.environ.get("REAPER_DIR") or Path(os.environ.get("ProgramFiles", ".")) / "REAPER"
    return Path(root) / "reaper.exe"


def config():
    root = _resources or os.environ.get("REAPER_RESOURCE_DIR")
    if not root:
        root = executable().parent
        if not (root / "reaper.ini").is_file():
            root = Path(os.environ.get("APPDATA", ".")) / "REAPER"
    ini = Path(root) / "reaper.ini"
    if not ini.is_file():
        raise FileNotFoundError(f"未找到 REAPER 配置文件 {ini}，请先启动一次 REAPER")
    return ini
