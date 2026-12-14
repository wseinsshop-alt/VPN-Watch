"""Reproducible, flat Pterodactyl distribution. Never package local credentials."""
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
FILES = ("main.py", "watch.py", "config.example.json", "requirements.txt",
         "README.md", "CONTRIBUTORS.md", "LICENSE", "test_watch.py")


def build():
    target = ROOT / "dist" / "VPN-Watch-Pterodactyl.zip"
    target.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        package = Path(tmp) / target.name
        with ZipFile(package, "w") as archive:
            for name in FILES:
                archive.writestr(ZipInfo(name), (ROOT / name).read_bytes(), ZIP_DEFLATED)
        with ZipFile(package) as archive:
            archive.extractall(tmp)
        subprocess.run([sys.executable, "-B", "-m", "unittest", "-q", "test_watch"],
                       cwd=tmp, check=True)
        package.replace(target)


if __name__ == "__main__":
    build()
