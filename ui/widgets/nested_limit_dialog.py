from __future__ import annotations

import html

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QWidget

from ui.widgets.content_dialog import ContentDialog


class NestedLimitConfirmDialog(ContentDialog):
    """V2 Fluent 三态嵌套解压确认弹窗：继续解压 / 停止并保留当前产物 / 彻底取消任务。"""

    def __init__(self, filename: str, total_extract_count: int, parent: QWidget | None = None):
        safe_name = html.escape(str(filename or "未知文件"))
        count = int(total_extract_count)
        message = (
            f"文件 <b>{safe_name}</b> 已累计完成 <b>{count}</b> 次有效解压，"
            f"且下一层仍存在待解压压缩包。<br>"
            f"选择「继续解压」将重置本轮计数并继续向下拆解；"
            f"选择「停止并保留当前产物」将交付目前已解出的内容。"
        )
        super().__init__(
            title="检测到连续多层嵌套解压",
            message="",
            width=520,
            parent=parent,
            confirm_text="继续解压",
            cancel_text="停止并保留当前产物",
        )
        # Esc 或关闭窗口安全默认保留当前已解产物，避免误丢数据
        self.explicit_choice = False
        self._choice: str = "stop_keep"

        self.message_label.setTextFormat(Qt.TextFormat.RichText)
        self.message_label.setText(message)
        self.message_label.setVisible(True)

        # 醒目摘要提示条
        info_bar = QFrame(self.card)
        info_bar.setObjectName("InfoBar")
        info_bar.setProperty("severity", "warning")
        info_lay = QHBoxLayout(info_bar)
        info_lay.setContentsMargins(12, 8, 12, 8)
        info_lay.setSpacing(8)
        summary_lbl = QLabel(
            f"当前任务：{filename or '未知文件'}（已完成 {count} 次解压）",
            info_bar,
        )
        summary_lbl.setWordWrap(True)
        info_lay.addWidget(summary_lbl, 1)
        self.body_layout.addWidget(info_bar)

        # 三态按钮：左侧危险动作「彻底取消任务」，右侧「停止并保留当前产物」与主按钮「继续解压」
        self.btn_continue = self.btn_confirm
        self.btn_stop_keep = self.btn_cancel

        self.btn_cancel_task = QPushButton("彻底取消任务", self.card)
        self.btn_cancel_task.setObjectName("DangerSubtle")
        self.btn_cancel_task.setCursor(Qt.CursorShape.PointingHandCursor)

        card_layout = self.card.layout()
        if card_layout is not None and card_layout.count() > 0:
            btn_row_item = card_layout.itemAt(card_layout.count() - 1)
            btn_row = btn_row_item.layout() if btn_row_item is not None else None
            if btn_row is not None:
                btn_row.insertWidget(0, self.btn_cancel_task)

        self.btn_continue.clicked.disconnect()
        self.btn_stop_keep.clicked.disconnect()
        self.btn_continue.clicked.connect(self._on_continue)
        self.btn_stop_keep.clicked.connect(self._on_stop_keep)
        self.btn_cancel_task.clicked.connect(self._on_cancel_task)

    @property
    def choice(self) -> str:
        return self._choice

    def get_choice(self) -> str:
        return self._choice

    def _on_continue(self):
        self.explicit_choice = True
        self._choice = "continue"
        self.accept()

    def _on_stop_keep(self):
        self.explicit_choice = True
        self._choice = "stop_keep"
        self.reject()

    def _on_cancel_task(self):
        self.explicit_choice = True
        self._choice = "cancel"
        self.reject()
