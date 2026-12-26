"""旧版自更新可能复用即将删除的解包目录，须先于 Qt 运行。"""
import os
import sys


def _restart_inherited_update():
    args = sys.argv[1:]
    if "--cleanup-old" not in args or "--wait-pids" not in args:
        return
    # 旧版直接启动时父进程在等待名单里。独立解包后的父进程是
    # 新引导进程，不在旧名单中，因此只转发一次。
    index = args.index("--wait-pids") + 1
    if index >= len(args) or str(os.getppid()) not in args[index].split(","):
        return

    import subprocess

    subprocess.Popen(
        [sys.executable, *args],
        env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
        close_fds=True,
    )
    os._exit(0)


_restart_inherited_update()
