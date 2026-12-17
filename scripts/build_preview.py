"""Build a local Windows preview without changing the release executable or user PATH."""
import os
from pathlib import Path
import subprocess
import sys


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("ShellBreaker requires Windows")
    root = Path(__file__).resolve().parents[1]
    system = Path(os.environ["SystemRoot"])
    # 仅允许构建子进程从 Python 和 Windows 目录发现 DLL，避免误收其他工具的依赖。
    search = [Path(sys.executable).parent, Path(sys.base_prefix), system / "System32", system]
    env = dict(os.environ, PATH=os.pathsep.join(map(str, search)))
    dist = root / "dist" / "preview"
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm",
         "--log-level", "WARN", "--distpath", dist,
         "--workpath", root / "build" / "preview", "ShellBreaker.spec"],
        cwd=root, env=env, check=True,
    )
    exe = dist / "ShellBreaker.exe"
    version = subprocess.check_output(
        [exe, "--version"], cwd=dist, env=env, text=True, timeout=60
    ).strip()
    expected = subprocess.check_output(
        [sys.executable, "-c", "from core.version import __version__; print(__version__)"],
        cwd=root, text=True,
    ).strip()
    if version != expected:
        raise SystemExit(f"Version mismatch: {version!r} != {expected!r}")
    print(f"{exe}  v{version}  {exe.stat().st_size:,} bytes")


if __name__ == "__main__":
    main()
