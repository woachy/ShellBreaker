"""Task-bound password drafts and session-only batch reports."""
from collections import Counter
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QHBoxLayout, QLabel, QPushButton, QTextBrowser,
)
from core.continuation import Answer
from ui.widgets.content_dialog import ContentDialog, PasswordInputDialog


class PasswordDesk(PasswordInputDialog):
    def __init__(self, host):
        super().__init__("", parent=host)
        self.host = host
        self.queue = host.task_queue
        self.key = None
        self.setModal(False)
        self.setMinimumWidth(530)
        self.message_label.setTextFormat(Qt.TextFormat.PlainText)
        self.btn_cancel.setText("稍后处理")
        self.save = QCheckBox("验证成功后保存至密码库", self.card)
        self.share = QCheckBox("同时应用于本批次", self.card)
        self.body_layout.addWidget(self.save)
        self.body_layout.addWidget(self.share)
        row = QHBoxLayout()
        self.prev = QPushButton("上一项")
        self.position = QLabel()
        self.next = QPushButton("下一项")
        self.abort = QPushButton("中止此任务")
        self.abort.setObjectName("DangerSubtle")
        for button in (self.prev, self.next, self.abort):
            button.setAutoDefault(False)
        row.addWidget(self.prev)
        row.addWidget(self.position)
        row.addWidget(self.next)
        row.addStretch()
        row.addWidget(self.abort)
        self.body_layout.addLayout(row)
        close = QPushButton("×", self.card)
        close.setFixedSize(28, 28)
        close.setAccessibleName("稍后处理")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        title = QHBoxLayout()
        self.card.layout().removeWidget(self.title_label)
        title.addWidget(self.title_label, 1)
        title.addWidget(close)
        self.card.layout().insertLayout(0, title)
        self.prev.clicked.connect(lambda: self.shift(-1))
        self.next.clicked.connect(lambda: self.shift(1))
        self.abort.clicked.connect(self.abort_current)
        self.pwd_edit.textChanged.connect(self.remember)
        self.save.toggled.connect(self.remember)
        self.share.toggled.connect(self.remember)

    def _attach_scrim(self):
        # Keep the task list usable while the modeless window is open.
        pass

    def remember(self, *_):
        if self.key:
            self.host.drafts[self.key] = (self.pwd_edit.text(), self.save.isChecked(),
                                          self.share.isChecked())
            self.queue.set_editing(*self.key, bool(self.pwd_edit.text()))

    def shift(self, delta):
        ids = list(self.host.password_requests())
        if self.key and self.key[0] in ids:
            self.refresh(ids[(ids.index(self.key[0]) + delta) % len(ids)])

    def refresh(self, preferred=None):
        requests = self.host.password_requests()
        if not requests:
            self.accept_empty()
            return
        ids = list(requests)
        tid = preferred or (self.key and self.key[0]) or self.host.last_password
        if tid not in ids:
            tid = ids[0]
        r = requests[tid]
        for widget in (self.prev, self.next, self.position):
            widget.setVisible(len(ids) > 1)
        self.position.setText(f"{ids.index(tid)+1} / {len(ids)}")
        if self.key == (tid, r.token):
            return
        self.key = None
        self.host.last_password = tid
        source = Path(self.queue.get_task_src_path(tid))
        self.title_label.setText("密码错误，请重试" if r.wrong else "需要密码")
        self.btn_confirm.setText("重试" if r.wrong else "解锁")
        self.message_label.setText(
            f"源包  {source.name}\n目录  {source.parent}\n第 {r.layer} 层  {Path(r.archive).name}\n解压至  {r.target}")
        self.message_label.setToolTip(r.archive)
        value, save, share = self.host.drafts.get((tid, r.token), ("", r.save, r.share))
        self.btn_toggle_eye.setChecked(False)
        self.pwd_edit.setText(value)
        self.pwd_edit.setProperty("error", False)
        self.save.setChecked(save)
        self.share.setChecked(share)
        self.error_lbl.hide()
        self.key = (tid, r.token)
        self.pwd_edit.setFocus()
        self.adjustSize()

    def accept_empty(self):
        self.done(1)

    def accept(self):
        if not self.key or not self.get_password():
            self.error_lbl.setText("请输入密码")
            self.error_lbl.show()
            return
        ids = list(self.host.password_requests())
        tid, token = self.key
        following = ids[(ids.index(tid)+1) % len(ids)] if tid in ids and len(ids)>1 else None
        answer = Answer(self.get_password(), self.save.isChecked(), self.share.isChecked())
        if self.queue.resume(tid, token, answer):
            self.host.drafts.pop(self.key, None)
        self.refresh(following)

    def abort_current(self):
        if self.key:
            self.host._abort_task(self.key[0])
            self.refresh()

    def done(self, result):
        self.key = None
        self.pwd_edit.clear()
        super().done(result)


def category(data):
    st = data["status"]
    reason = st + data.get("remark", "")
    if st.startswith("成功"):
        return "已完成"
    if "中止" in st:
        return "已中止"
    if "跳过" in st:
        return "已跳过"
    if "失败" in st or "缺失分卷" in st:
        for word, name in (("分卷", "缺卷"), ("空间不足", "磁盘空间不足"),
                           ("损坏", "损坏或格式错误"), ("密码", "密码问题")):
            if word in reason:
                return name
        return "其他失败"
    if st.startswith("待"):
        return st
    return "进行中"


class BatchReport(ContentDialog):
    def __init__(self, host):
        super().__init__("批次报告", "", width=680, parent=host, confirm_text="关闭", cancel_text=None)
        self.host = host
        self.scope = QComboBox()
        self.reason = QComboBox()
        self.password = QPushButton("输入密码")
        self.password.setAutoDefault(False)
        self.password.clicked.connect(self.enter_password)
        self.retry = QPushButton("重试此分类")
        self.retry.setAutoDefault(False)
        self.scope.addItem("全部批次", None)
        self.reason.addItem("全部结果", None)
        batches = host.task_queue.batches
        for tid, data in host._task_data.items():
            batch = batches.get(tid, tid)
            if self.scope.findData(batch) < 0:
                self.scope.addItem(f"批次 {self.scope.count()} · {data['filename'][:28]}", batch)
        row = QHBoxLayout()
        row.addWidget(self.scope, 1)
        row.addWidget(self.reason)
        row.addWidget(self.password)
        row.addWidget(self.retry)
        self.body_layout.addLayout(row)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.body_layout.addWidget(self.summary)
        self.detail = QTextBrowser()
        self.detail.setMinimumHeight(260)
        self.body_layout.addWidget(self.detail)
        self.scope.currentIndexChanged.connect(self.refresh)
        self.reason.currentIndexChanged.connect(self.refresh)
        self.retry.clicked.connect(self.retry_category)
        self.refresh()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1000)

    def refresh(self):
        q = self.host.task_queue
        counts, lines, self.targets = Counter(), [], []
        self.pending = []
        for tid, data in self.host._task_data.items():
            if self.scope.currentData() not in (None, q.batches.get(tid, tid)):
                continue
            name = category(data)
            counts[name] += 1
            if self.reason.findData(name) < 0:
                self.reason.addItem(name, name)
            if self.reason.currentData() not in (None, name):
                continue
            if name in ("缺卷", "损坏或格式错误", "磁盘空间不足", "其他失败", "已中止", "密码问题"):
                self.targets.append(tid)
            if name == "待输入密码":
                self.pending.append(tid)
            lines.append(f"【{name}】 {data.get('src_path') or data['filename']}")
            lines.extend(q.traces.get(tid, ()))
            lines.append(f"{data.get('engine', '')}  {data.get('remark', '')}\n")
        self.summary.setText("    ".join(f"{k} {v}" for k, v in counts.items()) or "暂无任务")
        self.password.setVisible(bool(self.pending))
        self.retry.setEnabled(bool(self.targets))
        content = "\n".join(lines)
        if self.detail.toPlainText() != content:
            self.detail.setPlainText(content)

    def enter_password(self):
        if self.pending:
            tid = self.pending[0]
            host = self.host
            self.accept()
            QTimer.singleShot(0, lambda: host.open_passwords(tid))

    def retry_category(self):
        with self.host.task_queue.batch():
            for tid in self.targets:
                row = self.host._task_rows.get(tid)
                if row is not None:
                    self.host._retry_task(row, tid, silent_missing=True)
        self.accept()
