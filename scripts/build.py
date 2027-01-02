"""Build a standalone folder and an archive for the current OS and CPU."""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from importlib.metadata import version
from pathlib import Path

from deno import find_deno_bin

ROOT = Path(__file__).resolve().parents[1]


def include_source(destination: Path) -> None:
    """Package the current working source, including changes made since the last commit."""
    shutil.copy2(ROOT / "LICENSE", destination)
    # Editable installs can omit the metadata license and expose the checkout path.
    for metadata in (destination / "_internal").glob("acousmaton-*.dist-info"):
        (metadata / "direct_url.json").unlink(missing_ok=True)
        (metadata / "licenses").mkdir(exist_ok=True)
        shutil.copy2(ROOT / "LICENSE", metadata / "licenses")
    with tempfile.TemporaryDirectory() as folder:
        subprocess.run(
            [os.environ.get("UV", "uv"), "build", "--sdist", "--out-dir", folder],
            cwd=ROOT,
            check=True,
        )
        (source,) = Path(folder).glob("*.tar.gz")
        shutil.copy2(source, destination / "acousmaton-source.tar.gz")


def include_ffmpeg_notice(destination: Path) -> None:
    binaries = list((destination / "_internal/imageio_ffmpeg/binaries").glob("ffmpeg-*"))
    if len(binaries) != 1:
        raise RuntimeError(f"Expected one bundled FFmpeg executable, found {len(binaries)}.")
    binary = binaries[0]
    with binary.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    details = subprocess.check_output(
        [binary, "-L"], stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace"
    )
    wrapper = version("imageio-ffmpeg")
    notice = (
        f"FFmpeg executable supplied by imageio-ffmpeg {wrapper}\n"
        f"File {binary.name}\nSHA-256 {digest}\n"
        "Binary manifest\n"
        f"https://github.com/imageio/imageio-ffmpeg/blob/v{wrapper}/tools/ffmpeg-sources.json\n\n"
        f"{details}"
    )
    (destination / "licenses").mkdir(exist_ok=True)
    shutil.copy2(ROOT / "licenses/FFmpeg-GPL-3.0.txt", destination / "licenses")
    (destination / "FFmpeg.txt").write_text(notice, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dist-dir", type=Path, default=ROOT / "dist")
    destination = parser.parse_args().dist_dir.resolve() / "acousmaton"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--onedir",
            "--noupx",
            "--name=acousmaton",
            f"--distpath={destination.parent}",
            "--specpath=build",
            "--collect-data=acousmaton",
            "--collect-all=yt_dlp_ejs",
            "--hidden-import=yt_dlp.extractor.youtube",
            "--recursive-copy-metadata=acousmaton",
            f"--add-binary={find_deno_bin()}{os.pathsep}bin",
            "main.py",
        ],
        check=True,
        cwd=ROOT,
    )
    shutil.copy2(ROOT / "README.md", destination)
    shutil.copy2(ROOT / "DEVELOPMENT.md", destination)
    include_source(destination)
    include_ffmpeg_notice(destination)
    config = ROOT / "acousmaton.toml"
    if config.exists():
        shutil.copy2(config, destination)
    archive = shutil.make_archive(
        str(destination.parent / f"acousmaton-{sysconfig.get_platform()}"),
        "zip" if os.name == "nt" else "gztar",
        root_dir=destination.parent,
        base_dir=destination.name,
    )
    print(f"Built {archive}")


if __name__ == "__main__":
    main()
