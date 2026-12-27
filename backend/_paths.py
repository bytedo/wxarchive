"""统一解析源码开发态与 PyInstaller 冻结态的项目根目录、资源目录与静态模板目录。"""
from __future__ import annotations

from pathlib import Path
import sys


def runtime_root(explicit: str | Path | None = None) -> Path:
    """返回运行期资源根目录（含 resources/ 与 assets/）。

    - 若显式传入 ``explicit``，直接规范化返回；
    - PyInstaller 冻结态返回 ``sys._MEIPASS``；
    - 源码开发态位于 ``backend/`` 时返回仓库根目录，同时兼容平铺目录。
    """
    if explicit:
        return Path(explicit).resolve()
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass).resolve()
    here = Path(__file__).resolve().parent
    if (here / "resources").is_dir() or (here / "assets").is_dir():
        return here
    return here.parent


def web_asset_path(filename: str, bundle_dir: str | Path | None = None) -> Path:
    """定位离线网页静态模板文件（tokens.css / moments.css / moments.js）。"""
    if bundle_dir:
        base = Path(bundle_dir).resolve()
        for candidate in (base / "backend" / "web" / filename, base / "web" / filename, base / filename):
            if candidate.is_file():
                return candidate
        return base / "web" / filename
    here = Path(__file__).resolve().parent
    for candidate in (here / "web" / filename, here / filename):
        if candidate.is_file():
            return candidate
    root = runtime_root()
    for candidate in (root / "web" / filename, root / "backend" / "web" / filename, root / filename):
        if candidate.is_file():
            return candidate
    return root / "web" / filename
