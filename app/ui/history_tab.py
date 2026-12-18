"""校验历史页签（P3）：把单盘自检和盘对校验的运行记录放在一起看。

回答的是"这块盘过去几次复检都什么结果""上次发现的那几个坏文件还在不在"。
默认显示全部清单的第一层，展开目录时才读取它的下一层。
"""
from __future__ import annotations

from typing import Any

from PySide6.QtCore import QSignalBlocker, Qt, Slot
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import difftree, verify, watch
from ..history_details import open_history
from ..pairing import PairStore
from . import theme
from .common import StyledComboBox, TaskWorker
from .diff_trees import DiffTrees, TreePanel

_STATUS_TEXT = {
    "finished": "完成",
    "paused": "已中断",
    "running": "未结束",
    "interrupted": "异常中断",
    "incomplete": "检查不完整",
    "abandoned": "已放弃续跑",
}


def _loading_panel(message: str) -> QWidget:
    """在可用区域居中显示不定进度，读取时间未知时保持动画。"""
    panel = QWidget()
    layout = QVBoxLayout(panel)
    layout.setSpacing(12)
    layout.addStretch(1)
    label = QLabel(message)
    label.setObjectName("Muted")
    layout.addWidget(label, 0, Qt.AlignHCenter)
    progress = QProgressBar()
    progress.setObjectName("ScanBar")
    progress.setRange(0, 0)
    progress.setTextVisible(False)
    progress.setFixedSize(180, 8)
    progress.setAccessibleName(message)
    layout.addWidget(progress, 0, Qt.AlignHCenter)
    layout.addStretch(1)
    return panel


class HistoryTab(QWidget):
    def __init__(self, store: PairStore, watch_store: watch.WatchStore) -> None:
        super().__init__()
        self.store = store
        self.watch = watch_store
        self._records: list[dict[str, Any]] = []
        self._list_worker: TaskWorker | None = None
        self._refresh_pending = False
        # 只保留当前选中的请求和正在读取的记录，快速切换时不累积明细任务。
        self._detail_worker: TaskWorker | None = None
        self._requested_detail: dict[str, Any] | None = None
        self._loading_detail: dict[str, Any] | None = None
        self._build_ui()
        self._render_list()

    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        title = QLabel("校验历史")
        title.setObjectName("SectionTitle")
        top.addWidget(title)
        self.filter_combo = StyledComboBox()
        self.filter_combo.addItems(["全部记录", "只看单盘自检", "只看盘对校验"])
        self.filter_combo.currentIndexChanged.connect(self._render_list)
        top.addWidget(self.filter_combo)
        top.addStretch(1)
        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.clicked.connect(self.refresh)
        top.addWidget(self.btn_refresh)
        layout.addLayout(top)

        self.list_status = QLabel("")
        self.list_status.setObjectName("Muted")
        self.list_status.setWordWrap(True)
        self.list_status.hide()
        layout.addWidget(self.list_status)

        self.list_loading = _loading_panel("正在读取校验历史…")
        self.list_loading.hide()
        layout.addWidget(self.list_loading, 1)

        self.list_hint = QLabel(
            "每次结构比对、内容校验、单盘复检都会在这里留一条记录。"
            "选中某一条，下方就是那一次的差异明细。"
        )
        self.list_hint.setObjectName("Faint")
        self.list_hint.setWordWrap(True)
        layout.addWidget(self.list_hint)

        splitter = QSplitter(Qt.Vertical)
        self.results_splitter = splitter
        splitter.setChildrenCollapsible(False)

        self.run_table = QTableWidget(0, 7)
        self.run_table.setHorizontalHeaderLabels(
            ["时间", "类型", "对象", "状态", "结论", "文件数", "耗时"]
        )
        self.run_table.verticalHeader().setVisible(False)
        self.run_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.run_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.run_table.setSelectionMode(QTableWidget.SingleSelection)
        self.run_table.setAlternatingRowColors(True)
        self.run_table.setShowGrid(False)
        header = self.run_table.horizontalHeader()
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        for column in (0, 1, 3, 4, 5, 6):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.run_table.itemSelectionChanged.connect(self._on_selected)
        splitter.addWidget(self.run_table)

        detail_box = QWidget()
        detail_layout = QVBoxLayout(detail_box)
        detail_layout.setContentsMargins(0, 6, 0, 0)
        detail_layout.setSpacing(6)
        self.detail_label = QLabel("选中上面一条记录查看明细")
        self.detail_label.setObjectName("Muted")
        self.detail_label.setWordWrap(True)
        detail_layout.addWidget(self.detail_label)

        # 明细用树展示：盘对记录用左右双树，单盘记录用"当前 vs 基线"单树
        self.detail_stack = QStackedWidget()
        self.pair_view = DiffTrees()
        self.watch_view = TreePanel(
            hint="选中一个文件，这里显示当前与基线的大小、时间、指纹和处置建议。",
        )
        self.detail_stack.addWidget(self.pair_view)    # index 0: 盘对
        self.detail_stack.addWidget(self.watch_view)   # index 1: 单盘自检
        self.detail_loading = _loading_panel("正在读取这条记录的明细…")
        self.detail_stack.addWidget(self.detail_loading)
        detail_layout.addWidget(self.detail_stack, 1)
        splitter.addWidget(detail_box)

        splitter.setSizes([320, 320])
        layout.addWidget(splitter, 1)

        # 空数据不展示表头、分隔条或明细区，与两个检查页保持相同的居中引导。
        self.empty_box = QWidget()
        empty_layout = QVBoxLayout(self.empty_box)
        empty_layout.setSpacing(14)
        empty_layout.addStretch(1)
        self.empty_title = QLabel("还没有校验记录")
        self.empty_title.setObjectName("SectionTitle")
        self.empty_title.setAlignment(Qt.AlignCenter)
        empty_layout.addWidget(self.empty_title)
        self.empty_hint = QLabel("")
        self.empty_hint.setObjectName("Muted")
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setAlignment(Qt.AlignCenter)
        empty_layout.addWidget(self.empty_hint)
        self.btn_show_all = QPushButton("查看全部记录")
        self.btn_show_all.setObjectName("Primary")
        self.btn_show_all.clicked.connect(lambda: self.filter_combo.setCurrentIndex(0))
        empty_layout.addWidget(self.btn_show_all, 0, Qt.AlignHCenter)
        empty_layout.addStretch(1)
        layout.addWidget(self.empty_box, 1)

    # ------------------------------------------------------------------ #
    @Slot()
    def refresh(self) -> None:
        if self._list_worker is not None:
            self._refresh_pending = True
            return
        self.btn_refresh.setEnabled(False)
        self.list_status.hide()
        self.results_splitter.hide()
        self.list_hint.hide()
        self.empty_box.hide()
        self.filter_combo.setEnabled(False)
        self.list_loading.show()
        # 查询内部各自打开 SQLite 连接，不跨线程传递连接或操作控件。
        worker = TaskWorker(lambda _control, _tell: self._load_records(), self)
        worker.succeeded.connect(self._show_records)
        worker.failed.connect(self._show_list_error)
        worker.finished.connect(self._finish_refresh)
        worker.finished.connect(worker.deleteLater)
        self._list_worker = worker
        worker.start()

    def _load_records(self) -> list[dict[str, Any]]:
        records = (
            watch.all_runs(self.store, 300)
            + verify.all_runs(self.store, 300)
            + self.store.all_runs(300)   # 结构比对（runs 表）
        )
        records.sort(key=lambda r: r.get("finished") or r.get("started") or "", reverse=True)
        return records

    @Slot(object)
    def _show_records(self, records: list[dict[str, Any]]) -> None:
        if self._refresh_pending or not self.isEnabled():
            return
        self.list_loading.hide()
        self._records = records
        self._render_list()

    @Slot(str)
    def _show_list_error(self, message: str) -> None:
        if not self._refresh_pending:
            self.list_loading.hide()
            self.list_status.setText(f"读取校验历史失败：{message}")
            self.list_status.show()
            if self._records:
                has_rows = self.run_table.rowCount() > 0
                self.results_splitter.setVisible(has_rows)
                self.list_hint.setVisible(has_rows)
                self.empty_box.setVisible(not has_rows)

    @Slot()
    def _finish_refresh(self) -> None:
        self._list_worker = None
        self.btn_refresh.setEnabled(True)
        self.filter_combo.setEnabled(True)
        # 刷新过程中若有回收站操作等新请求，合并成下一次刷新。
        if self._refresh_pending:
            self._refresh_pending = False
            if self.isEnabled():
                self.refresh()

    def _render_list(self) -> None:
        # 刷新保留正在查看的记录；表格项直接保存记录，避免重建时旧行号对应到新数据。
        selected = self._record_at(self.run_table.currentRow())
        selected_key = (selected["source"], selected.get("kind"), selected["run_id"]) if selected else None
        wanted = self.filter_combo.currentIndex()
        records = [
            r for r in self._records
            if wanted == 0
            or (wanted == 1 and r["source"] == "watch")
            or (wanted == 2 and r["source"] == "pair")
        ]

        has_records = bool(records)
        self.results_splitter.setVisible(has_records)
        self.list_hint.setVisible(has_records)
        self.filter_combo.setVisible(bool(self._records))
        self.empty_box.setVisible(not has_records)
        # 保留筛选入口，并明确区分没有任何历史与当前分类没有匹配记录。
        filtered_empty = bool(self._records) and not has_records
        self.btn_show_all.setVisible(filtered_empty)
        self.empty_title.setText("当前筛选下没有记录" if filtered_empty else "还没有校验记录")
        self.empty_hint.setText(
            "所选类型暂时没有校验记录。\n可切换筛选，或查看全部记录。" if filtered_empty else
            "到「盘对校验」或「单盘自检」执行一次检查，结果会保存在这里。\n"
            "之后可查看每次检查的结论、差异明细和读取范围。"
        )

        # 屏蔽中间选中信号，数据全部填好后只装载一次明细。
        with QSignalBlocker(self.run_table):
            self.run_table.clearContents()
            self.run_table.setRowCount(len(records))
            for row, record in enumerate(records):
                when = record.get("finished") or record.get("started") or ""
                time_item = QTableWidgetItem(when)
                time_item.setData(Qt.UserRole, record)
                self.run_table.setItem(row, 0, time_item)
                kind = record.get("kind", "")
                title = record.get("title", "")
                if record["source"] == "watch":
                    type_text = "单盘自检"
                    if kind == "baseline":
                        title = f"{title}（建立基线）"
                elif kind == "compare":
                    type_text = "结构比对"
                elif kind == "incremental":
                    type_text = "增量内容校验"
                else:
                    type_text = "完整内容校验"
                self.run_table.setItem(row, 1, QTableWidgetItem(type_text))
                self.run_table.setItem(row, 2, QTableWidgetItem(title))

                status_item = QTableWidgetItem(_STATUS_TEXT.get(record.get("status", ""), ""))
                if record.get("status") == "paused":
                    status_item.setForeground(QColor(theme.WARN))
                self.run_table.setItem(row, 3, status_item)

                verdict, color = _verdict(record)
                verdict_item = QTableWidgetItem(verdict)
                if color:
                    verdict_item.setForeground(QColor(color))
                self.run_table.setItem(row, 4, verdict_item)

                files = QTableWidgetItem(f"{record.get('files', 0):,}")
                files.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.run_table.setItem(row, 5, files)

                seconds = record.get("seconds") or 0
                self.run_table.setItem(row, 6, QTableWidgetItem(_fmt_duration(seconds)))
            self.run_table.clearSelection()
            self.run_table.setCurrentCell(-1, -1)
            if records:
                row = next((i for i, record in enumerate(records)
                            if (record["source"], record.get("kind"), record["run_id"]) == selected_key), 0)
                self.run_table.selectRow(row)
        self._on_selected()

    def _on_selected(self) -> None:
        rows = {index.row() for index in self.run_table.selectedItems()}
        record = self._record_at(min(rows)) if rows else None
        self._requested_detail = record
        self.detail_label.setToolTip("")
        self.pair_view.clear()
        self.watch_view.clear()
        if record is None:
            self.detail_stack.hide()
            self.detail_label.show()
            self.detail_label.setText(
                "选中上面一条记录查看明细" if self.run_table.rowCount() else
                "当前没有校验记录。可调整筛选，或到「盘对校验」「单盘自检」执行检查。"
            )
            return
        self.detail_label.hide()
        self.detail_stack.setCurrentWidget(self.detail_loading)
        self.detail_stack.show()
        self._start_detail()

    def _record_at(self, row: int) -> dict[str, Any] | None:
        item = self.run_table.item(row, 0)
        if item is None:
            return None
        record = item.data(Qt.UserRole)
        return record if isinstance(record, dict) else None

    def _start_detail(self) -> None:
        record = self._requested_detail
        if record is None or self._detail_worker is not None or not self.isEnabled():
            return
        self._loading_detail = record
        worker = TaskWorker(lambda control, _tell: self._load_detail(record, control), self)
        worker.succeeded.connect(self._show_detail)
        worker.failed.connect(self._show_detail_error)
        worker.finished.connect(self._finish_detail)
        worker.finished.connect(worker.deleteLater)
        self._detail_worker = worker
        worker.start()

    def _load_detail(
        self, record: dict[str, Any], control: verify.Control,
    ) -> tuple[difftree.DirNode | None, tuple[str, str]]:
        # 后台只读取第一层。子目录先留作入口，等用户展开时再查。
        run_id = record["run_id"]

        def replay() -> list[dict[str, Any]]:
            control.check()
            if record["source"] == "watch":
                return watch.result_rows(self.watch, run_id, control=control)
            return verify.run_rows(self.store, run_id, control=control)

        root = open_history(self.store.connect, record, replay)
        control.check()
        root.load_children()
        paths = self._pair_paths(record.get("pair_id")) if record["source"] == "pair" else ("", "")
        return root, paths

    @Slot(object)
    def _show_detail(self, detail: tuple[difftree.DirNode | None, tuple[str, str]]) -> None:
        # 按请求对象判断结果是否仍对应当前选中行，刷新同一条记录也会发起新的请求。
        record = self._loading_detail
        if record is None or record is not self._requested_detail or not self.isEnabled():
            return
        root, (path_a, path_b) = detail
        self._render_detail(record, root, path_a, path_b)

    @Slot(str)
    def _show_detail_error(self, message: str) -> None:
        if self._loading_detail is self._requested_detail:
            self.detail_stack.hide()
            self.detail_label.setText(f"读取明细失败：{message}")
            self.detail_label.show()

    @Slot()
    def _finish_detail(self) -> None:
        # 本次请求结束后，只补读用户最后选中的记录。
        has_new_request = self._requested_detail is not self._loading_detail
        self._detail_worker = None
        self._loading_detail = None
        if has_new_request:
            self._start_detail()

    def _render_detail(
        self, record: dict[str, Any], root: difftree.DirNode | None, path_a: str, path_b: str,
    ) -> None:
        # Qt 控件只在主线程更新，目录节点仍由现有组件按展开情况显示。
        is_watch = record["source"] == "watch"
        view = self.watch_view if is_watch else self.pair_view
        with QSignalBlocker(view.filter_combo):
            view.filter_combo.setCurrentIndex(view.filter_combo.findData("all"))
        if is_watch:
            self.detail_stack.setCurrentIndex(1)
            self.watch_view.set_tree(
                root, f"自检目标 · {record.get('title', '')}",
                "建立基线" if record.get("kind") == "baseline" else "完整复检",
                coverage_complete=record.get("status") == "finished" and not record.get("error_count"),
                baseline_only=record.get("kind") == "baseline",
                base_path=record.get("target_path", ""),
            )
        else:
            self.detail_stack.setCurrentIndex(0)
            if record.get("kind") == "compare":
                source = "结构比对"
            else:
                source = "增量内容校验" if record.get("kind") == "incremental" else "完整内容校验"
            self.pair_view.set_tree(
                root, path_a, path_b, source,
                coverage_complete=record.get("status") == "finished" and not record.get("error_count"),
            )
        self.detail_stack.show()
        self.detail_label.show()

        if record.get("status") in ("paused", "interrupted", "running", "abandoned"):
            page = "单盘自检" if record["source"] == "watch" else "盘对校验"
            self.detail_label.setText(
                f"这次任务没有完整结束，树中可能存在未读取文件，不能据此确认文件完整。请到{page}选择继续或重新开始。"
            )
        else:
            counts = record.get("counts") or {}
            verdict, _ = _verdict(record)
            files = root.known_total_files if root is not None else None
            self.detail_label.setText(verdict if files is None else f"{verdict} · 清单共 {files:,} 个文件")
            if record["source"] == "pair" and record.get("kind") != "compare":
                resumed = record.get("resumed_files", 0) if record.get("kind") == "incremental" else record.get("reused_files", 0)
                inherited = max(0, record.get("reused_files", 0) - resumed)
                scope = f"本次读取 {record.get('hashed_files', 0):,} 个 · 断点续跑 {resumed:,} 个 · 沿用历史 {inherited:,} 个（两侧合计）"
                if record.get("reference_timestamp"):
                    scope += f" · 参照 {str(record['reference_timestamp'])[:19]}"
                if record.get("removed_files"):
                    scope += f" · 原问题已从两侧移除 {record['removed_files']:,} 项"
                self.detail_label.setText(self.detail_label.text() + "\n" + scope)
                self.detail_label.setWordWrap(True)
        if record["source"] == "watch":
            details = watch.scope_text(record.get("scope", {}))
            errors = record.get("errors", [])
            if errors:
                details += "\n\n读取或扫描异常：\n" + "\n".join(errors)
            self.detail_label.setToolTip(details)
            self.detail_label.setText(self.detail_label.text() +
                                     f"\n本次读取 {record.get('hashed_files', 0):,} 个 · 断点沿用 {record.get('reused_files', 0):,} 个")
            self.detail_label.setWordWrap(True)
        if record["source"] == "pair":
            details = verify.scope_text(record.get("scope", {}))
            errors = record.get("errors", [])
            if errors:
                details += "\n\n读取或扫描异常：\n" + "\n".join(errors)
            self.detail_label.setToolTip(details)
            if record.get("error_count"):
                self.detail_label.setText(self.detail_label.text() + "\n" + "\n".join(errors[:3]))

    def _pair_paths(self, pair_id: Any) -> tuple[str, str]:
        for pair in self.store.pairs():
            if pair.id == pair_id:
                return pair.path_a, pair.path_b
        return "", ""


def _verdict(record: dict[str, Any]) -> tuple[str, str | None]:
    """一句话结论 + 颜色。"""
    counts = record.get("counts") or {}
    if record.get("status") == "paused":
        return "中途停止", theme.WARN
    if record.get("status") in ("incomplete", "interrupted"):
        return "检查未完成，不能确认一致", theme.CRIT
    if record.get("status") != "finished":
        return "尚未完成", theme.TEXT_MUTED
    if record.get("error_count"):
        return f"读取或扫描异常 {record['error_count']:,} 条", theme.CRIT
    if record["source"] == "watch" and record.get("kind") == "baseline":
        return "建立基线", theme.TEXT_MUTED

    bad = []
    if counts.get("corrupt"):
        bad.append(("内容损坏", counts["corrupt"], theme.CRIT))
    if counts.get("content_diff"):
        bad.append(("内容不同", counts["content_diff"], theme.CRIT))
    if counts.get("missing"):
        bad.append(("丢失", counts["missing"], theme.WARN))
    if counts.get("only_a"):
        bad.append(("只在A", counts["only_a"], theme.WARN))
    if counts.get("only_b"):
        bad.append(("只在B", counts["only_b"], theme.WARN))
    if counts.get("unreadable"):
        bad.append(("无法读取", counts["unreadable"], theme.CRIT))
    if counts.get("size_diff"):
        bad.append(("大小不同", counts["size_diff"], theme.CRIT))
    if counts.get("history_changed"):
        bad.append(("历史内容变化，需确认", counts["history_changed"], theme.WARN))
    if counts.get("history_missing"):
        bad.append(("历史文件两侧缺失", counts["history_missing"], theme.WARN))
    if bad:
        return " · ".join(f"{name} {n:,}" for name, n, _ in bad), bad[0][2]

    soft = []
    if counts.get("new"):
        soft.append(f"新增 {counts['new']:,}")
    if counts.get("modified"):
        soft.append(f"已修改 {counts['modified']:,}")
    if counts.get("mtime_diff"):
        soft.append(f"时间不同 {counts['mtime_diff']:,}")
    if soft:
        return "存在变动（" + " · ".join(soft) + "）", theme.ACCENT
    same = counts.get("same", 0)
    if record.get("kind") == "incremental":
        return "未发现差异（其余沿用历史）", theme.OK
    return (f"全部一致 {same:,}" if same else "无差异"), theme.OK


def _fmt_duration(seconds: float) -> str:
    if not seconds:
        return "—"
    if seconds < 1:
        return "<1 秒"
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    if seconds < 3600:
        return f"{seconds / 60:.1f} 分钟"
    return f"{seconds / 3600:.1f} 小时"
