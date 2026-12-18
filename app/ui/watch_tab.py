"""单盘自检页签（P3）：一块盘与自己的历史基线比对，不需要另一块盘在线。

和"盘对校验"的分工：
- 盘对校验：两块盘同时在手，问"这两份一样吗"；
- 单盘自检：只有一块盘，问"这块盘上的东西，跟它自己上次的状态相比，
  有没有悄悄坏掉"。

后者才是发现"照片下半部分变纯色"这类静默损坏的正确姿势：
两块盘一比对只能知道"不一样"，单盘与历史比对能知道"是这块变了"。
"""
from __future__ import annotations

import os
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import difftree, watch
from ..pairing import PairError, PairStore
from ..file_io import IOClient, STALL_TIMEOUT_SECONDS
from ..history_details import issue_changes, result_tree
from . import theme
from .changes_dialog import ChangesDialog
from .common import BackgroundTasks, CountCard, StyledComboBox, TaskWorker, fmt_size
from .diff_trees import TreePanel


class NewTargetDialog(QDialog):
    """新建自检目标：一个路径 + 名称。"""

    def __init__(self, parent: QWidget | None, default_name: str) -> None:
        super().__init__(parent)
        self.setWindowTitle("新建自检目标")
        self.setMinimumWidth(540)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        tip = QLabel(
            "选一块硬盘（或其中某个文件夹）作为自检对象。\n"
            "第一次复检会建立「基线」（把这个时刻每个文件的内容指纹记下来），\n"
            "之后的每次复检都与基线比，用来发现文件悄悄损坏。\n"
            "复检只读取文件内容，不会修改任何文件。"
        )
        tip.setObjectName("Muted")
        tip.setWordWrap(True)
        layout.addWidget(tip)

        self.name_edit = QLineEdit(default_name)
        layout.addWidget(self.name_edit)

        row = QFrame()
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        caption = QLabel("路径")
        caption.setMinimumWidth(46)
        line.addWidget(caption)
        self.path_edit = QLineEdit()
        line.addWidget(self.path_edit, 1)
        browse = QPushButton("浏览…")
        browse.clicked.connect(self._pick)
        line.addWidget(browse)
        layout.addWidget(row)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("创建")
        ok.setObjectName("Primary")
        ok.clicked.connect(self._on_ok)
        buttons.addWidget(cancel)
        buttons.addWidget(ok)
        layout.addLayout(buttons)

    def _pick(self) -> None:
        picked = QFileDialog.getExistingDirectory(self, "选择文件夹", self.path_edit.text() or "C:/")
        if picked:
            self.path_edit.setText(picked)

    def _on_ok(self) -> None:
        path = self.path_edit.text().strip()
        if not path:
            self._warn("请填写要自检的路径。")
            return
        if not os.path.isdir(path):
            self._warn(f"路径无法访问：{path}\n请确认硬盘已接上。")
            return
        self.accept()

    def _warn(self, message: str) -> None:
        box = QMessageBox(self)
        box.setWindowTitle("无法创建")
        box.setIcon(QMessageBox.Warning)
        box.setText(message)
        box.addButton("返回修改", QMessageBox.AcceptRole)
        box.exec()

    @property
    def target_name(self) -> str:
        return self.name_edit.text().strip()


class WatchTab(QWidget):
    # 长任务状态广播给主窗口（顶栏的"校验进行中"指示），空串表示空闲
    activity = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.store = PairStore()
        self.watch = watch.WatchStore(self.store)
        self._worker: TaskWorker | None = None
        self._busy = False
        self._activity_text = "正在复检…"
        self._activity_prefix = "单盘复检"
        self._targets: list[watch.WatchTarget] = []
        # 页面统计、目录树与检查说明共用当前展示的同一条记录。
        self._result_record: dict[str, Any] | None = None
        # 摘要、断点和同基线最近记录与目录首层一起从后台回填。
        self._detail_loader = BackgroundTasks(self)
        self._changes_loader = BackgroundTasks(self)
        self._pending_record: dict[str, Any] | None = None
        self._recent_checks: list[dict[str, Any]] = []
        self._detail_loading = False
        self._build_ui()
        self._reload()

    # ------------------------------------------------------------------ #
    # 界面
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        title = QLabel("单盘自检")
        title.setObjectName("SectionTitle")
        top.addWidget(title)
        self.target_combo = StyledComboBox()
        self.target_combo.setMinimumWidth(170)
        self.target_combo.currentIndexChanged.connect(self._on_target_selected)
        top.addWidget(self.target_combo, 1)

        self.btn_new = QPushButton("新建自检目标")
        self.btn_new.clicked.connect(self.on_new)
        top.addWidget(self.btn_new)
        self.btn_remove = QPushButton("移除")
        self.btn_remove.setToolTip("移到回收站（保留基线与复检历史，可恢复）")
        self.btn_remove.clicked.connect(self.on_remove)
        top.addWidget(self.btn_remove)
        self.btn_reset = QPushButton("重建基线")
        self.btn_reset.setToolTip(
            "清掉当前基线，下次复检会以当时的文件状态重新建立基线。\n"
            "已经确认过旧基线里的告警、或者整批文件都换过时使用。"
        )
        self.btn_reset.clicked.connect(self.on_reset_baseline)
        self.btn_check = QPushButton("建立基线")
        self.btn_check.setObjectName("Primary")
        self.btn_check.setToolTip(
            "逐个读取这一侧所有文件的内容，计算 SHA-256，与基线比对（只读，不改文件）。\n"
            "能发现：新增 / 丢失 / 已修改 / 内容损坏 / 无法读取。\n"
            "首次复检只建立基线；之后每次都与同一个基线比，问题不会被吞掉。"
        )
        self.btn_check.clicked.connect(self.on_check)
        self.btn_changes = QPushButton("与上次对比")
        self.btn_changes.setToolTip(
            "比较当前固定基线下最近两次完整复检：哪些差异新出现，哪些不再出现。\n"
            "至少需要两次完成记录；重建基线前后的结果不混合比较。"
        )
        self.btn_changes.clicked.connect(self.on_compare_with_last)
        layout.addLayout(top)

        self.info_card = QFrame()
        self.info_card.setObjectName("Card")
        info_layout = QVBoxLayout(self.info_card)
        info_layout.setContentsMargins(16, 12, 16, 12)
        info_layout.setSpacing(6)
        self.lbl_name = QLabel("未选择自检目标")
        self.lbl_name.setStyleSheet("font-size:15px; font-weight:600;")
        self.lbl_path = QLabel("路径：—")
        self.lbl_path.setObjectName("Muted")
        self.lbl_path.setWordWrap(True)
        self.lbl_path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lbl_baseline = QLabel("基线：尚未建立")
        self.lbl_baseline.setObjectName("Muted")
        self.lbl_baseline.setWordWrap(True)
        self.lbl_last = QLabel("尚未复检过")
        self.lbl_last.setObjectName("Faint")
        self.lbl_last.setWordWrap(True)
        info_layout.addWidget(self.lbl_name)
        info_layout.addWidget(self.lbl_path)
        info_layout.addWidget(self.lbl_baseline)
        info_layout.addWidget(self.lbl_last)
        self.lbl_next = QLabel("")
        self.lbl_next.setObjectName("PairGuide")
        self.lbl_next.setWordWrap(True)
        info_layout.addWidget(self.lbl_next)
        info_layout.setAlignment(Qt.AlignTop)

        # 与盘对页一致：左侧目标信息，右侧检查入口；基线维护单独说明。
        summary_row = QHBoxLayout()
        summary_row.setSpacing(12)
        summary_row.addWidget(self.info_card, 2)
        self.actions_box = QWidget()
        action_layout = QVBoxLayout(self.actions_box)
        action_layout.setContentsMargins(0, 0, 0, 0)
        action_layout.setSpacing(12)
        self.check_heading = QLabel("建立基线 · 记录当前文件状态")
        self.check_description = QLabel("")
        for heading, description, button in (
            (self.check_heading, self.check_description, self.btn_check),
            (QLabel("基线维护 · 确认当前文件后再操作"),
             QLabel("重建后以当前文件状态作为新的参照。旧基线不再用于后续复检，历史记录保留。"),
             self.btn_reset),
        ):
            card = QFrame()
            card.setObjectName("Card")
            body = QHBoxLayout(card)
            body.setContentsMargins(14, 10, 14, 10)
            body.setSpacing(12)
            text = QVBoxLayout()
            text.setSpacing(6)
            heading.setObjectName("SectionTitle")
            heading.setWordWrap(True)
            description.setObjectName("Muted")
            description.setWordWrap(True)
            text.addWidget(heading)
            text.addWidget(description)
            body.addLayout(text, 1)
            body.addWidget(button)
            action_layout.addWidget(card, 1)
        summary_row.addWidget(self.actions_box, 3)
        layout.addLayout(summary_row)

        # 仅有记录时展示结果区域，结果操作紧邻当前结果标题。
        self.results_box = QFrame()
        self.results_box.setObjectName("Card")
        results_layout = QVBoxLayout(self.results_box)
        results_layout.setContentsMargins(14, 12, 14, 12)
        results_layout.setSpacing(10)
        result_header = QHBoxLayout()
        self.result_label = QLabel("")
        self.result_label.setObjectName("SectionTitle")
        self.result_label.setWordWrap(True)
        result_header.addWidget(self.result_label, 1)
        self.btn_scope = QPushButton("检查说明")
        self.btn_scope.clicked.connect(self._show_scope)
        result_header.addWidget(self.btn_scope)
        result_header.addWidget(self.btn_changes)
        results_layout.addLayout(result_header)

        # 统计区作为整体控制显隐，无数据时不展示占位卡片。
        self.cards_box = QFrame()
        cards = QHBoxLayout(self.cards_box)
        cards.setContentsMargins(0, 0, 0, 0)
        cards.setSpacing(10)
        self.card_same = CountCard("一致", "与基线内容完全相同的文件数")
        self.card_new = CountCard("新增", "基线里没有、这次扫描到的文件（正常）")
        self.card_missing = CountCard("丢失", "基线里有、这次找不到的文件（被删了或盘有问题）")
        self.card_modified = CountCard("已修改", "大小或修改时间变了（正常编辑）")
        self.card_corrupt = CountCard(
            "内容损坏",
            "大小和修改时间都没变，但内容变了——磁盘位翻转的典型特征，"
            "这类文件应当用备份覆盖",
        )
        self.card_unreadable = CountCard("无法读取", "读的时候报错，可能是坏道或被其他程序占用")
        for card in (self.card_same, self.card_new, self.card_missing,
                     self.card_modified, self.card_corrupt, self.card_unreadable):
            cards.addWidget(card, 1)
        results_layout.addWidget(self.cards_box)

        self.progress_box = QFrame()
        self.progress_box.setObjectName("Card")
        progress_layout = QVBoxLayout(self.progress_box)
        progress_layout.setContentsMargins(14, 10, 14, 10)
        progress_layout.setSpacing(6)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setTextVisible(False)
        progress_layout.addWidget(self.progress_bar)
        progress_row = QHBoxLayout()
        self.progress_label = QLabel("")
        self.progress_label.setObjectName("Muted")
        progress_row.addWidget(self.progress_label, 1)
        self.btn_pause = QPushButton("暂停并保存进度")
        self.btn_pause.clicked.connect(self.on_pause)
        progress_row.addWidget(self.btn_pause)
        progress_layout.addLayout(progress_row)
        self.progress_box.hide()
        layout.addWidget(self.progress_box)

        self.status_label = QLabel("")
        self.status_label.setObjectName("Faint")
        self.status_label.setWordWrap(True)
        results_layout.addWidget(self.status_label)

        # 差异明细：目录树（当前 vs 基线），问题文件标色，详情放悬停/底部
        self.diff_view = TreePanel(
            hint="选中一个文件，这里显示当前与基线的大小、时间、指纹和处置建议。",
        )
        results_layout.addWidget(self.diff_view, 1)
        layout.addWidget(self.results_box, 1)
        self.idle_space = QWidget()
        layout.addWidget(self.idle_space, 1)

        # 无目标时由空状态独占剩余空间，让说明和新建入口集中呈现。
        self.empty_box = QFrame()
        empty_layout = QVBoxLayout(self.empty_box)
        empty_layout.setSpacing(14)
        empty_layout.addStretch(1)
        empty_title = QLabel("还没有自检目标")
        empty_title.setObjectName("SectionTitle")
        empty_title.setAlignment(Qt.AlignCenter)
        empty_layout.addWidget(empty_title)
        self.empty_hint = QLabel(
            "选择一块硬盘或文件夹，开始记录文件状态。\n"
            "首次复检建立基线，后续复检与基线对比，帮助发现文件变化与损坏。"
        )
        self.empty_hint.setObjectName("Muted")
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setAlignment(Qt.AlignCenter)
        empty_layout.addWidget(self.empty_hint)
        empty_new = QPushButton("新建自检目标")
        empty_new.setObjectName("Primary")
        empty_new.clicked.connect(self.on_new)
        empty_layout.addWidget(empty_new, 0, Qt.AlignHCenter)
        empty_layout.addStretch(1)
        layout.addWidget(self.empty_box, 1)

    # ------------------------------------------------------------------ #
    # 状态刷新
    # ------------------------------------------------------------------ #
    def _reload(self, select_id: int | None = None) -> None:
        self._targets = self.watch.targets()
        self.target_combo.blockSignals(True)
        self.target_combo.clear()
        for target in self._targets:
            self.target_combo.addItem(target.name, target.id)
        self.target_combo.blockSignals(False)

        index = -1
        if select_id is not None:
            index = self.target_combo.findData(select_id)
        if index < 0 and self._targets:
            index = 0
        self.target_combo.setCurrentIndex(index)
        self._refresh_detail()

        has = bool(self._targets)
        self.target_combo.setVisible(has)
        self.info_card.setVisible(has)
        self.actions_box.setVisible(has)
        self.empty_box.setVisible(not has)
        self.btn_new.setVisible(has)
        # 未选择任何目标时仅展示新建入口，不显示不可用的目标操作。
        for button in (self.btn_remove, self.btn_reset, self.btn_check, self.btn_changes):
            button.setVisible(has)
        self.status_label.setVisible(has)
        self.btn_remove.setEnabled(has and not self._busy)
        self.btn_reset.setEnabled(has and bool(self.current_target().baseline_run_id) and not self._busy and not self._detail_loading)
        self.btn_check.setEnabled(has and not self._busy and not self._detail_loading)
        if not has:
            self.results_box.hide()
            self.idle_space.hide()
            self._result_record = None
            self.cards_box.hide()
            self._reset_cards()
            self.status_label.setText("")
            self.diff_view.clear()

    def _reset_cards(self) -> None:
        for card in (self.card_same, self.card_new, self.card_missing,
                     self.card_modified, self.card_corrupt, self.card_unreadable):
            card.set_value("—")

    def current_target(self) -> watch.WatchTarget | None:
        index = self.target_combo.currentIndex()
        if index < 0 or index >= len(self._targets):
            return None
        return self._targets[index]

    def _on_target_selected(self, _index: int) -> None:
        self._refresh_detail()

    def _refresh_detail(self) -> None:
        """摘要、断点与首层目录共用同一个后台请求，切换目标即取消旧回填。"""
        self._changes_loader.cancel()
        target = self.current_target()
        if target is None:
            self._detail_loader.cancel()
            return
        self._detail_loading = True
        self._result_record = None
        self._pending_record = None
        self._recent_checks = []
        self.diff_view.clear()
        self._reset_cards()
        self.results_box.show()
        self.idle_space.hide()
        self.result_label.setText("正在读取检查记录…")
        self.status_label.setText("正在加载摘要和第一层目录…")
        for button in (self.btn_check, self.btn_changes, self.btn_reset):
            button.setEnabled(False)
        self.lbl_name.setText(target.name)
        self.lbl_path.setText(f"路径：{target.path}")

        def load(control: Any, _tell: Any) -> Any:
            summary = self.watch.last_run(target.id)
            pending = self.watch.pending_run(target.id)
            recent = self.watch.recent_checks(target.id, 2)
            root = result_tree(self.store, "watch", summary["run_id"], summary, control) if summary else None
            return summary, pending, recent, root

        self._detail_loader.submit(load, lambda data: self._show_detail(target, data), self._detail_failed)

    def _detail_failed(self, message: str) -> None:
        self._detail_loading = False
        self.diff_view.clear()
        self.result_label.setText("自检结果读取失败")
        self.status_label.setText(f"读取自检结果失败：{message}。请重新选择目标后重试。")
        self.btn_check.setEnabled(not self._busy)

    def _show_detail(self, target: watch.WatchTarget, data: Any) -> None:
        self._detail_loading = False
        summary, self._pending_record, self._recent_checks, root = data
        self._result_record = summary
        self.btn_check.setEnabled(not self._busy)
        self.lbl_baseline.setText(
            "基线：已建立，后续完整复检始终与此固定基线比较"
            if target.baseline_run_id else "基线：尚未建立"
        )
        self._render_last(summary)
        self._show_stored(target, summary, root)
        self._refresh_actions()

    def _refresh_actions(self) -> None:
        """按是否有基线、是否有断点给出唯一主操作，并说明下一步。"""
        target = self.current_target()
        if target is None:
            return
        pending = self._pending_record
        has_baseline = bool(target.baseline_run_id)
        mode = "完整复检" if has_baseline else "建立基线"
        self.btn_check.setText(f"继续{mode}" if pending else mode)
        self.check_heading.setText(
            "完整复检 · 与固定基线核对内容" if has_baseline else "建立基线 · 记录当前文件状态"
        )
        self.check_description.setText(
            "重新扫描清单并读取全部文件，核对 SHA-256；用于定期检查长期存放的数据。支持暂停与明确选择续跑。"
            if has_baseline else
            "读取全部文件并保存内容指纹，作为以后复检的固定参照。本次只建立基线，不判断文件是否损坏。"
        )
        if pending:
            self.lbl_next.setText(
                f"{pending['started']} 的任务尚未完成，已保存 {pending['saved_files']:,} 个文件。"
                "点击右侧继续，可选择沿用有效断点或从头检查。"
            )
        elif not has_baseline:
            self.lbl_next.setText("先确认当前文件是需要保留的版本，再点击右侧【建立基线】。")
        else:
            self.lbl_next.setText("定期运行【完整复检】；发现差异后先核实文件与备份，修复后再次复检。")
        self.btn_reset.setEnabled(has_baseline and not self._busy and not self._detail_loading)
        self.btn_changes.setEnabled(
            not self._busy and self._result_record is not None
            and self._result_record.get("kind") == "check"
            and self._result_record.get("status") == "finished"
            and not self._detail_loading and len(self._recent_checks) >= 2
        )


    def _render_last(self, summary: dict[str, Any] | None) -> None:
        if not summary:
            self.lbl_last.setText("尚未复检过")
            return
        if summary.get("status") != "finished":
            self.lbl_last.setText(f"最近任务：{summary['timestamp']} · 未完整完成，请继续或从头检查")
            return
        counts = summary.get("counts", {})
        if summary["kind"] == "baseline":
            self.lbl_last.setText(
                f"上次（{summary['timestamp']}）建立了基线，尚未做过比对"
            )
            return
        pieces = [f"一致 {counts.get('same', 0):,}"]
        for key, text in (("new", "新增"), ("missing", "丢失"),
                          ("modified", "已修改"), ("corrupt", "内容损坏"),
                          ("unreadable", "无法读取")):
            if counts.get(key, 0):
                pieces.append(f"{text} {counts[key]:,}")
        verdict = "没有发现问题" if not counts.get("corrupt") and not counts.get("missing") \
            and not counts.get("unreadable") else "需要关注"
        self.lbl_last.setText(
            f"上次复检：{summary['timestamp']} · {verdict}（{' / '.join(pieces)}）"
        )

    def _show_stored(self, target: watch.WatchTarget, summary: dict[str, Any] | None, root: Any) -> None:
        """标题、统计、目录树和范围说明统一从已保存记录读取。"""
        self.results_box.setVisible(summary is not None)
        self.idle_space.setVisible(summary is None)
        if not summary:
            self._reset_cards()
            self.diff_view.clear()
            self.status_label.setText("")
            return
        complete = summary["status"] == "finished" and not summary.get("errors")
        mode = "建立基线" if summary["kind"] == "baseline" else "完整复检"
        state = {"finished": "已完成", "incomplete": "检查不完整", "interrupted": "异常中断",
                 "paused": "已暂停"}.get(summary["status"], "未完成")
        self.result_label.setText(f"当前展示：{mode} · {summary['timestamp']} · {state}")
        # 建立基线时不存在内容比较；中断任务也不展示尚未算完的差异统计。
        self.cards_box.setVisible(summary["kind"] == "check" and summary["status"] in ("finished", "incomplete"))
        counts = summary.get("counts", {})
        if summary["kind"] == "check":
            clean = complete and not any(counts.get(key) for key in ("missing", "corrupt", "unreadable"))
            self._set_cards(counts, clean)
            self.cards_box.setVisible(summary["status"] in ("finished", "incomplete"))
        if not complete:
            verdict = "本次检查未完整结束，不能确认文件完整，也不会建立新基线。"
        elif summary["kind"] == "baseline":
            verdict = f"基线已建立：记录 {summary['files']:,} 个文件，本次未作内容差异判断。"
        elif clean:
            verdict = "未发现丢失、内容损坏或读取失败；新增与已修改文件仍需按需核实。"
        else:
            verdict = "发现需要关注的差异，请结合基线和备份核实，再手动处理。"
        self.status_label.setText(
            verdict + f"\n本次读取 {summary['hashed_files']:,} 个 · 断点沿用 {summary['reused_files']:,} 个"
        )
        self.diff_view.set_tree(root, f"路径 · {target.path}", mode,
                                coverage_complete=complete, baseline_only=summary["kind"] == "baseline",
                                base_path=target.path)

    def _show_scope(self) -> None:
        """展示当前结果的主动排除范围、实际读取数量与异常。"""
        record = self._result_record
        if record is None:
            return
        details = watch.scope_text(record.get("scope", {}))
        details += f"\n\n本次读取 {record['hashed_files']:,} 个，断点沿用 {record['reused_files']:,} 个。"
        errors = record.get("errors", [])
        details += "\n\n读取或扫描异常：\n" + ("\n".join(errors) if errors else "无已记录异常。")
        box = QMessageBox(self)
        box.setWindowTitle("检查说明")
        box.setText("复检始终与固定基线比较；断点沿用的文件本次未重新读取内容。")
        box.setInformativeText("结束时会复查清单和元数据；这不是文件系统快照。")
        box.setDetailedText(details)
        box.addButton("关闭", QMessageBox.AcceptRole)
        box.exec()

    # ------------------------------------------------------------------ #
    # 动作
    # ------------------------------------------------------------------ #
    def on_new(self) -> None:
        if self._busy:
            return
        dialog = NewTargetDialog(self, f"自检目标 {len(self._targets) + 1}")
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            target = self.watch.add(dialog.target_name, dialog.path_edit.text().strip())
        except PairError as exc:
            self._warn(str(exc))
            return
        self._reload(select_id=target.id)

    def on_remove(self) -> None:
        if self._busy:
            return
        target = self.current_target()
        if target is None:
            return
        box = QMessageBox(self)
        box.setWindowTitle("移除自检目标")
        box.setIcon(QMessageBox.Question)
        box.setText(f"把「{target.name}」移到回收站？")
        box.setInformativeText(
            "基线和历次复检结果都会保留，可在底部状态栏的【回收站】里恢复。\n"
            "硬盘上的文件不会有任何改动。"
        )
        confirm = box.addButton("移到回收站", QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(confirm)
        box.exec()
        if box.clickedButton() is not confirm:
            return
        try:
            self.watch.remove(target.id)
        except PairError as exc:
            self._warn(str(exc))
            return
        self._reload()

    def on_compare_with_last(self) -> None:
        if self._busy or self._detail_loading:
            return
        target = self.current_target()
        if target is None:
            return
        self.btn_changes.setEnabled(False)
        self.status_label.setText("正在后台对比两次复检的问题清单…")

        def load(control: Any, _tell: Any) -> Any:
            runs = self.watch.recent_checks(target.id, 2)
            changes = issue_changes(self.store, "watch", runs[0]["run_id"], runs[1]["run_id"], control) if len(runs) >= 2 else []
            return runs, changes

        self._changes_loader.submit(load, self._show_changes, self._changes_failed)

    def _changes_failed(self, message: str) -> None:
        self._refresh_actions()
        self.status_label.setText(f"读取历史对比失败：{message}")

    def _show_changes(self, data: Any) -> None:
        runs, changes = data
        self._refresh_actions()
        self.status_label.setText("两次复检的问题清单对比已完成。")
        if len(runs) < 2:
            QMessageBox.information(
                self,
                "还没有可对比的记录",
                f"当前固定基线下只有 {len(runs)} 次已完成的复检记录（建立基线那次不算）。\n"
                "需要同一基线下至少两次完整复检，才能对比差异的变化。",
            )
            return

        ChangesDialog(
            changes,
            f"本次（{runs[0]['timestamp']}）",
            f"上次（{runs[1]['timestamp']}）",
            self,
        ).exec()

    def on_reset_baseline(self) -> None:
        if self._busy:
            return
        target = self.current_target()
        if target is None:
            return
        if not target.baseline_run_id:
            self._warn("这个目标还没有基线，请点击右侧【建立基线】。")
            return
        box = QMessageBox(self)
        box.setWindowTitle("重建基线")
        box.setIcon(QMessageBox.Warning)
        box.setText(f"确定重建「{target.name}」的基线吗？")
        box.setInformativeText(
            "重建后，下次复检会把当时的文件状态当作新的「正常状态」。\n"
            "如果现在盘上已经有损坏的文件，重建基线等于把它们当成正常的，"
            "以后再也不会被报出来。\n\n"
            "只有在你确认过当前状态没问题（例如整批文件都换过、或刚从备份恢复完）时才重建。"
        )
        confirm = box.addButton("重建基线", QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(confirm)
        box.exec()
        if box.clickedButton() is not confirm:
            return
        self.watch.reset_baseline(target.id)
        # 重新读取目标对象，baseline_run_id 变了
        self._reload(select_id=target.id)
        self.status_label.setText("基线已清除，请点击右侧【建立基线】记录新的固定参照。")

    def on_check(self) -> None:
        """先在后台定位原卷，再显示校验确认，避免直接使用被其他盘占用的盘符。"""
        if self._busy or self._detail_loading:
            return
        target = self.current_target()
        if target is None:
            return
        self._activity_text = "确认自检硬盘连接…"
        self._set_busy(True)

        def prepare(control: Any, tell: Any) -> Any:
            with IOClient(control, tell) as reader:
                resolved = reader.call("resolve", [(target.path, target.identity)], side="当前")[0]
            return resolved, self.watch.pending_run(target.id)

        worker = TaskWorker(prepare, self)
        worker.progress_data.connect(self._on_progress)
        worker.succeeded.connect(lambda resolved: self._on_target_ready(target, resolved))
        worker.paused.connect(self._on_paused)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def _on_target_ready(self, target: watch.WatchTarget, prepared: Any) -> None:
        """旧目标缺少身份时必须明确确认；盘符迁移保留原 ID、基线和历史。"""
        if not self.isEnabled():
            return
        resolved, self._pending_record = prepared
        self._set_busy(False)
        path, identity = resolved
        moved = path != target.path
        if not target.identity or path != target.path:
            box = QMessageBox(self)
            box.setWindowTitle("确认自检硬盘")
            box.setText("请确认这是原自检硬盘与目录。" if target.baseline_run_id else "请确认自检硬盘与目录。")
            note = f"目录：{path}\n卷标：{identity.get('label') or '无'}"
            if path != target.path:
                note += f"\n原路径：{target.path}"
            if target.baseline_run_id and not target.identity:
                note += "\n\n旧基线未保存可核实的卷身份，请自行核对原硬盘；确认后绑定此卷，原基线不变。"
            box.setInformativeText(note)
            confirm = box.addButton("确认原硬盘并继续", QMessageBox.AcceptRole)
            cancel = box.addButton("取消", QMessageBox.RejectRole)
            box.setDefaultButton(cancel)
            box.exec()
            if box.clickedButton() is not confirm:
                return
        try:
            self.watch.bind(target, resolved)
        except Exception as exc:
            self._warn(f"保存自检硬盘身份失败：{exc}")
            return
        self.lbl_path.setText(f"路径：{target.path}")
        if moved:
            # 即使取消后续校验，旧结果的目录定位也必须使用原卷的新路径。
            self.diff_view.set_base_path(target.path)
        self._start_check(target)

    def _start_check(self, target: watch.WatchTarget) -> None:
        """连接确认后沿用原有的基线、断点及只读检查流程。"""
        first = not target.baseline_run_id
        # 有断点时明确询问，不自动把旧指纹混入新的完整复检。
        resume = False
        pending = self._pending_record
        if pending:
            choice = QMessageBox(self)
            choice.setWindowTitle("发现未完成任务")
            choice.setText(f"{pending['started']} 的任务未完成，已保存 {pending['saved_files']:,} 个文件。")
            choice.setInformativeText(
                "继续会重新扫描，重读未完成、失败或元数据变化的文件；有效断点中的文件不重读内容。\n"
                "任务搁置较久时，建议从头完整检查。"
            )
            carry = choice.addButton("继续上次任务", QMessageBox.AcceptRole)
            fresh = choice.addButton("从头建立基线" if first else "从头完整复检", QMessageBox.ActionRole)
            choice.addButton("取消", QMessageBox.RejectRole)
            choice.exec()
            if choice.clickedButton() not in (carry, fresh):
                return
            resume = choice.clickedButton() is carry
        box = QMessageBox(self)
        box.setWindowTitle("确认建立基线" if first else "确认完整复检")
        box.setIcon(QMessageBox.Question)
        box.setText(
            f"即将读取「{target.name}」的全部文件内容并计算 SHA-256："
            if not first
            else f"即将为「{target.name}」建立基线（读取全部文件内容计算 SHA-256）："
        )
        box.setInformativeText(
            f"路径：{target.path}\n\n"
            "· 扫描清单并读取文件内容，不修改任何文件\n"
            "· 完整检查会读取全部文件，大目录需要较长时间\n"
            "· 中途可暂停，下次开始时可选择继续或从头检查\n"
            "· 复检期间请勿断开硬盘\n\n"
            + (
                "这是第一次复检：会先建立基线，本次不产生差异结论。"
                if first
                else "本次会与已建立的基线逐文件比对，报出新增 / 丢失 / 已修改 / 内容损坏。"
            )
        )
        confirm = box.addButton("建立基线" if first else "完整复检", QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(confirm)
        box.exec()
        if box.clickedButton() is not confirm:
            return

        self._activity_prefix = "建立基线" if first else "单盘复检"
        self._activity_text = f"{self._activity_prefix} 0%"
        self._set_busy(True)
        self.progress_box.show()
        self.progress_bar.setValue(0)
        self.progress_label.setText("正在扫描文件…")
        worker = TaskWorker(
            lambda control, tell: watch.verify_target(self.watch, target, control, tell, resume=resume), self
        )
        worker.progress_data.connect(self._on_progress)
        worker.succeeded.connect(self._on_checked)
        worker.paused.connect(self._on_paused)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def on_pause(self) -> None:
        if self._worker is not None:
            self.btn_pause.setEnabled(False)
            self.progress_label.setText("正在等待已完成文件写入，即将暂停…")
            self._worker.control.pause()

    def _on_progress(self, info: dict[str, Any]) -> None:
        phase = info.get("phase")
        if phase == "stalled":
            self.progress_label.setText(
                f"疑似无响应，已 {info.get('idle', 0)} 秒无读取进展；可暂停，"
                f"持续 {STALL_TIMEOUT_SECONDS} 秒将中断并保存进度。\n{info.get('path', '')}"
            )
        elif phase in ("scan", "review", "io"):
            self.progress_bar.setRange(0, 0)
            stage = "结束前复查文件清单" if phase == "review" else "正在扫描或检查目录"
            self.progress_label.setText(f"{stage}… {info.get('path', '')}")
        elif phase == "hash":
            self.progress_bar.setRange(0, 1000)
            total = info.get("total_bytes") or 0
            done = info.get("bytes") or 0
            self.progress_bar.setValue(int((done / total if total else 0) * 1000))
            self.activity.emit(
                f"{getattr(self, '_activity_prefix', '单盘复检')}"
                f" {int((done / total if total else 0) * 100)}%"
            )
            rate = info.get("rate") or 0
            eta = info.get("eta") or 0
            if eta >= 3600:
                eta_text = f"{eta / 3600:.1f} 小时"
            elif eta > 0:
                eta_text = f"{eta / 60:.0f} 分钟"
            else:
                eta_text = "即将完成"
            self.progress_label.setText(
                f"正在读取并计算指纹 · {fmt_size(done)} / {fmt_size(total)}"
                f" · {rate / 1e6:.0f} MB/s · 剩余约 {eta_text}"
                f" · 已读 {info.get('files', 0):,} 个文件"
                f" · 断点沿用 {info.get('reused', 0):,} 个"
            )
        elif info.get("phase") == "compare":
            self.progress_label.setText("正在与基线比对…")

    def _on_checked(self, result: watch.WatchResult) -> None:
        self._set_busy(False)
        self.progress_box.hide()
        target = self.current_target()
        self._reload(select_id=target.id if target else None)

    def _on_paused(self) -> None:
        self._set_busy(False)
        self.progress_box.hide()
        target = self.current_target()
        self._reload(select_id=target.id if target else None)

    def _on_failed(self, message: str) -> None:
        self._set_busy(False)
        self.progress_box.hide()
        target = self.current_target()
        self._reload(select_id=target.id if target else None)
        self._warn(message)

    def _set_busy(self, busy: bool) -> None:
        if busy:
            self._detail_loader.cancel()
            self._changes_loader.cancel()
        self._busy = busy
        self.btn_check.setEnabled(not busy)
        self.btn_changes.setEnabled(not busy)
        self.btn_new.setEnabled(not busy)
        self.btn_remove.setEnabled(not busy)
        self.btn_reset.setEnabled(not busy)
        self.target_combo.setEnabled(not busy)
        self.btn_scope.setEnabled(not busy)
        self.btn_pause.setEnabled(busy)
        if not busy:
            self._refresh_actions()
        self.activity.emit(self._activity_text if busy else "")

    # ------------------------------------------------------------------ #
    # 结果渲染
    # ------------------------------------------------------------------ #
    def _set_cards(self, counts: dict[str, int], clean: bool) -> None:
        self.cards_box.show()
        self.card_same.set_value(f"{counts.get('same', 0):,}",
                                 theme.OK if clean else None)
        self.card_new.set_value(f"{counts.get('new', 0):,}")
        self.card_missing.set_value(f"{counts.get('missing', 0):,}",
                                    theme.WARN if counts.get("missing") else None)
        self.card_modified.set_value(f"{counts.get('modified', 0):,}")
        self.card_corrupt.set_value(f"{counts.get('corrupt', 0):,}",
                                    theme.CRIT if counts.get("corrupt") else None)
        self.card_unreadable.set_value(f"{counts.get('unreadable', 0):,}",
                                       theme.CRIT if counts.get("unreadable") else None)

    def _warn(self, message: str) -> None:
        box = QMessageBox(self)
        box.setWindowTitle("提示")
        box.setIcon(QMessageBox.Warning)
        box.setText(message)
        box.addButton("知道了", QMessageBox.AcceptRole)
        box.exec()
