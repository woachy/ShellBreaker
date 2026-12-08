"""页头/分组标题雾面底板容器：仅在存在 header_plate_surface 时启用半透明衬底与内边距。

非自定义壁纸主题下保持 zero-padding、zero-border 透明容器，确保各页面标题左缘 X 坐标
与非壁纸主题下的既有排版 100% 一致。
"""
from __future__ import annotations

import weakref

from PySide6.QtWidgets import QFrame, QWidget

from ui.theme.theme_manager import get_current_theme, get_theme_notifier, repolish


class HeaderPlate(QFrame):
    """自适应主题的页头（或分组标题）托底卡片容器。"""

    def __init__(self, parent: QWidget | None = None, *, section: bool = False):
        super().__init__(parent)
        self._section = bool(section)
        self._plated_margins = (12, 8, 12, 8) if self._section else (16, 10, 16, 12)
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
        is_plated = surface not in ("", "transparent", "#00000000")
        target_prop = "true" if is_plated else "false"
        if self.property("plated") != target_prop:
            self.setProperty("plated", target_prop)
            repolish(self)
        lay = self.layout()
        if lay is not None:
            margins = self._plated_margins if is_plated else (0, 0, 0, 0)
            if lay.contentsMargins().left() != margins[0] or lay.contentsMargins().top() != margins[1]:
                lay.setContentsMargins(*margins)
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802
        self.sync_plate()
        super().showEvent(event)
