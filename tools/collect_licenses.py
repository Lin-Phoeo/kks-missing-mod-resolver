"""Collect the actual Python and build-distribution notices alongside the bundle."""
from importlib import metadata
from pathlib import Path
import shutil
import sys

root = Path(sys.argv[1]) / "licenses"
root.mkdir(exist_ok=True)
base = Path(sys.base_prefix)
for source, name in [(base / "LICENSE.txt", "Python-LICENSE.txt"),
                     (base / "tcl/tk8.6/license.terms", "Tcl-Tk-license.terms")]:
    if not source.is_file():
        raise FileNotFoundError(source)
    shutil.copy2(source, root / name)
for package in ("msgpack", "pyinstaller", "pyinstaller-hooks-contrib", "altgraph", "packaging", "pefile", "pywin32-ctypes", "setuptools"):
    dist = metadata.distribution(package)
    count = 0
    for file in dist.files or []:
        if ".dist-info/" not in str(file).replace("\\", "/"):
            continue
        if Path(file).name.lower().startswith(("license", "copying", "notice")):
            folder = root / package
            folder.mkdir(exist_ok=True)
            shutil.copy2(dist.locate_file(file), folder / Path(file).name)
            count += 1
    if not count:
        raise RuntimeError("Missing license for " + package)
print("Collected third-party notices:", root)
