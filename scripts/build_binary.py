"""Build a standalone single-file `searchmux` binary (and optional release skill archive).

Usage:
  uv run --with pyinstaller --with certifi python scripts/build_binary.py
  uv run --with pyinstaller --with certifi python scripts/build_binary.py --package-dir dist/release
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
SKILL_DIR = ROOT / "skill"
ENTRY_FILE = SRC_DIR / "searchmux" / "__main__.py"
BUILTIN_DIR = SRC_DIR / "searchmux" / "providers" / "builtin"

# Strictly allowlisted non-sensitive Skill files included in release archives
SKILL_DIST_FILES = (
    "SKILL.md",
    "config.toml",
    "credentials.toml.example",
)


def _default_asset_name() -> str:
    sys_name = platform.system().lower()
    os_label = {"windows": "windows", "darwin": "macos", "linux": "linux"}.get(sys_name, sys_name)
    mach = platform.machine().lower()
    arch_label = {
        "amd64": "x64",
        "x86_64": "x64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }.get(mach, mach)
    return f"searchmux-{os_label}-{arch_label}"


def build_binary(*, work_dir: Path, dist_dir: Path) -> Path:
    exe_name = "searchmux.exe" if os.name == "nt" else "searchmux"
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--onefile",
        "--clean",
        "--noconfirm",
        "--name",
        "searchmux",
        "--paths",
        str(SRC_DIR),
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(work_dir / "pyi-build"),
        "--specpath",
        str(work_dir / "pyi-spec"),
        "--add-data",
        f"{BUILTIN_DIR}{os.pathsep}searchmux/providers/builtin",
        "--hidden-import",
        "sqlite3",
        "--hidden-import",
        "tomllib",
        "--exclude-module",
        "tkinter",
        "--exclude-module",
        "unittest",
        "--exclude-module",
        "pydoc",
        "--exclude-module",
        "doctest",
        "--exclude-module",
        "test",
    ]
    if importlib.util.find_spec("certifi") is not None:
        cmd.extend(["--hidden-import", "certifi", "--collect-data", "certifi"])
    cmd.append(str(ENTRY_FILE))

    print("Running:", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, cwd=str(ROOT))
    out_bin = dist_dir / exe_name
    if not out_bin.is_file():
        raise FileNotFoundError(f"Expected built binary at {out_bin}")
    if os.name != "nt":
        out_bin.chmod(out_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return out_bin


def package_release_archive(binary_path: Path, *, package_dir: Path, asset_name: str) -> Path:
    package_dir.mkdir(parents=True, exist_ok=True)
    bundle_root = "searchmux"
    bin_rel = f"{bundle_root}/{binary_path.name}"

    if os.name == "nt":
        archive = package_dir / f"{asset_name}.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(binary_path, arcname=bin_rel)
            for fname in SKILL_DIST_FILES:
                src = SKILL_DIR / fname
                if src.is_file():
                    zf.write(src, arcname=f"{bundle_root}/{fname}")
        return archive

    archive = package_dir / f"{asset_name}.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        info = tf.gettarinfo(str(binary_path), arcname=bin_rel)
        info.mode = 0o755
        with binary_path.open("rb") as fh:
            tf.addfile(info, fh)
        for fname in SKILL_DIST_FILES:
            src = SKILL_DIR / fname
            if src.is_file():
                tf.add(str(src), arcname=f"{bundle_root}/{fname}")
    return archive


def main() -> int:
    parser = argparse.ArgumentParser(description="Build standalone searchmux single-file executable.")
    parser.add_argument(
        "--no-install-skill",
        action="store_true",
        help="Do not copy the built binary into ./skill/.",
    )
    parser.add_argument(
        "--package-dir",
        type=Path,
        default=None,
        help="Optional output directory for a release archive containing binary + skill files.",
    )
    parser.add_argument(
        "--asset-name",
        default="",
        help="Base filename for release archive (default: searchmux-<os>-<arch>).",
    )
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="searchmux-build-") as tmp:
        work_dir = Path(tmp)
        dist_dir = work_dir / "dist"
        built = build_binary(work_dir=work_dir, dist_dir=dist_dir)
        size_mb = built.stat().st_size / (1024 * 1024)
        print(f"Built standalone binary: {built.name} ({size_mb:.2f} MB)")

        if not args.no_install_skill:
            dest = SKILL_DIR / built.name
            shutil.copy2(built, dest)
            if os.name != "nt":
                dest.chmod(dest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            print(f"Installed into skill folder: {dest}")

        if args.package_dir is not None:
            asset = args.asset_name.strip() or _default_asset_name()
            archive = package_release_archive(built, package_dir=args.package_dir, asset_name=asset)
            arch_mb = archive.stat().st_size / (1024 * 1024)
            print(f"Packaged release archive: {archive} ({arch_mb:.2f} MB)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
