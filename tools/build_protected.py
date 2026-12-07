"""Build a Cython-compiled native (.pyd) Windows portable tester bundle.

Compiles all modules in src/kks_missing_mod_resolver/ (except a 1-line __init__.py)
to native x86-64 .pyd DLLs via Cython + MSVC, runs the full unit test suite against
the compiled .pyd binaries, packages them with PyInstaller (--optimize 2), audits
the resulting EXE/PYZ for zero business .pyc bytecode and zero maintainer paths,
and writes a tester-only portable ZIP (no source archive, no internal dev docs).
"""
import argparse
import ast
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tomllib
import zipfile

PROJECT = Path(__file__).resolve().parents[1]
SRC_PKG = PROJECT / "src" / "kks_missing_mod_resolver"
USER_DOCS = ("distribution.md", "release-notes.md")
FORBIDDEN_PARTS = {".git", ".venv", ".venv-build", "__pycache__", "private-reference", "records", "evidence", "reports", ".env"}
FORBIDDEN_NAMES = {"settings.json", "settings.previous.json", "scan-cache.json", "KK_MMManager.exe"}


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def discover_hidden_imports(package_dir):
    """AST-scan pure-Python sources before Cython hides imports from PyInstaller."""
    modules = set()
    for py_file in sorted(package_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    modules.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules.add(node.module)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    candidate = f"{node.module}.{alias.name}"
                    try:
                        if importlib.util.find_spec(candidate) is not None:
                            modules.add(candidate)
                    except (ImportError, ValueError, ModuleNotFoundError):
                        pass
    for py_file in sorted(package_dir.glob("*.py")):
        if py_file.stem != "__init__":
            modules.add(f"kks_missing_mod_resolver.{py_file.stem}")
    return sorted(modules)


def compile_cython(python_exe, build_root, module_names, version_text):
    """Compile all business/UI modules to native x64 .pyd binaries using relative paths."""
    cython_src = build_root / "cython-src"
    cython_temp = build_root / "cython-temp"
    cython_stage = build_root / "cython-stage"
    for folder in (cython_src, cython_temp, cython_stage):
        if folder.exists():
            shutil.rmtree(folder)
        folder.mkdir(parents=True)

    pkg_src = cython_src / "kks_missing_mod_resolver"
    pkg_src.mkdir()
    for name in module_names:
        shutil.copy2(SRC_PKG / f"{name}.py", pkg_src / f"{name}.py")
    (pkg_src / "__init__.py").write_text(f'__version__ = "{version_text}"\n', encoding="utf-8")

    setup_script = cython_src / "build_ext_runner.py"
    setup_script.write_text(
        "from setuptools import Extension, setup\n"
        "from Cython.Build import cythonize\n"
        "from Cython.Compiler import Options\n"
        "Options.docstrings = False\n"
        "Options.embed_pos_in_docstring = False\n"
        f"modules = {module_names!r}\n"
        "exts = [\n"
        "    Extension(\n"
        "        f'kks_missing_mod_resolver.{name}',\n"
        "        [f'kks_missing_mod_resolver/{name}.py'],\n"
        "        extra_compile_args=['/O2', '/DNDEBUG'],\n"
        "        extra_link_args=['/DEBUG:NONE'],\n"
        "    )\n"
        "    for name in modules\n"
        "]\n"
        "setup(\n"
        "    name='kks-missing-mod-resolver-native',\n"
        "    ext_modules=cythonize(\n"
        "        exts,\n"
        "        compiler_directives={\n"
        "            'language_level': '3',\n"
        "            'binding': True,\n"
        "            'always_allow_keywords': True,\n"
        "            'embedsignature': False,\n"
        "        },\n"
        "        nthreads=0,\n"
        "    ),\n"
        ")\n",
        encoding="utf-8",
    )

    cmd = [
        str(python_exe), "-X", "utf8", "-B", str(setup_script.name),
        "build_ext", "--parallel", "8",
        f"--build-lib={cython_stage.resolve()}",
        f"--build-temp={cython_temp.resolve()}",
    ]
    subprocess.run(cmd, cwd=cython_src, check=True)

    stage_pkg = cython_stage / "kks_missing_mod_resolver"
    stage_pkg.mkdir(exist_ok=True)
    (stage_pkg / "__init__.py").write_text(f'__version__ = "{version_text}"\n', encoding="utf-8")
    (cython_stage / "launch_protected.py").write_text(
        "from kks_missing_mod_resolver.gui import main\n"
        "raise SystemExit(main())\n",
        encoding="utf-8",
    )
    for leftover in list(stage_pkg.rglob("*.py")) + list(stage_pkg.rglob("*.c")) + list(stage_pkg.rglob("*.pdb")):
        if leftover.name != "__init__.py":
            leftover.unlink()
    return cython_stage


def test_compiled_modules(python_exe, cython_stage, module_names):
    """Run all unit tests while forcing all 22 app modules to load as compiled .pyd."""
    runner = (
        "import importlib, sys, unittest\n"
        "from pathlib import Path\n"
        f"stage = Path({str(cython_stage.resolve())!r})\n"
        f"modules = {module_names!r}\n"
        "sys.path.insert(0, str(stage))\n"
        "import kks_missing_mod_resolver\n"
        "for name in modules:\n"
        "    mod = importlib.import_module('kks_missing_mod_resolver.' + name)\n"
        "    path = Path(mod.__file__).resolve()\n"
        "    assert path.suffix.lower() == '.pyd' and path.is_relative_to(stage), (name, str(path))\n"
        f"suite = unittest.defaultTestLoader.discover({str((PROJECT / 'tests').resolve())!r})\n"
        "result = unittest.TextTestRunner(verbosity=1).run(suite)\n"
        "for name in modules:\n"
        "    mod = sys.modules['kks_missing_mod_resolver.' + name]\n"
        "    assert Path(mod.__file__).resolve().suffix.lower() == '.pyd', name\n"
        "assert result.wasSuccessful(), f'Tests failed: {len(result.failures)} failures, {len(result.errors)} errors'\n"
        "print(f'COMPILED_PYD_TESTS_OK: {result.testsRun} tests against {len(modules)} native .pyd modules')\n"
    )
    subprocess.run([str(python_exe), "-X", "utf8", "-B", "-c", runner], cwd=PROJECT, check=True)


def run_pyinstaller(python_exe, cython_stage, build_root, dist_root, hidden_imports):
    work_dir = build_root / "pyinstaller-protected"
    for folder in (work_dir, dist_root):
        if folder.exists():
            shutil.rmtree(folder)
        folder.mkdir(parents=True)

    cmd = [
        str(python_exe), "-X", "utf8", "-B", "-m", "PyInstaller",
        "--noconfirm", "--onedir", "--windowed", "--optimize", "2",
        "--name", "KKS-Mod-Resolver",
        "--paths", str(cython_stage.resolve()),
        "--distpath", str(dist_root.resolve()),
        "--workpath", str(work_dir.resolve()),
        "--specpath", str(work_dir.resolve()),
        "--collect-all", "msgpack",
    ]
    for mod in hidden_imports:
        cmd.extend(["--hidden-import", mod])
    cmd.append(str((cython_stage / "launch_protected.py").resolve()))
    subprocess.run(cmd, cwd=cython_stage, check=True)

    bundle = dist_root / "KKS-Mod-Resolver"
    shutil.copy2(PROJECT / "README.md", bundle / "README.md")
    shutil.copy2(PROJECT / "THIRD_PARTY_NOTICES.md", bundle / "THIRD_PARTY_NOTICES.md")
    docs_dir = bundle / "docs"
    docs_dir.mkdir(exist_ok=True)
    for doc_name in USER_DOCS:
        shutil.copy2(PROJECT / "docs" / doc_name, docs_dir / doc_name)
    subprocess.run([str(python_exe), "-X", "utf8", "-B", str(PROJECT / "tools/collect_licenses.py"), str(bundle)],
                   cwd=PROJECT, check=True)
    return bundle


def verify_pe_x64(path):
    data = path.read_bytes()
    if len(data) < 0x100 or data[:2] != b"MZ":
        return False
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 6 > len(data) or data[pe_offset:pe_offset + 4] != b"PE\x00\x00":
        return False
    machine = struct.unpack_from("<H", data, pe_offset + 4)[0]
    return machine == 0x8664


def audit_bundle(bundle, module_names):
    """Prove zero business .pyc/.py/.c/.pdb files and zero maintainer path leaks."""
    from PyInstaller.archive.readers import CArchiveReader

    exe = bundle / "KKS-Mod-Resolver.exe"
    pkg_dir = bundle / "_internal" / "kks_missing_mod_resolver"
    assert exe.is_file() and pkg_dir.is_dir(), "Missing EXE or compiled package folder"

    pyd_files = {}
    for name in module_names:
        matches = list(pkg_dir.glob(f"{name}.cp312-win_amd64.pyd"))
        assert len(matches) == 1, f"Expected compiled .pyd for {name}, found {matches}"
        assert verify_pe_x64(matches[0]), f"Not a valid x64 PE DLL: {matches[0]}"
        pyd_files[name] = {"file": matches[0].relative_to(bundle).as_posix(),
                           "bytes": matches[0].stat().st_size, "sha256": digest(matches[0])}

    leaked_source = [
        p.relative_to(bundle).as_posix()
        for p in bundle.rglob("*")
        if p.is_file() and "kks_missing_mod_resolver" in p.as_posix()
        and p.suffix.lower() in (".py", ".pyc", ".c", ".h", ".pdb", ".pyx")
    ]
    assert not leaked_source, f"Leaked source/debug files in bundle: {leaked_source}"

    # Inspect embedded CArchive + PYZ-00.pyz inside KKS-Mod-Resolver.exe
    carchive = CArchiveReader(str(exe))
    pyz_app_entries = []
    for entry_name in carchive.toc:
        if entry_name.endswith(".pyz"):
            pyz = carchive.open_embedded_archive(entry_name)
            for mod_name in pyz.toc:
                if mod_name == "kks_missing_mod_resolver" or mod_name.startswith("kks_missing_mod_resolver."):
                    pyz_app_entries.append(mod_name)
    disallowed_pyz = [m for m in pyz_app_entries if m != "kks_missing_mod_resolver"]
    assert not disallowed_pyz, f"Business bytecode leaked into PYZ: {disallowed_pyz}"

    # Check base_library.zip as well
    base_zip = bundle / "_internal" / "base_library.zip"
    base_leaks = []
    if base_zip.is_file():
        with zipfile.ZipFile(base_zip) as z:
            base_leaks = [n for n in z.namelist() if "kks_missing_mod_resolver" in n]
    assert not base_leaks, f"App leaked into base_library.zip: {base_leaks}"

    # Check maintainer paths across text files AND compiled .pyd binaries
    home = Path.home().resolve()
    home_needles = {str(home).encode("utf-8"), home.as_posix().encode("utf-8")}
    personal_hits = []
    for path in sorted(bundle.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(bundle)
        if any(part in FORBIDDEN_PARTS for part in rel.parts) or path.name in FORBIDDEN_NAMES:
            raise ValueError("Disallowed bundle entry: " + rel.as_posix())
        if path.suffix.lower() in (".pyd", ".md", ".txt", ".json", ".terms"):
            raw = path.read_bytes()
            if any(needle in raw for needle in home_needles):
                personal_hits.append(rel.as_posix())
    assert not personal_hits, f"Maintainer path leaked in: {personal_hits}"

    return {
        "schema_version": 1,
        "protection": "cython-native-x64-pyd + pyinstaller-optimize-2",
        "compiled_module_count": len(pyd_files),
        "compiled_modules": pyd_files,
        "pyz_kks_entries": pyz_app_entries,
        "business_pyc_leaked": disallowed_pyz,
        "source_or_pdb_leaked": leaked_source,
        "maintainer_path_hits": personal_hits,
        "runtime_exe_sha256": digest(exe),
    }


def package_tester_zip(bundle, out_dir, version_text, audit):
    out_dir.mkdir(parents=True, exist_ok=False)
    rows = []
    for path in sorted(p for p in bundle.rglob("*") if p.is_file()):
        rel = path.relative_to(bundle)
        rows.append({"path": rel.as_posix(), "bytes": path.stat().st_size, "sha256": digest(path)})

    zip_name = f"KKS-Mod-Resolver-{version_text}-win-x64-protected.zip"
    target = out_dir / zip_name
    folder = "KKS-Mod-Resolver"
    with zipfile.ZipFile(target, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as output:
        for row in rows:
            output.write(bundle / row["path"], f"{folder}/{row['path']}")
        output.writestr(f"{folder}/MANIFEST.json",
                        json.dumps({"schema_version": 1, "files": rows}, ensure_ascii=False, indent=2))
    with zipfile.ZipFile(target) as check:
        if check.testzip():
            raise ValueError("ZIP integrity test failed")
        for row in rows:
            if hashlib.sha256(check.read(f"{folder}/{row['path']}")).hexdigest() != row["sha256"]:
                raise ValueError("ZIP hash mismatch: " + row["path"])

    artifact = {"kind": "windows-x64-protected", "name": zip_name, "bytes": target.stat().st_size,
                "sha256": digest(target), "files": len(rows)}
    manifest = {
        "schema_version": 1,
        "version": version_text,
        "target": "Windows 10/11 x86-64",
        "protection": audit["protection"],
        "compiled_module_count": audit["compiled_module_count"],
        "artifacts": [artifact],
        "runtime_exe_sha256": audit["runtime_exe_sha256"],
        "includes_source_archive": False,
        "includes_internal_dev_docs": False,
        "includes_personal_state": False,
        "includes_original_or_decompiled_program": False,
        "runtime_code_signed": False,
        "hard_expiry_enabled": False,
        "remote_publication": False,
    }
    (out_dir / "release.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "protection-audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "SHA256SUMS.txt").write_text(f"{artifact['sha256']}  {artifact['name']}\n", encoding="ascii")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="New release output directory")
    parser.add_argument("--version-suffix", default="-beta", help="Version suffix shown in beta window title")
    parser.add_argument("--skip-tests", action="store_true", help="Skip compiled .pyd unit test run (not recommended)")
    args = parser.parse_args()

    base_version = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    version_text = base_version + args.version_suffix
    module_names = sorted(p.stem for p in SRC_PKG.glob("*.py") if p.stem != "__init__")
    hidden_imports = discover_hidden_imports(SRC_PKG)
    build_root = PROJECT / "build" / "protected"
    dist_root = PROJECT / "dist" / "protected"

    print(f"[1/5] Compiling {len(module_names)} modules to native x64 .pyd (version {version_text})...")
    cython_stage = compile_cython(Path(sys.executable), build_root, module_names, version_text)

    if not args.skip_tests:
        print(f"[2/5] Running full unittest suite directly against {len(module_names)} compiled .pyd binaries...")
        test_compiled_modules(Path(sys.executable), cython_stage, module_names)

    print(f"[3/5] Packaging with PyInstaller (--optimize 2, {len(hidden_imports)} hidden imports)...")
    bundle = run_pyinstaller(Path(sys.executable), cython_stage, build_root, dist_root, hidden_imports)

    print("[4/5] Auditing EXE/PYZ bytecode, PE headers, and path hygiene...")
    audit = audit_bundle(bundle, module_names)

    print(f"[5/5] Writing tester portable release to {args.out}...")
    manifest = package_tester_zip(bundle, args.out, version_text, audit)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
