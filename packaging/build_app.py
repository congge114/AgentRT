"""Build standalone macOS AgentRT.app bundle via PyInstaller + native iconutil."""

from __future__ import annotations

import plistlib
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_VERSION = "1.1.0"
PACKAGING_DIR = ROOT / "packaging"
ICON_PATH = PACKAGING_DIR / "AgentRT.icns"


def _write_png_icon(dest: Path, size: int = 512) -> None:
    """Generate a clean macOS rounded-square gradient PNG icon with pure stdlib."""
    rows = bytearray()
    radius = size * 0.22
    cx, cy = size / 2.0, size / 2.0

    for y in range(size):
        rows.append(0)  # PNG filter type 0
        for x in range(size):
            # Rounded-rect signed distance mask
            dx = max(abs(x - cx) - (size / 2.0 - radius), 0.0)
            dy = max(abs(y - cy) - (size / 2.0 - radius), 0.0)
            dist = (dx * dx + dy * dy) ** 0.5
            if dist > radius:
                rows.extend((0, 0, 0, 0))
                continue

            # Subtle blue -> indigo gradient
            t = (x + y) / (2.0 * size)
            r = int(14 + 78 * t)
            g = int(112 + 12 * (1.0 - t))
            b = int(238 - 18 * t)

            # Crisp geometric DAG nodes & connector mark in center
            nx, ny = (x - cx) / size, (y - cy) / size
            in_left_node = ((nx + 0.19) ** 2 + (ny) ** 2) ** 0.5 < 0.085
            in_top_node = ((nx - 0.18) ** 2 + (ny + 0.16) ** 2) ** 0.5 < 0.075
            in_bot_node = ((nx - 0.18) ** 2 + (ny - 0.16) ** 2) ** 0.5 < 0.075
            # Diagonal lines connecting left node to top/bottom nodes
            on_upper = -0.19 <= nx <= 0.18 and abs((ny) - (-0.16 * (nx + 0.19) / 0.37)) < 0.022
            on_lower = -0.19 <= nx <= 0.18 and abs((ny) - (0.16 * (nx + 0.19) / 0.37)) < 0.022

            if in_left_node or in_top_node or in_bot_node or on_upper or on_lower:
                rows.extend((255, 255, 255, 255))
            else:
                rows.extend((r, g, b, 255))

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows), 6)) + chunk(b"IEND", b"")
    dest.write_bytes(png)


def build_icns() -> Path | None:
    if shutil.which("sips") is None or shutil.which("iconutil") is None:
        return None
    iconset = PACKAGING_DIR / "AgentRT.iconset"
    if iconset.exists():
        shutil.rmtree(iconset)
    iconset.mkdir(parents=True)

    base_png = PACKAGING_DIR / "_icon_512.png"
    _write_png_icon(base_png, 512)
    sizes = [
        ("icon_16x16.png", 16),
        ("icon_16x16@2x.png", 32),
        ("icon_32x32.png", 32),
        ("icon_32x32@2x.png", 64),
        ("icon_128x128.png", 128),
        ("icon_128x128@2x.png", 256),
        ("icon_256x256.png", 256),
        ("icon_256x256@2x.png", 512),
        ("icon_512x512.png", 512),
    ]
    for filename, px in sizes:
        subprocess.run(
            ["sips", "-z", str(px), str(px), str(base_png), "--out", str(iconset / filename)],
            timeout=60,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    subprocess.run(
        ["iconutil", "-c", "icns", str(iconset), "-o", str(ICON_PATH)],
        timeout=120,
        check=True,
    )
    shutil.rmtree(iconset, ignore_errors=True)
    base_png.unlink(missing_ok=True)
    return ICON_PATH


def build_app() -> Path:
    icon = build_icns()
    ui_dir = ROOT / "src" / "agentrt" / "ui"
    entry = PACKAGING_DIR / "app_entry.py"

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--name",
        "AgentRT",
        "--osx-bundle-identifier",
        "dev.agentrt.desktop",
        "--paths",
        str(ROOT / "src"),
        "--add-data",
        f"{ui_dir}:agentrt/ui",
        "--hidden-import",
        "uvicorn.logging",
        "--hidden-import",
        "uvicorn.loops.auto",
        "--hidden-import",
        "uvicorn.protocols.http.auto",
        "--hidden-import",
        "uvicorn.protocols.websockets.auto",
        "--hidden-import",
        "uvicorn.lifespan.on",
        "--hidden-import",
        "webview.platforms.cocoa",
        "--exclude-module",
        "pytest",
        "--exclude-module",
        "tkinter",
    ]
    if icon and icon.exists():
        cmd.extend(["--icon", str(icon)])
    cmd.append(str(entry))

    subprocess.run(cmd, cwd=str(ROOT), check=True, timeout=1200)
    app_bundle = ROOT / "dist" / "AgentRT.app"
    if not app_bundle.exists():
        raise RuntimeError(f"Expected macOS bundle not found at {app_bundle}")

    plist_path = app_bundle / "Contents" / "Info.plist"
    if plist_path.exists():
        with plist_path.open("rb") as f:
            plist_data = plistlib.load(f)
        plist_data["CFBundleShortVersionString"] = APP_VERSION
        plist_data["CFBundleVersion"] = APP_VERSION
        plist_data["CFBundleDisplayName"] = "AgentRT"
        with plist_path.open("wb") as f:
            plistlib.dump(plist_data, f)

    print(f"Built macOS bundle: {app_bundle} (v{APP_VERSION})")
    return app_bundle


def build_dmg(app_bundle: Path) -> Path | None:
    """Package AgentRT.app into a drag-to-Applications macOS DMG using native hdiutil."""
    if shutil.which("hdiutil") is None:
        return None
    staging = ROOT / "build" / "dmg_staging"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    shutil.copytree(app_bundle, staging / app_bundle.name, symlinks=True)
    (staging / "Applications").symlink_to("/Applications")

    dmg_path = ROOT / "dist" / f"AgentRT-{APP_VERSION}-arm64.dmg"
    dmg_path.unlink(missing_ok=True)
    subprocess.run(
        [
            "hdiutil",
            "create",
            "-volname",
            "AgentRT",
            "-srcfolder",
            str(staging),
            "-ov",
            "-format",
            "UDZO",
            str(dmg_path),
        ],
        timeout=600,
        check=True,
    )
    shutil.rmtree(staging, ignore_errors=True)
    print(f"Built macOS DMG: {dmg_path}")
    return dmg_path


if __name__ == "__main__":
    bundle = build_app()
    build_dmg(bundle)
