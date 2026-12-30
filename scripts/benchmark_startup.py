"""Compare two Windows onefile builds using synthetic portable data and a real ZIP."""
import argparse
import ctypes as ct
from ctypes import wintypes as wt
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import tempfile
import time
import zipfile


def check_idle():
    # Both builds share the production IPC name. Never forward a test archive.
    subprocess.run([
        "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
        r"$ErrorActionPreference='Stop'; if ((Get-Process ShellBreaker -ErrorAction SilentlyContinue)"
        r" -or ([IO.Directory]::GetFiles('\\.\pipe\') -match 'ShellBreaker_SingleInstance_IPC_v1'))"
        r" { throw 'Close ShellBreaker before benchmarking' }",
    ], check=True)


def child_start_ms(pid, epoch):
    """The onefile parent extracts the bundle before creating the GUI process."""
    kernel = ct.windll.kernel32
    kernel.OpenProcess.restype = wt.HANDLE
    handle = wt.HANDLE(kernel.OpenProcess(0x1000, False, pid))
    if not handle:
        raise ct.WinError()
    try:
        stamps = [ct.c_ulonglong() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ct.byref(v) for v in stamps)):
            raise ct.WinError()
        return round((stamps[0].value / 10_000_000 - 11_644_473_600 - epoch) * 1000)
    finally:
        kernel.CloseHandle(handle)


def close_window(pid):
    user = ct.windll.user32

    @ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def visit(hwnd, _):
        owner = wt.DWORD()
        hwnd = wt.HWND(hwnd)
        user.GetWindowThreadProcessId(hwnd, ct.byref(owner))
        if owner.value == pid:
            rect = wt.RECT()
            user.GetClientRect(hwnd, ct.byref(rect))
            if rect.right > 700 and rect.bottom > 400:
                user.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        return True

    user.EnumWindows(visit, 0)


def measure(directory, count, index):
    check_idle()
    data = directory / "data"
    data.mkdir(exist_ok=True)
    config = dict(default_engine="7zip", auto_check_update=False, enable_watch_folder=False,
                  output_mode="custom", custom_output_path=str(directory / "out"),
                  delete_source_mode="keep", auto_confirm_extract=True)
    (data / "config.json").write_text(json.dumps(config), "utf8")
    records = [dict(id=str(i), timestamp="2026-01-01 12:00:00", filename=f"{i}.zip",
                    src_path=str(directory / f"{i}.zip"), status="成功", engine="7-Zip")
               for i in range(count)]
    history = data / "history.json"
    history.write_text(json.dumps(records), "utf8")
    archive = directory / f"sample-{index}.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("payload.txt", "startup")
    log = directory / "logs/app.log"
    offset = log.stat().st_size if log.exists() else 0
    startup = subprocess.STARTUPINFO()
    startup.dwFlags = subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 0
    env = dict(os.environ, LOCALAPPDATA=str(directory / "local"))
    env.pop("QT_QPA_PLATFORM", None)
    epoch = time.time()
    start = time.perf_counter()
    proc = subprocess.Popen([directory / "ShellBreaker.exe", archive], cwd=directory,
                            env=env, startupinfo=startup)
    times = {}
    pid = None
    try:
        while time.perf_counter() - start < 60 and proc.poll() is None:
            text = log.read_bytes()[offset:].decode("utf8", "ignore") if log.exists() else ""
            now = round((time.perf_counter() - start) * 1000)
            if pid is None:
                match = re.search(r"frozen=True, pid=(\d+), ppid=" + str(proc.pid) + r"\)", text)
                if match:
                    pid = int(match[1])
                    times["child"] = child_start_ms(pid, epoch)
                    times["log"] = now
            if "主窗口已显示" in text:
                times.setdefault("show", now)
            if "CLI/IPC 入队完成，共接收 1 个有效路径" in text:
                times.setdefault("accepted", now)
                try:
                    latest = json.loads(history.read_text("utf8"))[0]
                except (OSError, ValueError, IndexError):
                    latest = {}
                if latest.get("src_path") == str(archive):
                    if latest["status"] != "成功" or not archive.exists():
                        raise RuntimeError("Extraction or source retention failed")
                    output = directory / "out" / archive.stem / "payload.txt"
                    if output.read_bytes() != b"startup":
                        raise RuntimeError("Unexpected ZIP contents")
                    if pid and "show" in times:
                        return times
            time.sleep(0.01)
        raise RuntimeError(f"Startup or delivery failed in {directory}")
    finally:
        if pid and proc.poll() is None:
            close_window(pid)
            if proc.wait(timeout=20) != 0:
                raise RuntimeError("Abnormal exit after delivery")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--history", type=int, choices=range(501), metavar="0..500", default=0)
    args = parser.parse_args()
    if os.name != "nt" or args.runs < 1:
        parser.error("Requires Windows and a positive run count")
    root = Path(tempfile.mkdtemp(prefix="sb-startup-"))
    print("Isolated fixtures and results:", root, flush=True)
    samples = {"A": [], "B": []}
    for name, source in zip(samples, [args.baseline, args.candidate]):
        (root / name).mkdir()
        shutil.copy2(source, root / name / "ShellBreaker.exe")
        print(name, source.stat().st_size, "bytes")
    for index in range(args.runs):
        for name in ("AB" if index % 2 == 0 else "BA"):
            result = measure(root / name, args.history, index)
            samples[name].append(result)
            print(name, index + 1, result, flush=True)
            (root / "samples.json").write_text(json.dumps(samples), "utf8")
    for name, runs in samples.items():
        for stage in ("child", "log", "show", "accepted"):
            values = sorted(run[stage] for run in runs)
            print(name, stage, "median / P90 (ms)", statistics.median(values),
                  values[math.ceil(len(values) * 0.9) - 1])


if __name__ == "__main__":
    main()
