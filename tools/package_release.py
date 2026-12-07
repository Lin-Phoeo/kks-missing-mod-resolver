"""Package only the independent source and the built runtime, with file hashes."""
import argparse
import hashlib
import json
from pathlib import Path
import tomllib
import zipfile

PROJECT = Path(__file__).resolve().parents[1]
SOURCE_FILES = (".gitignore", "LICENSE", "launch.py", "Open-Mod-Resolver.cmd", "pyproject.toml", "README.md",
                "THIRD_PARTY_NOTICES.md", "requirements-build.txt", "requirements-build.lock")
SOURCE_DIRS = ("src", "tests", "tools", "docs")
RUNTIME_ROOTS = {"KKS-Mod-Resolver.exe", "_internal", "docs", "licenses", "README.md", "THIRD_PARTY_NOTICES.md"}
FORBIDDEN_PARTS = {".git", ".venv", ".venv-build", "__pycache__", "private-reference", "records", "evidence", "reports", ".env"}
FORBIDDEN_NAMES = {"settings.json", "settings.previous.json", "scan-cache.json", "KK_MMManager.exe"}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inspect_files(root, paths):
    rows = []
    for path in sorted(paths):
        rel = path.relative_to(root)
        if any(part in FORBIDDEN_PARTS for part in rel.parts) or path.name in FORBIDDEN_NAMES:
            raise ValueError("Disallowed release entry: " + rel.as_posix())
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("Release entry leaves its source root: " + rel.as_posix())
        rows.append({"path": rel.as_posix(), "bytes": path.stat().st_size, "sha256": digest(path)})
    return rows


def archive(root, rows, target, folder):
    with zipfile.ZipFile(target, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as output:
        for row in rows:
            output.write(root / row["path"], folder + "/" + row["path"])
        output.writestr(folder + "/MANIFEST.json", json.dumps({"schema_version": 1, "files": rows}, ensure_ascii=False, indent=2))
    with zipfile.ZipFile(target) as check:
        if check.testzip():
            raise ValueError("ZIP verification failed")
        for row in rows:
            if hashlib.sha256(check.read(folder + "/" + row["path"])).hexdigest() != row["sha256"]:
                raise ValueError("ZIP content hash mismatch: " + row["path"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    version = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    source = [PROJECT / name for name in SOURCE_FILES]
    for name in SOURCE_DIRS:
        source.extend(p for p in (PROJECT / name).rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")
    source_rows = inspect_files(PROJECT, source)
    runtime = PROJECT / "dist/KKS-Mod-Resolver"
    if {p.name for p in runtime.iterdir()} != RUNTIME_ROOTS:
        raise ValueError("Runtime top-level entries differ from the release allowlist")
    runtime_rows = inspect_files(runtime, [p for p in runtime.rglob("*") if p.is_file()])
    args.out.mkdir(parents=True, exist_ok=False)
    prefix = "KKS-Mod-Resolver-" + version
    outputs = []
    for kind, root, rows, suffix, folder in (("windows-x64", runtime, runtime_rows, "win-x64", "KKS-Mod-Resolver"),
                                            ("source", PROJECT, source_rows, "source", prefix + "-source")):
        path = args.out / (prefix + "-" + suffix + ".zip")
        archive(root, rows, path, folder)
        outputs.append({"kind": kind, "name": path.name, "bytes": path.stat().st_size, "sha256": digest(path), "files": len(rows)})
    manifest = {"schema_version": 1, "version": version, "target": "Windows 10/11 x86-64",
                "artifacts": outputs, "runtime_exe_sha256": digest(runtime / "KKS-Mod-Resolver.exe"),
                "includes_personal_state": False, "includes_original_or_decompiled_program": False,
                "runtime_code_signed": False, "remote_publication": False}
    (args.out / "release.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.out / "SHA256SUMS.txt").write_text("".join(row["sha256"] + "  " + row["name"] + "\n" for row in outputs), encoding="ascii")
    print(json.dumps(manifest, ensure_ascii=False))


if __name__ == "__main__":
    main()
