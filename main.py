"""
便捷解压 (ShellBreaker) — 程序入口
负责全局日志配置、异常兜底、样式加载，启动主窗口。
"""
import sys
import os
import logging
import logging.handlers
import re
import traceback
from pathlib import Path
from typing import Optional

try:
    from core.version import __version__
except ImportError:
    __version__ = "1.3.0"

# --------------- 路径常量（无顶层磁盘/全局副作用） ---------------
if getattr(sys, "frozen", False):
    APP_ROOT = Path(sys.executable).parent
else:
    APP_ROOT = Path(__file__).resolve().parent

_BASE_DIR = APP_ROOT

# --------------- 资源目录解析 ---------------
# PyInstaller 单文件模式（onefile）下，datas 会解包到临时目录 sys._MEIPASS；
# onedir / 源码模式下资源就在项目 assets 目录。两者都探测，保证任意打包方式都能加载。
if getattr(sys, "frozen", False):
    _ASSET_DIRS = [
        Path(getattr(sys, "_MEIPASS", "")) / "assets",
        APP_ROOT / "assets",
    ]
else:
    _ASSET_DIRS = [APP_ROOT / "assets"]


def _find_asset(filename: str):
    for d in _ASSET_DIRS:
        p = d / filename
        if p.exists():
            return p
    return None


LOG_DIR = APP_ROOT / "logs"
LOG_FILE = LOG_DIR / "app.log"
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"

logger = logging.getLogger("ShellBreaker")
_hooks_initialized = False


class _LogFormatter(logging.Formatter):
    """文件名、路径和异常文本也可能带有显式密码提示。只改写最终日志。"""

    _hint = re.compile(
        r"((?:密码|密碼|解压码|解壓碼|提取码|提取碼|password|passwd|pwd)"
        r"[】\]]?[ \t]*[:：=][ \t]*)[^\r\n]+",
        re.IGNORECASE,
    )

    def format(self, record: logging.LogRecord) -> str:
        # 密码可包含空格和标点，匹配到明确标记后遮住该行余下内容。
        return self._hint.sub(r"\1***", super().format(record))


# --------------- 全局防崩溃兜底 ---------------
def _global_exception_hook(exc_type, exc_value, exc_tb):
    """捕获所有未处理的异常，写入日志并弹窗，绝不允许主程序闪退。"""
    tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    logger.critical(f"未捕获的异常:\n{tb_text}")

    # 如果已有 QApplication 实例，弹窗提示
    from PySide6.QtWidgets import QApplication, QMessageBox

    app = QApplication.instance()
    if app is not None:
        QMessageBox.critical(
            None,
            "严重错误",
            f"程序发生未预期的错误，已记录到日志文件。\n\n{tb_text[-500:]}",
            QMessageBox.StandardButton.Ok,
        )
    else:
        # 兜底：标准错误输出
        print(f"[FATAL] 未捕获异常:\n{tb_text}", file=sys.stderr)


def setup_logging_and_hooks() -> None:
    """初始化日志目录、全局 logging 配置与未捕获异常兜底钩子（仅在主进程启动时调用）。"""
    global _hooks_initialized
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if not _hooks_initialized:
        handlers: list[logging.Handler] = [
            logging.handlers.RotatingFileHandler(
                LOG_FILE,
                maxBytes=5 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            ),
        ]
        if sys.stdout is not None:
            handlers.append(logging.StreamHandler(sys.stdout))

        formatter = _LogFormatter(LOG_FORMAT, LOG_DATEFMT)
        for handler in handlers:
            handler.setFormatter(formatter)
        logging.basicConfig(
            level=logging.DEBUG,
            handlers=handlers,
        )
        _hooks_initialized = True
    sys.excepthook = _global_exception_hook


_CLI_VALUE_FLAGS = frozenset({"--wait-pids", "--target"})


def extract_cli_paths(argv: list[str]) -> list[str]:
    """从命令行参数提取有效路径列表（跳过 argv[0]、空白参数、选项及带值内部更新选项的参数）。"""
    paths: list[str] = []
    seen: set[str] = set()
    tokens = argv[1:] if len(argv) > 1 else []
    i = 0
    while i < len(tokens):
        text = str(tokens[i] or "").strip()
        if not text:
            i += 1
            continue
        if text in _CLI_VALUE_FLAGS:
            i += 2
            continue
        if text.startswith("-"):
            i += 1
            continue
        if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
            text = text[1:-1].strip()
        if not text or text.startswith("-"):
            i += 1
            continue
        normalized = os.path.abspath(os.path.expanduser(text))
        key = os.path.normcase(normalized)
        if key not in seen:
            seen.add(key)
            paths.append(normalized)
        i += 1
    return paths


# --------------- 启动入口 ---------------
def main(argv: Optional[list[str]] = None) -> int:
    args = sys.argv if argv is None else list(argv)

    # 1. 轻量级 --version 快路径：不初始化日志、不创建 QApplication
    if "--version" in args[1:]:
        if sys.stdout is not None:
            print(__version__, flush=True)
        return 0

    # 2. 自更新替换自举模式：在初始化日志与单实例 IPC 之前执行
    if "--apply-update" in args[1:]:
        from core.updater import run_cli_apply_update
        return int(run_cli_apply_update(args[1:]))

    # 3. 更新后等待旧进程彻底退出与残留 *.exe.old 静默清理（必须在打开 app.log 和 IPC 管道前完成）
    from core.updater import (
        cleanup_stale_update_files,
        parse_updater_startup_args,
        wait_for_pids_exit,
    )

    wait_pids, cleanup_old, args = parse_updater_startup_args(args)
    if wait_pids:
        wait_for_pids_exit(wait_pids, timeout_sec=15.0)
    cleanup_stale_update_files(retries=4 if cleanup_old else 1)

    # 版本预检和更新替换进程无需构造界面或加载 QtWidgets。
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    setup_logging_and_hooks()

    frozen = bool(getattr(sys, "frozen", False))
    pid = os.getpid()
    ppid = os.getppid()
    logger.info("=" * 50)
    logger.info(
        f"便捷解压 (ShellBreaker) v{__version__} 启动 "
        f"(frozen={frozen}, pid={pid}, ppid={ppid})"
    )
    logger.info(f"日志文件: {LOG_FILE}")

    # 启动自愈：还原异常中断遗留的伪装重命名文件
    try:
        from core.sandbox import recover_interrupted_renames
        recovered = recover_interrupted_renames()
        if recovered > 0:
            logger.info(f"启动自愈：已还原 {recovered} 个异常中断的伪装重命名文件")
    except Exception as e:
        logger.warning(f"启动自愈检查异常（已忽略，不影响程序启动）: {e}")

    # 高 DPI 支持
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    app = QApplication(args)
    app.setApplicationName("便捷解压")
    app.setApplicationVersion(__version__)

    # ---------- 命令行参数解析与单实例 IPC 转发 ----------
    cli_paths = extract_cli_paths(args)
    from core.system_integration import SingleInstanceBridge

    bridge = SingleInstanceBridge()
    if bridge.try_forward_to_existing(cli_paths):
        logger.info("已将请求转发至运行中的 ShellBreaker 实例，当前进程退出")
        return 0
    bridge.start_server()
    app.aboutToQuit.connect(bridge.stop_server)
    app.setProperty("single_instance_bridge", bridge)

    # ---------- 加载全局主题与样式 (V2 Fluent) ----------
    from ui.theme.theme_manager import ensure_theme
    ensure_theme(app)

    # ---------- 设置应用图标 ----------
    icon_path = _find_asset("app_icon.png")
    if icon_path is not None:
        app.setWindowIcon(QIcon(str(icon_path)))
        logger.info(f"应用图标已加载: {icon_path}")

    # 延迟导入主窗口，避免循环依赖
    from ui.main_window import MainWindow

    window = MainWindow()
    if hasattr(window, "set_single_instance_bridge"):
        window.set_single_instance_bridge(bridge)
    bridge.paths_received.connect(window.enqueue_cli_paths)
    window.show()

    if cli_paths:
        QTimer.singleShot(0, lambda: window.enqueue_cli_paths(cli_paths))

    logger.info("主窗口已显示")
    return int(app.exec())


if __name__ == "__main__":
    sys.exit(main())
