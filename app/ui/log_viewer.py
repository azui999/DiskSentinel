"""软件运行日志：后台读取轮换文件，按时间倒序查看和筛选完整异常。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QSplitter, QTableView, QVBoxLayout,
)

from ..paths import data_dir
from .common import StyledComboBox


# 一条异常可能跨多行；只有带时间、级别和线程的首行才表示下一条记录。
_HEADER = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) ([A-Z]+) \[([^\]]*)\] (.*)$")
_LEVEL_TEXT = {"DEBUG": "调试", "INFO": "信息", "WARNING": "警告", "ERROR": "错误", "CRITICAL": "严重错误"}


@dataclass
class _Entry:
    timestamp: str
    level: str
    message: str
    detail: str
    search_text: str


class _LogReader(QThread):
    """在后台读取有限的运行日志快照，避免日志较多时阻塞主界面。"""

    loaded = Signal(object, object)

    def run(self) -> None:
        entries: list[_Entry] = []
        errors: list[str] = []
        try:
            folder = data_dir() / "logs"
            # 从最早的轮换文件读到当前文件，同一毫秒的记录也保持最新写入的在前。
            for name in ("runtime.log.3", "runtime.log.2", "runtime.log.1", "runtime.log"):
                path = folder / name
                try:
                    self._read_file(path, entries)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    errors.append(f"{name}：{exc}")
            entries.reverse()
            entries.sort(key=lambda entry: entry.timestamp, reverse=True)
        except Exception as exc:
            errors.append(f"读取日志失败：{exc}")
        self.loaded.emit(entries, errors)

    @staticmethod
    def _read_file(path: Path, entries: list[_Entry]) -> None:
        """每次只读取打开时的文件长度，异常堆栈并入对应的首行。"""
        with path.open("rb") as handle:
            # 从已打开的句柄取长度，避免日志轮换时路径已指向另一个文件。
            size = handle.seek(0, 2)
            handle.seek(0)
            text = handle.read(size).decode("utf-8", errors="replace")
        header = None
        lines: list[str] = []

        def append_entry() -> None:
            if header is not None:
                detail = "\n".join(lines)
                entries.append(_Entry(header[1], header[2], header[4], detail, detail.casefold()))

        for line in text.splitlines():
            match = _HEADER.match(line)
            if match:
                append_entry()
                header, lines = match, [line]
            elif header is not None:
                lines.append(line)
        append_entry()


class _LogModel(QAbstractTableModel):
    """表格按需提供单元格内容，不为每条日志创建界面控件。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.entries: list[_Entry] = []

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.entries)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else 3

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return ("时间（最新在前）", "级别", "日志内容")[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        entry = self.entries[index.row()]
        if role == Qt.DisplayRole:
            return (entry.timestamp, _LEVEL_TEXT.get(entry.level, entry.level), entry.message)[index.column()]
        if role == Qt.ToolTipRole:
            return entry.message
        return None

    def replace(self, entries: list[_Entry]) -> None:
        self.beginResetModel()
        self.entries = entries
        self.endResetModel()


class _LogFilter(QSortFilterProxyModel):
    """级别、时间范围和关键字同时生效；搜索包含多行异常堆栈。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.level = ""
        self.keyword = ""
        self.since = ""

    def filterAcceptsRow(self, row, parent) -> bool:
        entry = self.sourceModel().entries[row]
        level_matches = not self.level or entry.level == self.level or (self.level == "ERROR" and entry.level == "CRITICAL")
        return level_matches and entry.timestamp >= self.since and self.keyword in entry.search_text


class LogViewerDialog(QDialog):
    """底部入口打开的日志页面；选择一条记录可查看和复制完整详情。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("软件日志")
        self.resize(1060, 680)
        self.setMinimumSize(760, 480)
        self._worker: _LogReader | None = None
        self._errors: list[str] = []
        layout = QVBoxLayout(self)
        title = QLabel("软件日志 · 最新记录在前")
        title.setObjectName("SectionTitle")
        layout.addWidget(title)

        filters = QHBoxLayout()
        self.level_combo = StyledComboBox()
        for text, value in (("全部级别", ""), ("错误", "ERROR"), ("警告", "WARNING"), ("信息", "INFO"), ("调试", "DEBUG")):
            self.level_combo.addItem(text, value)
        filters.addWidget(self.level_combo)
        self.time_combo = StyledComboBox()
        for text, value in (("全部时间", 0), ("今天", 1), ("最近 7 天", 7)):
            self.time_combo.addItem(text, value)
        filters.addWidget(self.time_combo)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索日志内容、路径或异常堆栈…")
        self.search_edit.setClearButtonEnabled(True)
        filters.addWidget(self.search_edit, 1)
        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.clicked.connect(self.refresh)
        filters.addWidget(self.btn_refresh)
        layout.addLayout(filters)

        self.model = _LogModel(self)
        self.proxy = _LogFilter(self)
        self.proxy.setSourceModel(self.model)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setColumnWidth(0, 210)
        self.table.setColumnWidth(1, 90)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setPlaceholderText("选择上方一条日志，查看完整内容和异常堆栈。")
        splitter = QSplitter(Qt.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(self.detail)
        splitter.setSizes([390, 180])
        layout.addWidget(splitter, 1)
        self.count_label = QLabel()
        self.count_label.setObjectName("Muted")
        self.count_label.setWordWrap(True)
        layout.addWidget(self.count_label)

        # 输入稍停后再筛选，避免每次按键都遍历全部日志。
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self._filter)
        self.search_edit.textChanged.connect(lambda _text: self._search_timer.start())
        self.level_combo.currentIndexChanged.connect(self._filter)
        self.time_combo.currentIndexChanged.connect(self._filter)
        self.table.selectionModel().currentChanged.connect(self._show_detail)

    def refresh(self) -> None:
        """读取当前及轮换日志，保留用户已有的过滤条件。"""
        if self._worker is not None:
            return
        self.btn_refresh.setEnabled(False)
        self.count_label.setText("正在读取日志…")
        worker = _LogReader(self)
        worker.loaded.connect(self._loaded)
        worker.finished.connect(self._reader_finished)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def _loaded(self, entries: list[_Entry], errors: list[str]) -> None:
        self._errors = errors
        self.model.replace(entries)
        self._filter()

    def _reader_finished(self) -> None:
        self._worker = None
        self.btn_refresh.setEnabled(True)

    def _filter(self, *_args) -> None:
        self.proxy.level = self.level_combo.currentData()
        self.proxy.keyword = self.search_edit.text().strip().casefold()
        days = self.time_combo.currentData()
        now = datetime.now()
        # “今天”从零点计算，最近七天则按当前时间向前计算。
        since = now.replace(hour=0, minute=0, second=0, microsecond=0) if days == 1 else now - timedelta(days=days)
        self.proxy.since = since.strftime("%Y-%m-%d %H:%M:%S,%f")[:23] if days else ""
        self.proxy.invalidateFilter()
        self.detail.clear()
        count = self.proxy.rowCount()
        if count:
            self.table.scrollToTop()
            self.table.selectRow(0)
            self._show_detail(self.proxy.index(0, 0))
        self.count_label.setText(
            f"显示 {count:,} / {len(self.model.entries):,} 条 · 最新在前 · 点击刷新获取新日志"
            + ("\n部分日志未能读取：" + "；".join(self._errors) if self._errors else "")
            + ("\n尚无运行日志。" if not self.model.entries and not self._errors else "")
        )

    def _show_detail(self, index, _previous=None) -> None:
        source = self.proxy.mapToSource(index)
        if source.isValid():
            self.detail.setPlainText(self.model.entries[source.row()].detail)
