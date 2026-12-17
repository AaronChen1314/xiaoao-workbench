"""Build and launch the current clean Git checkout without machine-level changes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.request import ProxyHandler, build_opener
from time import sleep

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python-archive", type=Path)
    parser.add_argument("--wheelhouse", type=Path)
    parser.add_argument("--build-only", action="store_true")
    args = parser.parse_args()
    if sys.platform != "win32" or sys.version_info < (3, 11):
        parser.error("Use Windows x64 and Python 3.11 or later with pip.")
    def git(*argv):
        return subprocess.check_output(["git", *argv], cwd=ROOT, text=True).strip()
    if git("status", "--porcelain", "--untracked-files=no"):
        parser.error("Use a clean checkout. Local edits have been preserved.")
    revision = git("rev-parse", "HEAD")
    home = Path(os.environ["LOCALAPPDATA"]) / "XiaoAoWorkbench"
    cache = home / "builds" / revision
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / "xiaoao-workbench-windows-x64.zip"
    checksum = archive.with_suffix(".sha256")
    if not archive.exists():
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            dest = Path(tmp) / archive.name
            command = [sys.executable, str(ROOT / "deploy/windows/build_portable.py"), str(dest)]
            for flag, value in (("--python-archive", args.python_archive), ("--wheelhouse", args.wheelhouse)):
                if value:
                    command.extend([flag, str(value.resolve())])
            subprocess.run(command, cwd=ROOT, check=True)
            with dest.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            checksum.write_text(digest, encoding="ascii")
            dest.rename(archive)
    digest = checksum.read_text(encoding="ascii").strip()
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise SystemExit("Cached archive checksum mismatch. Installation stopped.")
    if args.build_only:
        print(archive)
        return
    installer = ROOT / "skills/xiaoao-windows-deploy/scripts/Install-XiaoAo.ps1"
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(installer),
                    "-ZipPath", str(archive), "-Sha256", digest], check=True)
    opener = build_opener(ProxyHandler({}))
    for _ in range(60):
        try:
            state = json.loads((home / "data/launch.json").read_text(encoding="utf-8"))
            base = "http://127.0.0.1:" + str(int(state["port"]))
            with opener.open(base + "/health/windows", timeout=1) as response:
                health = json.load(response)
            if health.get("service") == "xiaoao-workbench":
                print(base, "setup_required=" + str(health["setup_required"]))
                return
        except (OSError, KeyError, ValueError):
            pass
        sleep(0.5)
    raise SystemExit("Startup not verified. Check the port and run Start-XiaoAo.cmd in the installed folder.")


if __name__ == "__main__":
    main()
