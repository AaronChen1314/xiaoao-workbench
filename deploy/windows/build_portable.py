"""Build the Windows x64 workbench ZIP without installing anything on the target."""
import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlretrieve
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[2]
PYTHON_VERSION = "3.13.17"
PYTHON_URL = f"https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-embed-amd64.zip"
PYTHON_SHA256 = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
APP_FOLDERS = {
    ("email_web", "core"): {".py"},
    ("email_web", "templates"): {".html"},
    ("email_web", "static"): {".css", ".js", ".mp4", ".webp", ".svg"},
    ("email_web", "migrations"): {".sql"},
    ("openclaw-qq-meeting", "skills"): {".md"},
}


def is_app_file(file):
    if file.as_posix() in {"email_web/static/districts.json", "email_web/static/area-license.txt", "README.md", "Start-XiaoAo.cmd", "deploy/windows/launch.py", "email_web/requirements.txt"}:
        return True
    if any(part.startswith(".") or part in {"instance", "__pycache__", "node_modules"} for part in file.parts):
        return False
    if len(file.parts) == 2:
        if file.parts[0] == "email_web":
            return file.suffix == ".py"
        if file.parts[0] == "openclaw-qq-meeting":
            return file.suffix in {".mjs", ".json", ".md"}
    return file.suffix in APP_FOLDERS.get(file.parts[:2], set())


def copy_app(source, destination):
    tracked = subprocess.check_output(
        ["git", "ls-files", "--cached", "-z"],
        cwd=source,
    ).decode("utf-8").split("\0")
    for value in sorted(set(tracked)):
        file = Path(value)
        if not is_app_file(file):
            continue
        target = destination / file
        origin = source / file
        if not origin.is_file() or origin.is_symlink():
            raise RuntimeError(f"Unexpected package source: {file}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(origin, target)


def bundle_runtime(stage, archive, *, wheelhouse=None):
    with archive.open("rb") as fle:
        if hashlib.file_digest(fle, "sha256").hexdigest() != PYTHON_SHA256:
            raise RuntimeError("Python runtime SHA-256 does not match the official x64 archive")
    runtime = stage / "runtime"
    with ZipFile(archive) as zipped:
        zipped.extractall(runtime)
    requirements = []
    for line in (ROOT / "email_web" / "requirements.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith("gunicorn=="):
            continue
        if line.startswith("psycopg2-binary=="):
            line = "psycopg2-binary==2.9.13"
        requirements.append(line)
    # Windows does not provide the IANA timezone files used by zoneinfo.
    requirements.append("tzdata==2026.2")
    # Use the official pure Python wheel on systems with application control.
    wheel = "sqlalchemy-2.1.10-py3-none-any.whl"
    digest = "36e0fa81c6913ea27d3d7785a9ee93e3d136563cb70b24b87286de3cd37cf12c"
    source = ((wheelhouse / wheel).resolve().as_uri() if wheelhouse else
              "https://files.pythonhosted.org/packages/1d/b2/f7d6a749946b0e032f322f2fa8088084717b5a1aa75432bd9496f2f58518/" + wheel)
    requirements.append(f"SQLAlchemy @ {source}#sha256={digest}")
    req = stage.parent / "windows-requirements.txt"
    req.write_text("\n".join(requirements) + "\n", encoding="utf-8")
    command = [
        sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-compile",
        "--only-binary=:all:", "--platform", "win_amd64", "--python-version", "3.13",
        "--target", str(runtime / "Lib" / "site-packages"), "-r", str(req),
    ]
    if wheelhouse:
        command.extend(["--no-index", "--find-links", str(wheelhouse)])
    subprocess.run(command, check=True)
    # pip records the local build path for direct wheel references.
    for metadata in (runtime / "Lib" / "site-packages").glob("sqlalchemy-*.dist-info/direct_url.json"):
        metadata.unlink()
    (runtime / "python313._pth").write_text(
        "python313.zip\n.\nLib\\site-packages\n", encoding="ascii",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="ZIP output path")
    parser.add_argument("--python-archive", type=Path)
    parser.add_argument("--wheelhouse", type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    if output.suffix.lower() != ".zip" or output.exists():
        parser.error("output must be a new ZIP file")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="xiaoao-build-") as work:
        temp = Path(work)
        stage = temp / "package"
        archive = args.python_archive
        if archive is None:
            archive = temp / "python.zip"
            urlretrieve(PYTHON_URL, archive)
        copy_app(ROOT, stage)
        bundle_runtime(stage, archive, wheelhouse=args.wheelhouse)
        temporary = Path(shutil.make_archive(str(temp / "portable"), "zip", stage))
        shutil.copyfile(temporary, output)
    with output.open("rb") as stream:
        print(f"{hashlib.file_digest(stream, 'sha256').hexdigest()}  {output.name}")


if __name__ == "__main__":
    main()
