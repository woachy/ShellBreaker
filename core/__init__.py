# core package — 核心业务逻辑（多线程调度、沙箱管理、引擎解压机制、管线控制）
__all__ = ["ExtractionPipeline", "TaskQueue"]


def __getattr__(name: str):
    """保留包级导出，读取 core.version 时无需加载调度器和 Qt。"""
    if name == "ExtractionPipeline":
        from core.pipeline import ExtractionPipeline

        return ExtractionPipeline
    if name == "TaskQueue":
        from core.task_queue import TaskQueue

        return TaskQueue
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | set(__all__))
