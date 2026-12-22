"""Fast standalone build with PyInstaller (onedir) — an alternative to build_nuitka.py.

PyInstaller COLLECTS files (no C compilation), so it builds in minutes. Same dependency-driven
size as Nuitka, weaker tamper-resistance (bundled bytecode). Output dirs are kept separate from
the Nuitka build so both can run at once.

    python build_pyinstaller.py            # build + zip
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent
BACKEND = REPO / "backend"
VENDOR = BACKEND / "vendor"
ENTRY = BACKEND / "_ace_entry.py"
WORK = REPO / "pyi_work"
DIST = REPO / "pyi_dist"
SPEC = REPO / "pyi_spec"
SEP = ";" if os.name == "nt" else ":"

VENDOR_MODULES = ["ace_lib", "session_manager", "keys", "validator", "llm_providers",
                  "wqb_llm", "helpful_functions", "platform_log", "wqb_data"]

DEFAULT_UPDATE_URL = os.environ.get("ACE_UPDATE_URL", "").strip()


def _arg(flag: str, default: str) -> str:
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


def sign_and_stamp(app_dir: Path, version: str) -> None:
    """Stamp and sign with the maintainer key pair in ~/.ace_studio_keys."""
    print(f"[2/4] stamping v{version} + signing…", flush=True)
    import package as pk
    (app_dir / "version.txt").write_text(version, encoding="utf-8")
    (app_dir / "update_url.txt").write_text(DEFAULT_UPDATE_URL, encoding="utf-8")
    # Public support endpoint is configuration, not a credential. Shared support tokens are never shipped.
    src=REPO/"support_url.txt"
    if src.exists():(app_dir/"support_url.txt").write_text(src.read_text().strip(),encoding="utf-8")
    trust=REPO/"trusted_release_keys.json"
    if trust.exists():shutil.copy2(trust,app_dir/"trusted_release_keys.json")
    key_id=os.environ.get("ACE_SIGNING_KEY_ID","");sequence=int(os.environ.get("ACE_RELEASE_SEQUENCE","0") or 0)
    meta=pk.sign_directory(app_dir,version=version,key_id=key_id,sequence=sequence)
    print(f"      signed by {meta['key_id']} sequence {meta['sequence']}",flush=True)


def _plat_tag() -> str:
    sysname = {"windows": "win", "darwin": "mac", "linux": "linux"}.get(platform.system().lower(), "os")
    arch = "x64" if platform.machine().lower() in ("amd64", "x86_64") else platform.machine().lower()
    return f"{sysname}-{arch}"


def run_pyinstaller() -> Path:
    print("[1/3] collecting with PyInstaller…", flush=True)
    for d in (WORK, DIST, SPEC):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)

    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onedir", "--console",
        "--name=ace-studio",
        f"--distpath={DIST}", f"--workpath={WORK}", f"--specpath={SPEC}",
        f"--paths={BACKEND}", f"--paths={VENDOR}",
        # bundled assets (unpacked under _internal / sys._MEIPASS at runtime)
        f"--add-data={REPO / 'frontend' / 'dist'}{SEP}frontend/dist",
        # Existing installations need the same migration chain as source launches.
        f"--add-data={REPO / 'alembic.ini'}{SEP}.",
        f"--add-data={REPO / 'migrations'}{SEP}migrations",
        "--collect-submodules=alembic",
        # whole backend + the SDKs (data files + dynamic submodules PyInstaller can miss)
        "--collect-submodules=app",
        "--collect-submodules=uvicorn",
        "--collect-all=anthropic",
        "--collect-all=openai",
        "--collect-all=google",
        "--collect-submodules=pydantic",
        # SDK distributions ship extensive internal test suites. They are not runtime features,
        # substantially slow analysis, and can pull pytest into the end-user package.
        "--exclude-module=google.genai.tests",
        "--exclude-module=pytest",
    ]
    for m in VENDOR_MODULES:
        if (VENDOR / f"{m}.py").exists():
            args.append(f"--hidden-import={m}")
    ico = REPO / "build" / "ace-studio.ico"
    if os.name == "nt" and ico.exists():
        args.append(f"--icon={ico}")
        args.append(f"--add-data={ico}{SEP}build")
    args.append(str(ENTRY))

    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(BACKEND), str(VENDOR), env.get("PYTHONPATH", "")])
    t0 = time.time()
    subprocess.run(args, cwd=BACKEND, env=env, check=True)
    print(f"      PyInstaller finished in {time.time() - t0:.0f}s", flush=True)

    app_dir = DIST / "ace-studio"
    exe = app_dir / ("ace-studio.exe" if os.name == "nt" else "ace-studio")
    if not exe.exists():
        raise SystemExit(f"no exe at {exe}")
    return app_dir


def zip_release(app_dir: Path) -> Path:
    print("[3/4] zipping…", flush=True)
    zpath = REPO / f"ACE-Studio-pyi-{_plat_tag()}.zip"
    if zpath.exists():
        zpath.unlink()
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in app_dir.rglob("*"):
            if p.is_file():
                z.write(p, Path("ACE Studio") / p.relative_to(app_dir))
    return zpath


def main() -> None:
    if not (REPO / "frontend" / "dist" / "index.html").exists():
        raise SystemExit("frontend/dist missing — build the frontend first.")
    version = _arg("--version", "0.0.0-dev")
    app_dir = run_pyinstaller()
    sign_and_stamp(app_dir, version)
    unpacked = sum(p.stat().st_size for p in app_dir.rglob("*") if p.is_file()) / 1024 / 1024
    zpath = zip_release(app_dir)
    zmb = zpath.stat().st_size / 1024 / 1024
    print(f"\n[4/4] DONE (v{version}).\n  Folder:  {app_dir}\n  Unpacked: {unpacked:.0f} MB\n  Zip:      {zpath} ({zmb:.0f} MB)")


if __name__ == "__main__":
    main()
