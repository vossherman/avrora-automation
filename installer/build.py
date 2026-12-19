"""Build the offline x64 installer from a clean CPython 3.13 environment."""
import argparse
from hashlib import sha256
from importlib.metadata import distribution
import os
from pathlib import Path
import subprocess
import sys
import tomllib
from zipfile import ZipFile, ZIP_DEFLATED

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
BASE = Path(sys.base_prefix)
BUILD = PROJECT / "build"
DIST = PROJECT / "dist"


def payload(z, source):
    def put(path, dest):
        if not path.is_file() or path.is_symlink():
            raise ValueError(path)
        z.write(path, dest)

    for name in ("launch.pyw", "preview_border.pyw", "README.md", "requirements-windows.lock",
                 "docs/DEVELOPMENT.md", "docs/JSON.md", "json-skill/SKILL.md",
                 "tools/check.py", "tools/mouse_transport_probe.pyw",
                 "fixtures/full-coverage.json", "fixtures/coverage.method-algo.json",
                 "fixtures/invalid-hidden-fields.json", "fixtures/regression-changes.json"):
        put(source/name, name)
    for path in sorted((source/"src/avrora_automation").rglob("*.py")):
        put(path, path.relative_to(source))
    put(DIST/"assistant.ico", "assistant.ico")
    for f in (HERE/"licenses").glob("*.txt"):
        put(f, "licenses/pynput/" + f.name)
    for name in ("python.exe", "pythonw.exe", "python3.dll", "python313.dll", "LICENSE.txt"):
        put(BASE/name, "runtime/" + name)
    # win32ui depends on MFC even when the build PC has it installed globally.
    for name in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", "mfc140u.dll"):
        put(BUILD/"vc"/name, "runtime/" + name)
    # Isolate all imports from system Python, PYTHONPATH and user site packages.
    z.writestr("runtime/python313._pth",
               ".\nDLLs\nLib\nLib/site-packages\nLib/site-packages/win32\n"
               "Lib/site-packages/win32/lib\nLib/site-packages/pythonwin\n"
               "../src/avrora_automation/_helper\n")
    for folder in ("Lib", "DLLs", "tcl/tcl8", "tcl/tcl8.6", "tcl/tk8.6"):
        for path in sorted((BASE/folder).rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(BASE)
            if set(rel.parts) & {"site-packages", "__pycache__", "test", "tests", "ensurepip",
                                 "idlelib", "turtledemo", "venv", "demos"}:
                continue
            if (folder == "Lib" and path.suffix != ".py") or (folder == "DLLs" and path.suffix not in {".dll", ".pyd"}):
                continue
            put(path, "runtime/" + rel.as_posix())
    for line in (source/"requirements-windows.lock").read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        name, version = line.split(";")[0].split("==")
        dist = distribution(name)
        if dist.version != version:
            raise RuntimeError(f"{name} requires {version}, found {dist.version}")
        for f in dist.files:
            if ".." in f.parts or "__pycache__" in f.parts or f.suffix in {".pyc", ".lib", ".exe", ".chm"}:
                continue
            if f.parts[0] == "pywin32_system32" and f.suffix == ".dll":
                put(dist.locate_file(f), "runtime/" + f.name)
                continue
            if f.parts[0] == "pythonwin" and f.name not in {"win32ui.pyd", "win32uiole.pyd", "License.txt"}:
                continue
            if f.parts[0] in {"adodbapi", "isapi"}:
                continue
            if name == "pywin32" and set(f.parts) & {"Demos", "demos", "test", "scripts", "include"}:
                continue
            if f.parts[:2] == ("tkinterdnd2", "tkdnd") and f.parts[2] != "win-x64":
                continue
            if f.name in {"direct_url.json", "REQUESTED", "INSTALLER", "RECORD"}:
                continue
            put(dist.locate_file(f), "runtime/Lib/site-packages/" + f.as_posix())
    z.writestr("runtime/Lib/site-packages/comtypes/gen/__init__.py", "")


def main():
    if sys.platform != "win32" or sys.version_info[:2] != (3, 13) or sys.maxsize < 2**32:
        raise SystemExit("Build with Windows CPython 3.13 x64.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=PROJECT, help="Clean public source tree")
    source = parser.parse_args().source.resolve(strict=True)
    version = tomllib.loads((source/"pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    if f'AssemblyVersion("{version}.0")' not in (HERE/"Setup.cs").read_text(encoding="utf-8"):
        raise SystemExit("Update the installer version in Setup.cs first.")
    BUILD.mkdir(exist_ok=True)
    DIST.mkdir(exist_ok=True)
    # Use exactly the same Windows icon as the CTk root window.
    original = distribution("customtkinter").locate_file("customtkinter/assets/icons/CustomTkinter_icon_Windows.ico")
    ico = DIST/"assistant.ico"
    ico.write_bytes(original.read_bytes())
    bundle = BUILD/"payload.zip"
    with ZipFile(bundle, "w", ZIP_DEFLATED, compresslevel=6) as z:
        payload(z, source)
    compiler = Path(os.environ["SystemRoot"])/"Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    setup = DIST/"setup.exe"
    subprocess.run([compiler, "/nologo", "/target:winexe", "/platform:x64", "/optimize+",
                    "/codepage:65001", "/r:System.IO.Compression.dll",
                    "/r:System.IO.Compression.FileSystem.dll",
                    f"/resource:{bundle},payload.zip", f"/win32manifest:{HERE/'setup.manifest'}",
                    f"/win32icon:{ico}", f"/out:{setup}", HERE/"Setup.cs"], check=True)
    checksum = sha256(setup.read_bytes()).hexdigest()
    (DIST/"setup.exe.sha256").write_text(f"{checksum}  setup.exe\n", encoding="ascii")
    skill = source/"json-skill/SKILL.md"
    (DIST/"SKILL.md").write_bytes(skill.read_bytes())
    print(setup, setup.stat().st_size, checksum)


if __name__ == "__main__":
    main()
