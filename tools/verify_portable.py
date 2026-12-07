"""Probe the shipped Windows EXE with a relocated bundle and a clean environment.

The driver needs Python and Pillow; the launched EXE receives neither from PATH.
Use inspect to capture only the owned app, and close to send WM_CLOSE.
No real game folders are used.
"""
import argparse
import ctypes
from ctypes import wintypes as wt
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

PROJECT = Path(__file__).resolve().parents[1]
USER32 = ctypes.WinDLL("user32", use_last_error=True)
USER32.GetWindowTextW.argtypes = (wt.HWND, wt.LPWSTR, ctypes.c_int)
USER32.GetClassNameW.argtypes = (wt.HWND, wt.LPWSTR, ctypes.c_int)
USER32.GetWindowThreadProcessId.argtypes = (wt.HWND, ctypes.POINTER(wt.DWORD))
USER32.GetWindowRect.argtypes = (wt.HWND, ctypes.POINTER(wt.RECT))
USER32.GetClientRect.argtypes = (wt.HWND, ctypes.POINTER(wt.RECT))
USER32.PostMessageW.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
USER32.IsWindowVisible.argtypes = (wt.HWND,)
CALLBACK = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
KERNEL32.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
KERNEL32.OpenProcess.restype = wt.HANDLE
KERNEL32.CloseHandle.argtypes = (wt.HANDLE,)
KERNEL32.QueryFullProcessImageNameW.argtypes = (wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD))
KERNEL32.GetExitCodeProcess.argtypes = (wt.HANDLE, ctypes.POINTER(wt.DWORD))


def save(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def identity(pid):
    handle = KERNEL32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        length = wt.DWORD(32768)
        value = ctypes.create_unicode_buffer(length.value)
        if not KERNEL32.QueryFullProcessImageNameW(handle, 0, value, ctypes.byref(length)):
            error = ctypes.get_last_error()
            code = wt.DWORD()
            if KERNEL32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259:
                return None
            raise ctypes.WinError(error)
        return str(Path(value.value).resolve())
    finally:
        KERNEL32.CloseHandle(handle)


def windows(pid):
    result = []

    @CALLBACK
    def visit(hwnd, _):
        owner = wt.DWORD()
        USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and USER32.IsWindowVisible(hwnd):
            title, kind = ctypes.create_unicode_buffer(512), ctypes.create_unicode_buffer(256)
            USER32.GetWindowTextW(hwnd, title, 512)
            USER32.GetClassNameW(hwnd, kind, 256)
            rect, client = wt.RECT(), wt.RECT()
            USER32.GetWindowRect(hwnd, ctypes.byref(rect))
            USER32.GetClientRect(hwnd, ctypes.byref(client))
            result.append({"hwnd": hwnd, "title": title.value, "class": kind.value,
                           "rect": [rect.left, rect.top, rect.right, rect.bottom],
                           "client": [client.right, client.bottom]})
        return True
    USER32.EnumWindows(visit, 0)
    return result


def main():
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "start", "inspect", "scan", "close"))
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--fixture", action="store_true")
    parser.add_argument("--report", type=Path, help="Open an existing synthetic report in the shipped EXE")
    parser.add_argument("--tag", default="probe")
    args = parser.parse_args()
    out = args.out.resolve()
    if args.action == "prepare":
        if not args.bundle or not (args.bundle / "KKS-Mod-Resolver.exe").is_file():
            parser.error("--bundle must contain the built EXE")
        out.mkdir(parents=True, exist_ok=False)
        bundle = out / "搬迁 空格路径" / "Application"
        shutil.copytree(args.bundle, bundle)
        profile = out / "全新用户 Portable"
        for folder in ("AppData/Roaming", "AppData/Local", "Temp", "Working Directory"):
            (profile / folder).mkdir(parents=True)
        sys.path[:0] = [str(PROJECT / "src"), str(PROJECT / "tests")]
        from test_core import png, character, extended, pack
        from test_catalog_downloads import zip_bytes
        game, library = out / "合成游戏 KKS", out / "资料 包"
        for folder in ("mods", "UserData/chara", "UserData/coordinate", "UserData/studio/scene"):
            (game / folder).mkdir(parents=True)
        library.mkdir()
        card = game / "UserData/chara/合成角色.png"
        card.write_bytes(png() + character(extended({"info": [pack({"ModID": guid}) for guid in ("portable.installed", "portable.library")]})))
        (game / "mods/已安装.zipmod").write_bytes(zip_bytes("portable.installed"))
        (library / "待安装.zipmod").write_bytes(zip_bytes("portable.library"))
        config = {"bundle": str(bundle), "exe": str(bundle / "KKS-Mod-Resolver.exe"),
                  "profile": str(profile), "game": str(game), "library": str(library), "card": str(card),
                  "exe_sha256": sha(bundle / "KKS-Mod-Resolver.exe"), "card_sha256": sha(card)}
        save(out / "fixture.json", config)
        print(json.dumps(config, ensure_ascii=False))
        return
    config = json.loads((out / "fixture.json").read_text(encoding="utf-8"))
    if args.action == "start":
        previous = out / "active.json"
        if previous.exists():
            old = json.loads(previous.read_text(encoding="utf-8"))
            if identity(old["pid"]) == config["exe"]:
                raise RuntimeError("Owned process is still running")
        profile = Path(config["profile"])
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "COMSPEC", "SYSTEMDRIVE") if key in os.environ}
        env.update(PATH=str(Path(os.environ["SystemRoot"]) / "System32"),
                   APPDATA=str(profile / "AppData/Roaming"), LOCALAPPDATA=str(profile / "AppData/Local"),
                   USERPROFILE=str(profile), USERNAME="PortableTest", USERDOMAIN="LOCAL",
                   TEMP=str(profile / "Temp"), TMP=str(profile / "Temp"))
        args_exe = [config["exe"]]
        if args.fixture:
            args_exe += ["--cards", config["card"], "--mods", str(Path(config["game"]) / "mods"), "--library", config["library"]]
        if args.report:
            args_exe += ["--report", str(args.report.resolve())]
        proc = subprocess.Popen(args_exe, cwd=profile / "Working Directory", env=env)
        value = {"pid": proc.pid, "exe": config["exe"], "arguments": args_exe[1:], "environment": env,
                 "tools_on_path": {name: shutil.which(name, path=env["PATH"]) for name in ("python", "python3", "py", "node", "git", "codex", "uv")}}
        save(out / "active.json", value)
        save(out / (args.tag + "-launch.json"), value)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("EXE exited at startup: " + str(proc.returncode))
            if any(w["title"].startswith("KKS ") for w in windows(proc.pid)):
                print(json.dumps(value, ensure_ascii=False))
                return
            time.sleep(.1)
        raise TimeoutError("No app window")
    active = json.loads((out / "active.json").read_text(encoding="utf-8"))
    if identity(active["pid"]) != config["exe"]:
        raise RuntimeError("Owned EXE identity no longer matches")
    rows = windows(active["pid"])
    window = next(w for w in rows if w["title"].startswith("KKS "))
    hwnd = window["hwnd"]
    if args.action == "scan":
        state = Path(config["profile"]) / "AppData/Roaming/KKSModResolver"
        previous = set((state / "history").glob("*.json"))
        USER32.PostMessageW(hwnd, 0x0100, 0x74, 0)
        USER32.PostMessageW(hwnd, 0x0101, 0x74, 0)
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            reports = set((state / "history").glob("*.json")) - previous
            if reports:
                path = max(reports, key=lambda p: p.stat().st_mtime)
                report = json.loads(path.read_text(encoding="utf-8"))
                expected = {"portable.installed": "installed", "portable.library": "local_available"}
                actual = {r["guid"]: r["status"] for r in report["results"]}
                if actual != expected or report.get("cancelled"):
                    raise AssertionError("Shipped EXE scan differs: " + str(actual))
                if [Path(c["path"]).resolve() for c in report["cards"]] != [Path(config["card"]).resolve()]:
                    raise AssertionError("Scan did not use the supplied fixture card")
                save(out / (args.tag + "-scan.json"), {"pid": active["pid"], "exe_sha256": sha(config["exe"]),
                    "report": str(path), "report_sha256": sha(path), "results": actual,
                    "input": "native F5; card supplied to EXE command line", "source_scan_called": False,
                    "explorer_drop_verified": False})
                print(json.dumps({"report": str(path), "results": actual}, ensure_ascii=False))
                return
            if identity(active["pid"]) != config["exe"]:
                raise RuntimeError("Owned EXE exited during scan")
            time.sleep(.1)
        raise TimeoutError("Shipped EXE did not produce a new scan report")
    elif args.action == "inspect":
        from PIL import ImageGrab
        ImageGrab.grab(window=hwnd).save(out / (args.tag + ".png"))
        save(out / (args.tag + "-windows.json"), rows)
        print(json.dumps(rows, ensure_ascii=False))
    else:
        USER32.PostMessageW(hwnd, 0x0010, 0, 0)
        deadline = time.monotonic() + 20
        while identity(active["pid"]) == config["exe"] and time.monotonic() < deadline:
            time.sleep(.1)
        if identity(active["pid"]) == config["exe"]:
            raise TimeoutError("Owned app did not close normally")
        save(out / (args.tag + "-closed.json"), {"pid": active["pid"], "normal_close": True, "force_terminated": False})
        print("Owned app closed normally")


if __name__ == "__main__":
    main()
