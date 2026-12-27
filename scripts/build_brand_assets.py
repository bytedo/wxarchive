"""使用 Pillow 从 assets/brand/app-mark-*.png 多尺寸透明主稿组装 Windows app.ico。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import struct
import tempfile

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, default=ROOT / "assets" / "brand", help="预渲染透明 PNG 所在目录")
    args = parser.parse_args(argv)

    assets_dir = args.assets.resolve()
    frames = []
    for size in ICON_SIZES:
        src = assets_dir / f"app-mark-{size}.png"
        if not src.is_file():
            raise SystemExit(f"缺少品牌主稿帧：{src}")
        with Image.open(src) as image:
            rgba = image.convert("RGBA")
            if rgba.size != (size, size) or rgba.getpixel((0, 0))[3] != 0:
                raise SystemExit(f"品牌图标帧尺寸或透明背景不符合规范：{src}")
            frames.append(rgba.copy())

    with tempfile.TemporaryDirectory(prefix="brand-ico-") as staging:
        generated = Path(staging) / "app.ico"
        frames[-1].save(generated, format="ICO", sizes=[(s, s) for s in ICON_SIZES], append_images=frames[:-1])
        with Image.open(generated) as icon:
            if icon.ico.sizes() != {(s, s) for s in ICON_SIZES}:
                raise RuntimeError("生成的 ICO 尺寸集与主稿不一致。")
        shutil.copyfile(generated, ROOT / "assets" / "app.ico")

    for frame in frames:
        frame.close()

    ico_path = ROOT / "assets" / "app.ico"
    header = ico_path.read_bytes()[:6]
    if struct.unpack("<HHH", header) != (0, 1, len(ICON_SIZES)):
        raise RuntimeError("Windows 图标头校验失败。")

    print(json.dumps({"ok": True, "ico": str(ico_path), "sizes": list(ICON_SIZES)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
