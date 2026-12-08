"""页头雾面底板容器：仅在存在 header_plate_surface 时为页面大标题启用半透明衬底与内边距。

- 页面大标题（``section=False``，``QFrame#HeaderPlate``）：在自定义壁纸等配置了
  ``header_plate_surface`` 的主题下启用雾面底板与 ``(16, 10, 16, 12)`` 内边距；
- 设置页分组子标题（``section=True``，``QFrame#SectionHeaderPlate``）：全主题保持
  zero-padding、zero-border 透明无框裸标题，确保左缘与下方设置卡片左外缘严格平齐。
"""
from __future__ import annotations

import weakref

from PySide6.QtWidgets import QFrame, QWidget

from ui.theme.theme_manager import get_current_theme, get_theme_notifier, repolish


class HeaderPlate(QFrame):
    """自适应主题的页头托底卡片容器（section=True 时恒为透明无框容器）。"""

    def __init__(self, parent: QWidget | None = None, *, section: bool = False):
        super().__init__(parent)
        self._section = bool(section)
        self._plated_margins = (0, 0, 0, 0) if self._section else (16, 10, 16, 12)
        self.setObjectName("SectionHeaderPlate" if self._section else "HeaderPlate")
        self.setProperty("plated", "false")
        self._bind_theme_notifier()

    def _bind_theme_notifier(self) -> None:
        plate_ref = weakref.ref(self)

        def _on_theme(_mode: str) -> None:
            inst = plate_ref()
            if inst is None:
                try:
                    get_theme_notifier().theme_changed.disconnect(_on_theme)
                except (RuntimeError, TypeError):
                    pass
                return
            try:
                inst.sync_plate()
            except RuntimeError:
                pass

        self._theme_cb = _on_theme
        get_theme_notifier().theme_changed.connect(self._theme_cb)

    def sync_plate(self) -> None:
        theme = get_current_theme()
        surface = str(getattr(theme, "header_plate_surface", "transparent") or "transparent").strip().lower()
        is_plated = (not self._section) and (surface not in ("", "transparent", "#00000000"))
        target_prop = "true" if is_plated else "false"
        if self.property("plated") != target_prop:
            self.setProperty("plated", target_prop)
            repolish(self)
        lay = self.layout()
        if lay is not None:
            margins = self._plated_margins if is_plated else (0, 0, 0, 0)
            if (
                lay.contentsMargins().left() != margins[0]
                or lay.contentsMargins().top() != margins[1]
                or lay.contentsMargins().right() != margins[2]
                or lay.contentsMargins().bottom() != margins[3]
            ):
                lay.setContentsMargins(*margins)
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802
        self.sync_plate()
        super().showEvent(event)
