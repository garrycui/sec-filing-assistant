"""Build the Lambda deployment package on a machine that is not Linux.

`pip install --platform manylinux2014_x86_64` does not do what it looks like it does:
it overrides the *wheel tag* but still evaluates environment markers against the host
interpreter. On Windows that means `sys_platform == "win32"` is true, so pip insists on
`pywin32` — which has no Linux wheel — and the resolve fails outright.

So the build is two passes:

1. Resolve normally, on this machine, to learn the exact version of everything. This
   is where dependency solving happens and it is allowed to see Windows markers.
2. Download each resolved package individually with `--no-deps` and the Linux platform
   tags, skipping the ones that exist only for Windows.

Splitting resolve from download is also what makes the bundle reproducible: the report
from pass 1 is a lockfile in all but name.

Anything already present in the Lambda runtime is still bundled rather than skipped.
The runtime's boto3 lags, and this app calls s3vectors and bedrock-agent-runtime, which
older botocore does not know about. Paying ~20MB to not debug that remotely is a good
trade.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build"
WHEELS = BUILD / "wheels"
STAGE = BUILD / "lambda"
ZIP = BUILD / "api.zip"

PY_VERSION = "3.13"
# Several tags, because the ecosystem is mid-migration: older packages ship
# manylinux2014 and recent numpy/pandas ship manylinux_2_28 only. pip takes the best
# match among the tags it is given, so listing all of them is both safe and necessary.
# "any" lets pure-python wheels through.
PLATFORMS = [
    "manylinux2014_x86_64",
    "manylinux_2_17_x86_64",
    "manylinux_2_28_x86_64",
    "any",
]

REQUIREMENTS = [
    "fastapi>=0.115",
    "mangum>=0.19",
    "mcp>=2.0.0",
    "python-dotenv>=1.0.1",
    "databricks-sql-connector>=4.0.0",
    "boto3>=1.40.0",
    "botocore>=1.44.0",
]

# Windows-only, and only ever pulled in by a marker this host makes true.
SKIP = {"pywin32", "pywin32-ctypes"}

# Shrink the package, conservatively. An earlier version also dropped directories
# named docs/tests/examples, which cost a Lambda deploy: `botocore.docs` is a real
# runtime package that botocore.waiter imports, so the function died on
# `ModuleNotFoundError: No module named 'botocore.docs'` before serving anything.
# A directory's name is not evidence about whether it is imported. The ~10MB this
# would have saved was never worth guessing for.
PRUNE_DIRS = {"__pycache__"}
# .pyi is type-stub only and .c/.h/.pyx are build inputs; none is importable.
PRUNE_SUFFIXES = {".pyc", ".pyi", ".c", ".h", ".cpp", ".pyx"}


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True)


def resolve() -> list[tuple[str, str]]:
    """Pass 1 — what versions does this set of requirements actually need?"""
    report = BUILD / "resolve.json"
    BUILD.mkdir(exist_ok=True)

    proc = run(
        sys.executable, "-m", "pip", "install", "--dry-run", "--quiet",
        "--ignore-installed", "--report", str(report), *REQUIREMENTS,
    )
    if proc.returncode != 0:
        sys.exit(f"resolve failed:\n{proc.stderr[-2000:]}")

    data = json.loads(report.read_text(encoding="utf-8"))
    resolved = []
    for item in data.get("install", []):
        meta = item.get("metadata", {})
        name, version = meta.get("name", ""), meta.get("version", "")
        if name.lower() in SKIP:
            print(f"  skip {name} (windows only)")
            continue
        resolved.append((name, version))
    return sorted(resolved)


def download(packages: list[tuple[str, str]]) -> None:
    """Pass 2 — fetch each one for Linux, on its own, with no dependency solving."""
    WHEELS.mkdir(parents=True, exist_ok=True)
    failed = []

    for name, version in packages:
        spec = f"{name}=={version}"
        args = [
            sys.executable, "-m", "pip", "download", "--quiet", "--no-deps",
            "--only-binary=:all:", "--dest", str(WHEELS),
            "--implementation", "cp", "--python-version", PY_VERSION,
        ]
        for platform in PLATFORMS:
            args += ["--platform", platform]

        if run(*args, spec).returncode != 0:
            # A pure-python package with no wheel builds identically anywhere, so
            # falling back is safe; a compiled one would not be, and would fail here.
            if run(sys.executable, "-m", "pip", "download", "--quiet", "--no-deps",
                   "--no-binary=:all:", "--dest", str(WHEELS), spec).returncode != 0:
                failed.append(spec)

    if failed:
        sys.exit(f"could not fetch Linux distributions for: {', '.join(failed)}")


def stage() -> None:
    """Unpack the wheels and add this project's own code."""
    if STAGE.exists():
        shutil.rmtree(STAGE)
    STAGE.mkdir(parents=True)

    for wheel in sorted(WHEELS.glob("*.whl")):
        with zipfile.ZipFile(wheel) as z:
            z.extractall(STAGE)

    for package in ("app", "scripts"):
        shutil.copytree(
            ROOT / package,
            STAGE / package,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "_terraform-reference"),
        )

    # The adapter execs this; without the executable bit Lambda cannot start it.
    # zipfile does not preserve permissions on its own, so archive() sets the mode
    # explicitly and this just places the file at the package root.
    shutil.copy(ROOT / "app" / "api" / "run.sh", STAGE / "run.sh")

    for path in sorted(STAGE.rglob("*"), reverse=True):
        # .dist-info stays. Removing it cost a second deploy: httpx2 reads its own
        # version through importlib.metadata.version() at import, which fails with
        # PackageNotFoundError when the metadata directory is gone. Between the
        # botocore.docs failure and this one, every byte this pruning saved was paid
        # for twice in deploys. Bytecode only now.
        if path.is_dir() and path.name in PRUNE_DIRS:
            shutil.rmtree(path, ignore_errors=True)
        elif path.is_file() and path.suffix in PRUNE_SUFFIXES:
            path.unlink(missing_ok=True)


def archive() -> Path:
    if ZIP.exists():
        ZIP.unlink()
    with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for path in sorted(STAGE.rglob("*")):
            if not path.is_file():
                continue
            name = str(path.relative_to(STAGE)).replace("\\", "/")
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            # 0o755 for the entrypoint script, 0o644 for everything else. Windows
            # has no mode bits to preserve, so they are stated rather than copied.
            info.external_attr = (0o755 if name == "run.sh" else 0o644) << 16
            z.writestr(info, path.read_bytes())
    return ZIP


def build() -> Path:
    print("resolving...")
    packages = resolve()
    print(f"  {len(packages)} package(s)")

    print("downloading linux wheels...")
    download(packages)

    print("staging...")
    stage()
    unzipped = sum(p.stat().st_size for p in STAGE.rglob("*") if p.is_file())

    path = archive()
    print(f"  unzipped {unzipped / 1e6:.0f} MB · zip {path.stat().st_size / 1e6:.0f} MB")

    if unzipped > 250_000_000:
        sys.exit("over Lambda's 250MB unzipped limit — drop a dependency or use a container image")

    return path


if __name__ == "__main__":
    build()
