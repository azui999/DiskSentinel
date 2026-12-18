"""冷备对页签：盘对管理 + 结构比对（快通道）+ 内容校验（慢通道，P2）。

交互原则与主窗口一致：全部手动触发、操作前确认、只读不写被扫描目录。
"""
from __future__ import annotations

import os
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import difftree, pairing, verify
from ..pairing import CompareResult, Pair, PairStore
from ..verify import VerifyResult
from ..file_io import IOClient, STALL_TIMEOUT_SECONDS
from ..runtime_log import get_logger
from ..history_details import issue_changes, result_tree
from . import theme
from .changes_dialog import ChangesDialog
from .common import BackgroundTasks, CountCard, StyledComboBox, TaskWorker, fmt_size as _fmt_size
from .diff_trees import DiffTrees


CATEGORY_TEXT = {
    **pairing.CATEGORY_TEXT,
    **verify.CATEGORY_EXTRA,
}

VerifyWorker = TaskWorker


class NewPairDialog(QDialog):
    """新建冷备对：两个路径 + 名称。支持盘根或任意子目录。"""

    def __init__(self, parent: QWidget | None, default_name: str) -> None:
        super().__init__(parent)
        self.setWindowTitle("新建冷备对")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        tip = QLabel(
            "选择互为冷备份的两个文件夹（整块盘选盘根，或只选要同步的子目录）。\n"
            "结构比对只读取文件名、大小和修改时间，不会读取内容或修改任何文件。"
        )
        tip.setObjectName("Muted")
        tip.setWordWrap(True)
        layout.addWidget(tip)

        def path_row(label: str, edit: QLineEdit) -> QWidget:
            box = QFrame()
            row = QHBoxLayout(box)
            row.setContentsMargins(0, 0, 0, 0)
            caption = QLabel(label)
            caption.setMinimumWidth(46)
            row.addWidget(caption)
            row.addWidget(edit, 1)
            btn = QPushButton("浏览…")
            btn.clicked.connect(lambda: self._pick(edit))
            row.addWidget(btn)
            return box

        self.name_edit = QLineEdit(default_name)
        layout.addWidget(self.name_edit)
        self.a_edit = QLineEdit()
        layout.addWidget(path_row("路径 A", self.a_edit))
        self.b_edit = QLineEdit()
        layout.addWidget(path_row("路径 B", self.b_edit))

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

    def _pick(self, edit: QLineEdit) -> None:
        start = edit.text() or "C:/"
        picked = QFileDialog.getExistingDirectory(self, "选择文件夹", start)
        if picked:
            edit.setText(picked)

    def _on_ok(self) -> None:
        path_a, path_b = self.a_edit.text().strip(), self.b_edit.text().strip()
        if not path_a or not path_b:
            self._warn("两个路径都要填写。")
            return
        if not os.path.isdir(path_a):
            self._warn(f"路径 A 无法访问：{path_a}\n请确认硬盘已接上、路径正确。")
            return
        if not os.path.isdir(path_b):
            self._warn(f"路径 B 无法访问：{path_b}\n请确认硬盘已接上、路径正确。")
            return
        if os.path.abspath(path_a).lower() == os.path.abspath(path_b).lower():
            self._warn("两个路径不能是同一个文件夹。")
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
    def pair_name(self) -> str:
        return self.name_edit.text().strip()


class PairTab(QWidget):
    # 长任务状态广播给主窗口（顶栏的"校验进行中"指示），空串表示空闲
    activity = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.store = PairStore()
        self._worker: VerifyWorker | None = None
        self._busy = False
        self._activity_text = "正在处理…"
        self._pairs: list[Pair] = []
        # 同一次刷新共用一个结果来源，避免统计、文件树和引导分别选到不同记录。
        self._result_source = ""
        self._result_record: dict[str, Any] | None = None
        self._content_reference: dict[str, Any] | None = None
        self._incremental_mode = False
        # 身份准备时在后台统计断点；点击开始时不在界面线程遍历缓存清单。
        self._prepared_pending: dict[bool, Any] = {}
        # 后台一次读取的摘要、断点及最近记录供全部展示逻辑复用，避免主线程再次查库。
        self._detail_loader = BackgroundTasks(self)
        self._changes_loader = BackgroundTasks(self)
        self._recent_result_runs: list[dict[str, Any]] = []
        self._stored_compare: dict[str, Any] | None = None
        self._stored_verify: dict[str, Any] | None = None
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
        title = QLabel("冷备对")
        title.setObjectName("SectionTitle")
        top.addWidget(title)
        self.pair_combo = StyledComboBox()
        self.pair_combo.setMinimumWidth(170)
        self.pair_combo.currentIndexChanged.connect(self._on_pair_selected)
        top.addWidget(self.pair_combo, 1)
        self.btn_new = QPushButton("新建冷备对")
        self.btn_new.clicked.connect(self.on_new)
        top.addWidget(self.btn_new)
        self.btn_remove = QPushButton("移除")
        self.btn_remove.setToolTip("移到回收站（保留比对历史，可恢复）")
        self.btn_remove.clicked.connect(self.on_remove)
        top.addWidget(self.btn_remove)
        layout.addLayout(top)

        self.btn_compare = QPushButton("开始结构比对")
        self.btn_compare.setToolTip(
            "扫描两侧的文件名、大小并比对（不读文件内容）。\n"
            "修改时间不参与判断——拷贝时间本来就会不同。\n"
            "能发现：缺文件 / 多文件 / 大小不同。"
        )
        self.btn_compare.clicked.connect(self.on_compare)
        self.btn_verify = QPushButton("完整内容校验")
        self.btn_verify.setToolTip(
            "读取两侧每个文件的内容计算 SHA-256 并比对（只读，不修改文件）。\n"
            "能发现文件名和大小都一样、内容却不同的情况。\n"
            "首次校验要读完所有文件，大目录需要较长时间；支持暂停，"
            "下次校验自动沿用已完成部分。"
        )
        self.btn_verify.clicked.connect(self.on_verify)
        self.btn_incremental = QPushButton("增量内容校验")
        self.btn_incremental.setToolTip(
            "补拷贝或修复后使用：重新扫描两侧，重读新增、变动和历史有问题的文件。\n"
            "其余匹配文件沿用历史指纹，本次不重新读取；定期检查请使用完整内容校验。"
        )
        self.btn_incremental.clicked.connect(self.on_incremental_verify)
        self.btn_changes = QPushButton("与上次对比")
        self.btn_changes.setToolTip(
            "把最近两次运行的问题文件对比一下：哪些是这次新坏的、哪些已经修好了。\n"
            "与页面当前展示的检查类型一致，只比较最近两次同类记录。"
        )
        self.btn_changes.clicked.connect(self.on_compare_with_last)

        # 信息卡
        self.info_card = QFrame()
        self.info_card.setObjectName("Card")
        info_layout = QVBoxLayout(self.info_card)
        info_layout.setContentsMargins(16, 12, 16, 12)
        info_layout.setSpacing(6)
        self.lbl_pair_name = QLabel("未选择冷备对")
        self.lbl_pair_name.setStyleSheet("font-size:15px; font-weight:600;")

        def side_badge(letter: str) -> QLabel:
            badge = QLabel(letter)
            badge.setFixedSize(22, 22)
            badge.setAlignment(Qt.AlignCenter)
            badge.setStyleSheet(
                f"background:{theme.ACCENT_SOFT}; color:{theme.ACCENT};"
                "border-radius:6px; font-weight:600; font-size:11px;"
            )
            return badge

        self.lbl_path_a = QLabel("—")
        self.lbl_path_b = QLabel("—")
        self.lbl_path_a.setObjectName("Muted")
        self.lbl_path_b.setObjectName("Muted")
        for lbl in (self.lbl_path_a, self.lbl_path_b):
            lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            lbl.setWordWrap(True)

        def path_row(letter: str, label: QLabel) -> QWidget:
            row = QFrame()
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(8)
            row_layout.addWidget(side_badge(letter))
            row_layout.addWidget(label, 1)
            return row

        self.row_a = path_row("A", self.lbl_path_a)
        self.row_b = path_row("B", self.lbl_path_b)
        self.lbl_last = QLabel("尚未比对过")
        self.lbl_last.setObjectName("Faint")
        self.lbl_last.setWordWrap(True)
        # 新建、结构检查和内容检查后分别说明下一步，不要求用户先理解所有按钮。
        self.lbl_next = QLabel("")
        self.lbl_next.setObjectName("PairGuide")
        self.lbl_next.setWordWrap(True)
        info_layout.addWidget(self.lbl_pair_name)
        info_layout.addWidget(self.row_a)
        info_layout.addWidget(self.row_b)
        info_layout.addWidget(self.lbl_last)
        info_layout.addWidget(self.lbl_next)
        info_layout.setAlignment(Qt.AlignTop)
        # 信息放左侧，两种检查在右侧上下排列，共用一行以节省纵向空间。
        summary_row = QHBoxLayout()
        summary_row.setSpacing(12)
        summary_row.addWidget(self.info_card, 2)

        # 两种检查分别说明范围、限制和耗时；管理与历史操作不与主要动作混排。
        self.actions_box = QWidget()
        action_layout = QVBoxLayout(self.actions_box)
        action_layout.setContentsMargins(0, 0, 0, 0)
        action_layout.setSpacing(12)

        def check_card(title: str, scope: str, detail: str, button: QPushButton, extra: QPushButton | None = None) -> QFrame:
            """把检查范围与原有操作按钮放在一起，用户无需悬停就能知道区别。"""
            card = QFrame()
            card.setObjectName("Card")
            # 按钮放在说明右侧，避免右侧两张卡片叠放后又占用过多高度。
            body = QHBoxLayout(card)
            body.setContentsMargins(14, 10, 14, 10)
            body.setSpacing(12)
            text = QVBoxLayout()
            text.setSpacing(5)
            heading = QLabel(title)
            heading.setObjectName("SectionTitle")
            heading.setWordWrap(True)
            text.addWidget(heading)
            scope_label = QLabel(scope)
            scope_label.setObjectName("Muted")
            scope_label.setWordWrap(True)
            text.addWidget(scope_label)
            detail_label = QLabel(detail)
            detail_label.setObjectName("Faint")
            detail_label.setWordWrap(True)
            text.addWidget(detail_label)
            body.addLayout(text, 1)
            buttons = QVBoxLayout()
            buttons.setSpacing(6)
            buttons.addWidget(button)
            if extra:
                buttons.addWidget(extra)
            body.addLayout(buttons)
            return card

        action_layout.addWidget(check_card(
            "结构比对 · 快速检查文件是否齐全",
            "比较相对路径、文件名和大小，不读取文件内容。",
            "找出缺失、多出和大小不同的文件；速度较快，不能判断内容是否一致。",
            self.btn_compare,
        ), 1)
        action_layout.addWidget(check_card(
            "内容校验 · 核对文件清单与内容",
            "完整校验：重新读取全部文件，适合定期检查长期存放的数据。",
            "增量校验：只重读新增、变动和历史问题文件，适合补复制、修复后确认。两种模式均先扫描两侧清单，可暂停继续。",
            self.btn_verify, self.btn_incremental,
        ), 1)
        summary_row.addWidget(self.actions_box, 3)
        layout.addLayout(summary_row)

        # 有检测记录后才展示结果，避免新建冷备对时满屏空卡片和空文件树。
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
        self.btn_scope.setToolTip("查看检查范围、主动排除项与读取异常详情")
        self.btn_scope.clicked.connect(self._show_scope)
        result_header.addWidget(self.btn_scope)
        result_header.addWidget(self.btn_changes)
        results_layout.addLayout(result_header)

        # 统计卡行
        cards = QHBoxLayout()
        cards.setSpacing(10)
        self.card_same = CountCard("匹配文件", "结构比对仅表示路径和大小匹配；内容校验还会核对文件内容指纹。")
        self.card_only_a = CountCard("只在 A", "只有 A 侧有、B 侧缺失的文件（通常是漏同步）")
        self.card_only_b = CountCard("只在 B", "只有 B 侧有、A 侧缺失的文件（通常是 B 侧多出来的）")
        self.card_size = CountCard("大小不同", "同名文件两侧大小不一样，多半是没拷完或被截断")
        self.card_content = CountCard(
            "内容不同", "大小相同但 SHA-256 指纹不同，说明两侧内容不一致；需要进一步核实哪一份正确。"
        )
        self.card_history_missing = CountCard("历史两侧缺失", "历史路径本次两侧均未找到；删除或改名不等于内容修复。")
        for card in (self.card_same, self.card_only_a, self.card_only_b,
                     self.card_size, self.card_content, self.card_history_missing):
            cards.addWidget(card, 1)
        results_layout.addLayout(cards)

        # 进度区（内容校验运行时显示）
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
        self.progress_label.setWordWrap(True)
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
        # 只接纳逐项核实的历史变化，不批量重建整个冷备对的参照。
        self.btn_accept_history = QPushButton("确认历史内容变化…")
        self.btn_accept_history.setToolTip("勾选已核实的文件，将所选记录中的一致版本作为后续参照；不会修改文件或过去的检查结果。")
        self.btn_accept_history.clicked.connect(self.on_accept_history)
        self.btn_accept_history.hide()
        results_layout.addWidget(self.btn_accept_history, 0, Qt.AlignLeft)

        # 差异明细：左右两棵对齐的文件树（同步滚动），问题文件标红
        self.diff_view = DiffTrees()
        results_layout.addWidget(self.diff_view, 1)
        layout.addWidget(self.results_box, 1)

        # 与单盘自检统一：无目标时把标题、说明和新建入口集中放在页面中央。
        self.empty_box = QFrame()
        empty_layout = QVBoxLayout(self.empty_box)
        empty_layout.setSpacing(14)
        empty_layout.addStretch(1)
        empty_title = QLabel("还没有冷备对")
        empty_title.setObjectName("SectionTitle")
        empty_title.setAlignment(Qt.AlignCenter)
        empty_layout.addWidget(empty_title)
        self.empty_hint = QLabel(
            "选择互为备份的两块硬盘或两个文件夹，建立一个冷备对。\n"
            "建立后，可检查文件是否齐全，再校验内容是否一致。"
        )
        self.empty_hint.setObjectName("Muted")
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setAlignment(Qt.AlignCenter)
        empty_layout.addWidget(self.empty_hint)
        empty_new = QPushButton("新建冷备对")
        empty_new.setObjectName("Primary")
        empty_new.clicked.connect(self.on_new)
        empty_layout.addWidget(empty_new, 0, Qt.AlignHCenter)
        empty_layout.addStretch(1)
        layout.addWidget(self.empty_box, 1)
        self.idle_space = QWidget()
        layout.addWidget(self.idle_space, 1)

    # ------------------------------------------------------------------ #
    # 状态刷新
    # ------------------------------------------------------------------ #
    def _reload(self, select_id: int | None = None) -> None:
        self._pairs = self.store.pairs()
        self.pair_combo.blockSignals(True)
        self.pair_combo.clear()
        for pair in self._pairs:
            self.pair_combo.addItem(pair.name, pair.id)
        self.pair_combo.blockSignals(False)

        index = -1
        if select_id is not None:
            index = self.pair_combo.findData(select_id)
        if index < 0 and self._pairs:
            index = 0
        self.pair_combo.setCurrentIndex(index)
        self._refresh_detail()

        has = bool(self._pairs)
        self.pair_combo.setVisible(has)
        self.btn_new.setVisible(has)
        self.info_card.setVisible(has)
        self.actions_box.setVisible(has)
        self.btn_remove.setVisible(has)
        self.btn_remove.setEnabled(has and not self._busy)
        self.btn_compare.setEnabled(has and not self._busy and not self._detail_loading)
        self.btn_verify.setEnabled(has and not self._busy and not self._detail_loading)
        self.btn_incremental.setEnabled(has and self._content_reference is not None and not self._busy and not self._detail_loading)
        self.empty_box.setVisible(not has)
        if not has:
            self.results_box.hide()
            self.idle_space.hide()
            self._reset_cards()
            self.status_label.setText("")
            self.diff_view.clear()

    def _reset_cards(self) -> None:
        for card in (self.card_same, self.card_only_a, self.card_only_b,
                     self.card_size, self.card_content, self.card_history_missing):
            card.set_value("—")

    def current_pair(self) -> Pair | None:
        index = self.pair_combo.currentIndex()
        if index < 0 or index >= len(self._pairs):
            return None
        return self._pairs[index]

    def _on_pair_selected(self, _index: int) -> None:
        self._refresh_detail()

    def _refresh_detail(self) -> None:
        """摘要、断点统计和首层明细统一在后台读取，切换目标只接纳最新请求。"""
        self._changes_loader.cancel()
        self.btn_accept_history.hide()
        pair = self.current_pair()
        if pair is None:
            self._detail_loader.cancel()
            self._result_source, self._result_record = "", None
            self._content_reference = None
            return
        self._detail_loading = True
        self._result_source, self._result_record = "", None
        self._content_reference = None
        self._prepared_pending = {}
        self.diff_view.clear()
        self._reset_cards()
        self.results_box.show()
        self.idle_space.hide()
        self.result_label.setText("正在读取检查记录…")
        self.status_label.setText("正在加载摘要和第一层目录…")
        for button in (self.btn_verify, self.btn_incremental, self.btn_compare, self.btn_changes):
            button.setEnabled(False)
        self.lbl_pair_name.setText(pair.name)
        self.lbl_path_a.setText(pair.path_a)
        self.lbl_path_b.setText(pair.path_b)

        def load(control: Any, _tell: Any) -> Any:
            source, record = difftree.latest_result(self.store, pair.id)
            reference = verify.last_verify(self.store, pair.id, successful_only=True)
            recent = (verify.recent_runs(self.store, pair.id, 2) if source == "verify"
                      else self.store.recent_runs(pair.id, 2))
            pending = {mode: verify.pending_run(self.store, pair.id, mode) for mode in (False, True)}
            root = None
            if record:
                kind = "verify" if source == "verify" else "compare"
                rid = record["verify_run_id"] if source == "verify" else record["run_id"]
                root = result_tree(self.store, kind, rid, record, control)
            return source, record, reference, recent, pending, root, self.store.last_run(pair.id), verify.last_verify(self.store, pair.id)

        self._detail_loader.submit(load, lambda data: self._show_detail(pair, data), self._detail_failed)

    def _detail_failed(self, message: str) -> None:
        self._detail_loading = False
        self.diff_view.clear()
        self.result_label.setText("检查结果读取失败")
        self.status_label.setText(f"读取检查结果失败：{message}。请重新选择目标后重试。")
        self.btn_compare.setEnabled(not self._busy)
        self.btn_verify.setEnabled(not self._busy)

    def _show_detail(self, pair: Pair, data: Any) -> None:
        self._detail_loading = False
        (self._result_source, self._result_record, self._content_reference, self._recent_result_runs,
         self._prepared_pending, root, self._stored_compare, self._stored_verify) = data
        self.btn_compare.setEnabled(not self._busy)
        self.btn_verify.setEnabled(not self._busy)
        self.btn_verify.setText("完整内容校验")
        self.btn_incremental.setText("增量内容校验")
        self.lbl_pair_name.setText(pair.name)
        self.lbl_path_a.setText(pair.path_a)
        self.lbl_path_b.setText(pair.path_b)
        for side, label in (("a", self.lbl_path_a), ("b", self.lbl_path_b)):
            identity = getattr(pair, f"identity_{side}")
            label.setToolTip(f"卷标：{identity.get('label') or '未绑定'}\n卷标识：{identity.get('volume') or '首次检查时确认'}")
        self._render_last_run()
        self._render_stored_cards(pair)
        self._load_tree(pair, root)
        self._update_workflow()
        self.btn_accept_history.setVisible(
            self._result_source == "verify" and self._result_record is not None
            and self._result_record.get("status") == "finished"
            and bool(self._result_record.get("counts", {}).get("history_changed"))
        )

    def _update_workflow(self) -> None:
        """根据已有记录解释下一步，并明确当前结果检查过的范围。"""
        pair = self.current_pair()
        if pair is None:
            return
        self.btn_incremental.setEnabled(self._content_reference is not None and not self._busy)
        summary = self._result_record if self._result_source == "compare" else None
        last = self._result_record if self._result_source == "verify" else None
        has_result = bool(summary or last)
        self.results_box.setVisible(has_result)
        self.idle_space.setVisible(not has_result)
        recommend_compare = not last
        if last:
            if last.get("error_count"):
                self.lbl_next.setText(
                    "上次流程已结束，但存在读取或扫描异常，尚未完整完成。请查看【检查说明】并继续完整校验；"
                    + ("增量校验可用，参照此前无读取异常的完成记录。" if self._content_reference else
                       "增量暂不可用：需要先完成一次无读取异常的内容校验。")
                )
            else:
                self.lbl_next.setText("补复制或修复后，可用【增量内容校验】确认；定期排查长期存放的数据问题，请使用【完整内容校验】。")
            mode = "增量内容校验 · 其余沿用历史" if last.get("incremental") else "完整内容校验"
            self.result_label.setText(f"当前展示：{mode} · {str(last['timestamp'])[:19]}")
            runs = self._recent_result_runs
        elif summary:
            different = bool(summary.get("errors")) or any(summary.get("counts", {}).get(key) for key in ("only_a", "only_b", "size_diff", "mtime_diff"))
            recommend_compare = different and self._content_reference is None
            self.lbl_next.setText(
                "结构比对发现差异。补复制后可进行内容校验；已有内容记录时用增量校验，无需重新读取全部旧文件。"
                if different else "本次文件结构已一致，内容本次未校验。如需确认内容一致，可直接做【内容校验】。"
            )
            self.result_label.setText(f"当前展示：结构比对 · {str(summary['timestamp'])[:19]} · 文件内容本次未校验")
            runs = self._recent_result_runs
        else:
            self.lbl_next.setText("冷备对已建立。两种检查可独立运行：快速核对文件清单选【结构比对】，确认文件内容选【内容校验】。")
            runs = []
        self.btn_changes.setEnabled(len(runs) >= 2 and not self._busy)
        self.btn_changes.setToolTip(
            "对比最近两次同类检查的问题文件，查看新增和已解决的差异。"
            if len(runs) >= 2 else "完成至少两次同类检查后，才能与上次结果对比。"
        )
        # 推荐动作只改变视觉强调，两个检查始终可直接运行，不强制执行顺序。
        self._recommend_check(recommend_compare)
        if not self._busy:
            pending = []
            for incremental, button in ((False, self.btn_verify), (True, self.btn_incremental)):
                record = self._prepared_pending.get(incremental)
                if record:
                    button.setText("继续增量校验" if incremental else "继续完整校验")
                    pending.append(f"{'增量' if incremental else '完整'}校验 {record['started']}，已保存 {record['saved_files']:,} 个文件")
            if pending:
                self.lbl_next.setText(
                    "发现未完成任务：" + "；".join(pending) + "。点击对应按钮选择继续或从头开始。"
                    + ("增量暂不可用：尚无完整完成且无读取异常的内容记录。" if self._content_reference is None else "")
                )

    def _recommend_check(self, structural: bool, incremental: bool | None = None) -> None:
        """突出当前建议操作，暂停后可以把重点切换到继续校验。"""
        use_incremental = self._content_reference is not None if incremental is None else incremental
        for button, primary in (
            (self.btn_compare, structural),
            (self.btn_verify, not structural and not use_incremental),
            (self.btn_incremental, not structural and use_incremental),
        ):
            name = "Primary" if primary else ""
            if button.objectName() != name:
                button.setObjectName(name)
                button.style().unpolish(button)
                button.style().polish(button)
                button.update()

    def _render_stored_cards(self, pair: Pair) -> None:
        """统计卡与当前文件树使用同一份最近完成记录。"""
        if self._result_record is None:
            self._reset_cards()
            self.status_label.clear()
            return
        counts = self._result_record.get("counts", {})
        clean = not self._result_record.get("errors") and not self._result_record.get("error_count") and not any(counts.get(key) for key in CATEGORY_TEXT)
        # 摘要也从当前记录重建，切换冷备对时不能残留另一对的检查结论。
        self._render_result(counts, clean=clean, clean_text=None, content_checked=self._result_source == "verify")
        if self._result_source == "verify":
            record = self._result_record
            resumed = record.get("resumed_files", 0) if record.get("incremental") else record.get("reused_files", 0)
            inherited = max(0, record.get("reused_files", 0) - resumed)
            scope = f"本次读取 {record.get('hashed_files', 0):,} 个 · 断点续跑 {resumed:,} 个 · 沿用历史 {inherited:,} 个（两侧合计）"
            if record.get("incremental"):
                conclusion = "增量校验未发现差异。" if clean else "增量校验仍有差异或读取异常，请查看明细。"
                self.status_label.setText(conclusion + "\n" + scope + "；沿用历史的文件本次未重新读取。")
            else:
                self.status_label.setText(self.status_label.text() + "\n" + scope)
            if record.get("removed_files"):
                self.status_label.setText(self.status_label.text() + f" 原问题中有 {record['removed_files']:,} 项已从两侧移除，不计作内容修复。")
            if record.get("error_count"):
                self.status_label.setText(self.status_label.text() + f" 存在 {record['error_count']:,} 条读取或扫描异常，未完成的部分不能判为一致。")
            self.status_label.setToolTip("\n".join(record.get("errors", [])))
        elif self._result_record.get("errors"):
            self.status_label.setText("结构扫描存在异常，不能确认文件齐全。请查看【检查说明】。")
        self.status_label.setToolTip(verify.scope_text(self._result_record.get("scope", {}))
                                     + "\n" + "\n".join(self._result_record.get("errors", [])))

    def _load_tree(self, pair: Pair, root: Any) -> None:
        """只展示后台已准备的首层数据，其余目录展开时读取。"""
        record = self._result_record or {}
        source = ("增量内容校验" if record.get("incremental") else "完整内容校验") if self._result_source == "verify" else "结构比对"
        if root is None:
            self.diff_view.clear()
            return
        self.diff_view.set_tree(
            root, pair.path_a, pair.path_b, source,
            coverage_complete=not bool(self._result_record and (self._result_record.get("error_count") or self._result_record.get("errors"))),
        )

    def _render_last_run(self) -> None:
        pair = self.current_pair()
        if pair is None:
            return
        parts = []
        summary = self._stored_compare
        if summary:
            counts = summary.get("counts", {})
            pieces = [f"一致 {counts.get('same', 0):,}"]
            for key, text in (("only_a", "只在A"), ("only_b", "只在B"),
                              ("size_diff", "大小不同"), ("mtime_diff", "时间不同")):
                if counts.get(key, 0):
                    pieces.append(f"{text} {counts[key]:,}")
            verdict = "结构一致" if len(pieces) == 1 else "有差异"
            parts.append(f"结构比对：{str(summary['timestamp'])[:19]} · {verdict}（{' / '.join(pieces)}）")
        last = self._stored_verify
        if last:
            counts = last["counts"]
            quick = "· 增量校验" if last.get("incremental") else "· 完整校验"
            if last.get("error_count"):
                parts.append(f"内容校验：{str(last['timestamp'])[:19]}{quick} · 存在读取或扫描异常")
            elif any(counts.get(key) for key in CATEGORY_TEXT):
                # 缺失文件同样代表内容校验有差异，不能仅看指纹差异就宣称全部一致。
                differences = " / ".join(f"{text} {counts[key]:,}" for key, text in CATEGORY_TEXT.items() if counts.get(key))
                parts.append(
                    f"内容校验：{str(last['timestamp'])[:19]}{quick} · 有差异（{differences}）"
                )
            else:
                hours = last.get("seconds", 0) / 3600
                parts.append(
                    f"内容校验：{str(last['timestamp'])[:19]}{quick} · {'未发现差异，其余沿用历史' if last.get('incremental') else '内容全部一致'}"
                    f"（校验 {last.get('hashed_files', 0) + last.get('reused_files', 0):,} 个文件"
                    f"，用时 {hours:.1f} 小时）"
                )
            if last.get("last_full_timestamp"):
                parts.append(f"最近完整校验：{str(last['last_full_timestamp'])[:19]}")
        self.lbl_last.setText(" · ".join(parts) if parts else "尚未比对过")

    # ------------------------------------------------------------------ #
    # 动作
    # ------------------------------------------------------------------ #
    def _show_scope(self) -> None:
        """主动排除不等于读取失败，详情按两类分开显示。"""
        record = self._result_record or {}
        box = QMessageBox(self)
        box.setWindowTitle("检查范围与异常")
        box.setText(verify.scope_text(record.get("scope", {})))
        errors = record.get("errors", [])
        box.setInformativeText(f"读取或扫描异常：{record.get('error_count', len(errors))} 条。"
                               + ("展开详情查看路径和原因。" if errors else ""))
        if errors:
            box.setDetailedText("\n".join(errors))
        if record.get("scope", {}).get("history_reference") == "confirmed":
            box.setInformativeText(box.informativeText() + "\n同侧历史指纹参照：各文件已确认的版本；首次采用历史中最早的两侧一致版本。")
        elif record.get("history_timestamp"):
            box.setInformativeText(box.informativeText() + f"\n同侧历史指纹参照：{record['history_timestamp']}")
        box.exec()

    def _prepare_pair(self, callback: Any) -> None:
        """身份探测在后台执行，旧盘符被占用时只寻找已绑定的原卷。"""
        if self._busy or self._detail_loading:
            return
        pair = self.current_pair()
        if pair is None:
            return
        self._activity_text = "确认硬盘连接…"
        self._set_busy(True)

        def resolve(control: Any, tell: Any) -> Any:
            with IOClient(control, tell) as reader:
                resolved = reader.resolve(pair)
            tell({"phase": "prepare"})
            pending = {mode: verify.pending_run(self.store, pair.id, mode) for mode in (False, True)}
            control.check()
            return resolved, pending

        worker = VerifyWorker(resolve, self)
        worker.progress_data.connect(self._on_verify_progress)
        worker.succeeded.connect(lambda result: self._on_pair_ready(pair, result, callback))
        worker.failed.connect(self._on_failed)
        worker.paused.connect(self._on_verify_paused)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def _on_pair_ready(self, pair: Pair, prepared: Any, callback: Any) -> None:
        if not self.isEnabled():
            return
        resolved, self._prepared_pending = prepared
        self._set_busy(False)
        first = not pair.identity_a or not pair.identity_b
        moved = resolved[0][0] != pair.path_a or resolved[1][0] != pair.path_b
        same_disk = bool(resolved[0][1].get("disk") and
                         resolved[0][1]["disk"] == resolved[1][1].get("disk"))
        if (resolved[0][1]["volume"], resolved[0][1]["relative"].lower()) == (
                resolved[1][1]["volume"], resolved[1][1]["relative"].lower()):
            self._warn("两侧实际指向同一个目录，无法作为冷备对进行检查。")
            return
        if first or moved or same_disk:
            box = QMessageBox(self)
            box.setWindowTitle("确认冷备硬盘")
            box.setText("首次使用，请确认两侧硬盘与目录。" if first else
                        "已找到原硬盘，请确认更新后的路径。" if moved else "两侧位于同一块物理硬盘。")
            info = []
            for side, (path, identity) in zip(("A", "B"), resolved):
                old = getattr(pair, f"path_{side.lower()}")
                info.append(f"{side}：{path}（卷标：{identity.get('label') or '无'}）"
                            + (f"\n原路径：{old}" if path != old else ""))
            if same_disk:
                info.append("两侧不是独立硬盘备份，物理硬盘故障可能同时影响两份数据。")
            box.setInformativeText("\n".join(info))
            confirm = box.addButton("确认并继续", QMessageBox.AcceptRole)
            cancel = box.addButton("取消", QMessageBox.RejectRole)
            box.setDefaultButton(cancel)
            box.exec()
            if box.clickedButton() is not confirm:
                return
        try:
            self.store.bind(pair, resolved)
        except Exception as exc:
            self._warn(f"保存硬盘身份失败：{exc}")
            return
        # 身份确认只更新路径与卷信息，避免每次开始都重新读取、构建整盘历史文件树。
        for side, (path, identity) in zip(("a", "b"), resolved):
            setattr(pair, f"path_{side}", path)
            setattr(pair, f"identity_{side}", identity)
            getattr(self, f"lbl_path_{side}").setText(path)
        callback(pair)

    def on_new(self) -> None:
        if self._busy:
            return
        default = f"冷备对 {len(self._pairs) + 1}"
        dialog = NewPairDialog(self, default)
        if dialog.exec() != QDialog.Accepted:
            return
        try:
            pair = self.store.add(dialog.pair_name, dialog.a_edit.text(), dialog.b_edit.text())
        except pairing.PairError as exc:
            self._warn(str(exc))
            return
        self._reload(select_id=pair.id)

    def on_remove(self) -> None:
        if self._busy:
            return
        pair = self.current_pair()
        if pair is None:
            return
        box = QMessageBox(self)
        box.setWindowTitle("移除冷备对")
        box.setIcon(QMessageBox.Question)
        box.setText(f"把「{pair.name}」移到回收站？")
        box.setInformativeText(
            "配对关系和比对历史都会保留，可在底部状态栏的【回收站】里恢复。\n"
            "两块硬盘上的文件不会有任何改动。"
        )
        confirm = box.addButton("移到回收站", QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(confirm)
        box.exec()
        if box.clickedButton() is not confirm:
            return
        try:
            self.store.remove(pair.id)
        except pairing.PairError as exc:
            self._warn(str(exc))
            return
        self._reload()

    # -- 与上次对比 ------------------------------------------------------- #
    def on_accept_history(self) -> None:
        """默认不勾选任何文件，明确确认范围后只更新这些文件的未来参照。"""
        pair, record = self.current_pair(), self._result_record
        if self._busy or pair is None or self._result_source != "verify" or not record:
            return
        try:
            rows = verify.pending_history_changes(self.store, pair.id, record["verify_run_id"])
        except Exception as exc:
            self._warn(f"读取待确认文件失败：{exc}")
            return
        if not rows:
            QMessageBox.information(self, "没有待确认文件", "本次记录的历史变化已确认，或已没有可确认文件。原检查记录保持原样，请再次校验查看当前结论。")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("确认历史内容变化")
        dialog.resize(680, 440)
        layout = QVBoxLayout(dialog)
        explanation = QLabel(
            "以下文件在所选记录中两侧一致，但与已确认指纹不同。\n"
            "请只勾选你已核实为正确版本的文件。确认采用该记录中的版本，不读取或修改磁盘文件；"
            "其他文件的参照及历史检查结论保持原样。"
        )
        explanation.setWordWrap(True)
        layout.addWidget(explanation)
        files = QListWidget()
        for row in rows:
            item = QListWidgetItem(row["display"])
            item.setData(Qt.UserRole, row["key"])
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)
            files.addItem(item)
        layout.addWidget(files, 1)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        confirm = QPushButton("确认勾选的文件")
        confirm.setEnabled(False)
        files.itemChanged.connect(lambda _item: confirm.setEnabled(any(
            files.item(i).checkState() == Qt.Checked for i in range(files.count())
        )))
        confirm.clicked.connect(dialog.accept)
        cancel = QPushButton("取消")
        cancel.clicked.connect(dialog.reject)
        cancel.setDefault(True)
        buttons.addWidget(confirm)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)
        if dialog.exec() != QDialog.Accepted:
            return
        keys = [files.item(i).data(Qt.UserRole) for i in range(files.count())
                if files.item(i).checkState() == Qt.Checked]
        try:
            count = verify.accept_history_changes(self.store, pair.id, record["verify_run_id"], keys)
        except Exception as exc:
            self._warn(f"确认历史变化失败：{exc}")
            return
        QMessageBox.information(self, "已更新所选文件参照", f"已确认 {count:,} 个文件。请再次校验查看当前结论；过去的检查记录不会改写。")

    def on_compare_with_last(self) -> None:
        if self._busy or self._detail_loading:
            return
        pair = self.current_pair()
        if pair is None:
            return
        kind = "verify" if self._result_source == "verify" else "compare"
        self.btn_changes.setEnabled(False)
        self.status_label.setText("正在后台对比两次检查的问题清单…")

        def load(control: Any, _tell: Any) -> Any:
            runs = (verify.recent_runs(self.store, pair.id, 2) if kind == "verify"
                    else self.store.recent_runs(pair.id, 2))
            changes = issue_changes(self.store, kind, runs[0]["run_id"], runs[1]["run_id"], control) if len(runs) >= 2 else []
            return runs, changes

        self._changes_loader.submit(load, lambda data: self._show_changes(data, kind), self._changes_failed)

    def _changes_failed(self, message: str) -> None:
        self.btn_changes.setEnabled(not self._busy and not self._detail_loading)
        self.status_label.setText(f"读取历史对比失败：{message}")

    def _show_changes(self, data: Any, kind: str) -> None:
        runs, changes = data
        self._update_workflow()
        pair = self.current_pair()
        if pair:
            self._render_stored_cards(pair)
        if len(runs) < 2:
            QMessageBox.information(
                self,
                "还没有可对比的记录",
                f"这个冷备对目前只有 {len(runs)} 次{'内容校验' if kind == 'verify' else '结构比对'}记录。\n"
                "再跑一次之后，就能看出哪些文件是新出现的问题。",
            )
            return

        ChangesDialog(
            changes,
            f"本次（{runs[0]['timestamp']}）",
            f"上次（{runs[1]['timestamp']}）",
            self,
        ).exec()

    # -- 结构比对 --------------------------------------------------------- #
    def on_compare(self) -> None:
        self._prepare_pair(self._start_compare)

    def _start_compare(self, pair: Pair) -> None:
        box = QMessageBox(self)
        box.setWindowTitle("确认结构比对")
        box.setIcon(QMessageBox.Question)
        box.setText(f"即将扫描并比对「{pair.name}」的两侧：")
        box.setInformativeText(
            f"A：{pair.path_a}\nB：{pair.path_b}\n\n"
            "只读取文件名、大小、修改时间，不读文件内容，不修改任何文件。\n"
            "文件数量多时需要几分钟，期间请保持硬盘连接。"
        )
        confirm = box.addButton("开始比对", QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(confirm)
        box.exec()
        if box.clickedButton() is not confirm:
            return

        self._activity_text = "结构比对中…"
        self._set_busy(True)
        self.status_label.setText("正在准备…")
        worker = VerifyWorker(
            lambda control, tell: pairing.run_compare(self.store, pair, tell, control), self
        )
        worker.progress_data.connect(self._on_text_progress)
        worker.succeeded.connect(self._on_compared)
        worker.failed.connect(self._on_failed)
        worker.paused.connect(self._on_verify_paused)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def _on_compared(self, result: tuple[CompareResult, int]) -> None:
        self._set_busy(False)
        compare, _run_id = result
        self._render_result(compare.counts, clean=compare.is_clean, clean_text=None)
        self._refresh_detail()

    # -- 内容校验 --------------------------------------------------------- #
    def on_verify(self) -> None:
        self._start_verify(incremental=False)

    def on_incremental_verify(self) -> None:
        self._start_verify(incremental=True)

    def _start_verify(self, *, incremental: bool, pair: Pair | None = None) -> None:
        """完整与增量共用执行流程，模式在开始前明确说明，避免沿用范围含糊。"""
        if self._busy:
            return
        if pair is None:
            self._prepare_pair(lambda ready: self._start_verify(incremental=incremental, pair=ready))
            return
        reference = self._content_reference if incremental else None
        if incremental and reference is None:
            self._warn("请先完成一次完整内容校验，再使用增量校验检查新增、变动和修复后的文件。")
            return
        mode = "增量内容校验" if incremental else "完整内容校验"
        resume = True
        pending = self._prepared_pending.get(incremental)
        if pending:
            choice = QMessageBox(self)
            choice.setWindowTitle("发现未完成校验")
            choice.setText(f"{pending['started']} 的{mode}未完成，已保存 {pending['saved_files']:,} 个文件。")
            choice.setInformativeText("继续会复查目录和元数据，重读未完成、失败及已变化文件；断点中已完成的文件不会重新读取内容。\n"
                                      "如果任务已搁置较长时间，建议从头进行完整校验。")
            carry = choice.addButton("继续上次任务", QMessageBox.AcceptRole)
            fresh = choice.addButton("重新执行增量" if incremental else "从头完整校验", QMessageBox.ActionRole)
            choice.addButton("取消", QMessageBox.RejectRole)
            choice.exec()
            if choice.clickedButton() not in (carry, fresh):
                return
            resume = choice.clickedButton() is carry
        box = QMessageBox(self)
        box.setWindowTitle(f"确认{mode}")
        box.setIcon(QMessageBox.Question)
        box.setText(f"即将对「{pair.name}」进行{mode}：")
        scope = (
            f"· 参照最近完成记录：{str(reference['timestamp'])[:19]}\n"
            "· 重新扫描两侧全部文件清单\n"
            "· 新增、任一侧变动及上次有问题的文件，强制重新读取两侧\n"
            "· 其余匹配文件沿用历史指纹，本次不重新读取\n"
            "· 用于补复制和修复后确认，不代替定期完整校验\n"
            if reference else
            "· 重新扫描两侧全部文件清单，读取全部文件内容\n"
            "· 用于检查长期存放后出现的内容变化，耗时可能较长\n"
        )
        box.setInformativeText(
            f"A：{pair.path_a}\nB：{pair.path_b}\n\n"
            + scope + "· 支持同模式断点续跑，只读文件，不修改内容\n"
            "· 校验期间请保持连接，不要修改或替换被检查的文件"
        )
        confirm = box.addButton("开始校验", QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(confirm)
        box.exec()
        if box.clickedButton() is not confirm:
            return
        self._incremental_mode = incremental
        self._activity_text = f"{mode} 0%"
        self._set_busy(True)
        self.progress_box.show()
        self.progress_bar.setValue(0)
        self.progress_label.setText("正在准备…")
        worker = VerifyWorker(
            lambda control, tell: verify.verify_pair(
                self.store, pair, control, tell, incremental=incremental, resume=resume
            ),
            self,
        )
        worker.progress_data.connect(self._on_verify_progress)
        worker.succeeded.connect(self._on_verified)
        worker.paused.connect(self._on_verify_paused)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def on_pause(self) -> None:
        if self._worker is not None:
            self.btn_pause.setEnabled(False)
            self.progress_label.setText("正在等待已完成文件写入，即将暂停…")
            self._worker.control.pause()

    def _on_verify_progress(self, info: dict[str, Any]) -> None:
        phase = info.get("phase")
        if phase == "prepare":
            self.progress_label.setText("正在读取上次校验状态与断点…")
        elif phase in ("cache", "save"):
            self.progress_bar.setRange(0, 0)
            self.progress_label.setText("正在核对可沿用的历史指纹与断点…" if phase == "cache" else "正在保存本次文件清单与断点…")
        elif phase == "history":
            self.progress_bar.setRange(0, 0)
            self.progress_label.setText(f"文件读取已结束，正在核对历史内容变化… 已处理 {info.get('files', 0):,} 个文件")
        elif phase == "stalled":
            self.progress_label.setText(
                f"{str(info.get('side', '')).upper()} 侧疑似无响应，已 {info.get('idle', 0)} 秒无进展；"
                f"可暂停，持续 {STALL_TIMEOUT_SECONDS} 秒无进展将自动中断。\n{info.get('path', '')}"
            )
        elif phase in ("scan", "review"):
            self.progress_bar.setRange(0, 0)
            self.progress_label.setText(
                f"正在{'结束复查' if phase == 'review' else '扫描'} {str(info.get('side', '')).upper()} 侧文件清单…")
        elif phase == "io":
            # 扫描或身份确认的进展也显示路径；哈希进展由后端转换为带速度的 hash 消息。
            self.progress_label.setText(f"正在访问 {str(info.get('side', '')).upper()} 侧：{info.get('path', '')}")
        elif phase == "hash":
            self.progress_bar.setRange(0, 1000)
            total = info.get("total_bytes") or 0
            done = info.get("bytes") or 0
            ratio = done / total if total else 0
            self.progress_bar.setValue(int(ratio * 1000))
            mode = "增量内容校验" if self._incremental_mode else "完整内容校验"
            self.activity.emit(f"{mode} {int(ratio * 100)}%")
            side = "A" if info.get("side") == "a" else "B"
            rate = info.get("rate") or 0
            eta = info.get("eta") or 0
            if eta >= 3600:
                eta_text = f"{eta/3600:.1f} 小时"
            elif eta > 0:
                eta_text = f"{eta/60:.0f} 分钟"
            else:
                eta_text = "即将完成"
            self.progress_label.setText(
                f"正在校验 {side} 侧 · {_fmt_size(done)} / {_fmt_size(total)}"
                f" · {rate/1e6:.0f} MB/s · 剩余约 {eta_text}"
                f" · 已沿用 {info.get('reused', 0):,} 个"
                f"\n当前文件：{info.get('path', '')}"
            )
        elif phase == "compare":
            self.progress_label.setText("正在比对…")

    def _on_verified(self, result: VerifyResult) -> None:
        self._set_busy(False)
        self.progress_box.hide()
        # 使用已保存的新记录统一刷新统计、树和读取范围，历史报告保持原样。
        self._refresh_detail()
        mode = "增量内容校验" if result.incremental else "完整内容校验"
        if result.errors:
            conclusion = f"{mode}流程已结束，但有 {len(result.errors):,} 条异常，尚未完整完成。请查看【检查说明】并继续校验。"
        else:
            conclusion = f"{mode}已完成，结果已保存。" + ("未发现差异。" if result.is_clean else "发现差异，请查看下方明细。")
        self.status_label.setText(conclusion + "\n" + self.status_label.text())

    def _on_verify_paused(self) -> None:
        preparing_or_scan = self._activity_text.startswith(("结构", "确认"))
        self._set_busy(False)
        self.progress_box.hide()
        if preparing_or_scan:
            self.status_label.setText("操作已停止。结构扫描可重新开始，之前的检查记录保留。")
            return
        self.status_label.setText(
            "已暂停并保存进度。下次点【内容校验】会自动沿用这次已完成的文件，只读取剩余部分。"
        )
        resume_button = self.btn_incremental if self._incremental_mode else self.btn_verify
        resume_button.setText("继续增量校验" if self._incremental_mode else "继续完整校验")
        self.lbl_next.setText("校验已暂停，进度已保存。请点击右侧对应模式的【继续校验】，读取剩余文件。")
        self._recommend_check(False, incremental=self._incremental_mode)

    def _on_text_progress(self, message: str) -> None:
        self.status_label.setText(message)
        self.progress_label.setText(message)

    def _on_failed(self, message: str) -> None:
        self._set_busy(False)
        self.progress_box.hide()
        self._refresh_detail()
        self.status_label.setText("本次操作未完成，已保存的有效进度保留。当前展示的是之前的检查记录，不能代表本次结果。")
        if not self.isEnabled():
            return
        box = QMessageBox(self)
        box.setWindowTitle("操作失败")
        box.setIcon(QMessageBox.Warning)
        box.setText(message)
        box.addButton("知道了", QMessageBox.AcceptRole)
        box.exec()

    def _set_busy(self, busy: bool) -> None:
        if busy:
            self._detail_loader.cancel()
            self._changes_loader.cancel()
            # 取消开始确认后恢复原提示，避免空闲页面仍显示“正在检查”。
            self._idle_guide = self.lbl_next.text()
        self._busy = busy
        self.btn_compare.setEnabled(not busy)
        self.btn_verify.setEnabled(not busy)
        self.btn_incremental.setEnabled(not busy and self._content_reference is not None)
        self.btn_changes.setEnabled(not busy)
        self.btn_accept_history.setEnabled(not busy)
        self.btn_new.setEnabled(not busy)
        self.btn_remove.setEnabled(not busy)
        self.pair_combo.setEnabled(not busy)
        if busy:
            # 首次检查还没有结果区，运行进度必须独立展示，结构比对同样需要反馈。
            structural = self._activity_text.startswith("结构比对")
            self.lbl_next.setText("正在检查两侧文件，请保持硬盘连接；完成后将在下方展示结果。")
            self.progress_bar.setRange(0, 0 if structural else 1000)
            self.progress_label.setText("正在准备结构比对…" if structural else "正在准备内容校验…")
            self.btn_pause.setVisible(True)
            self.btn_pause.setText("停止扫描" if structural else "暂停并保存进度")
            self.btn_pause.setEnabled(True)
            self.progress_box.show()
        else:
            self.progress_box.hide()
            self.lbl_next.setText(getattr(self, "_idle_guide", self.lbl_next.text()))
            # 完成回调会统一刷新结果；准备结束时避免重复查询断点和历史记录阻塞界面。
        self.activity.emit(self._activity_text if busy else "")

    # ------------------------------------------------------------------ #
    # 结果渲染
    # ------------------------------------------------------------------ #
    def _render_result(
        self,
        counts: dict[str, int],
        clean: bool,
        clean_text: str | None,
        content_checked: bool = False,
    ) -> None:
        self._set_cards(counts, clean, content_checked=content_checked)

        if clean:
            self.status_label.setText(
                clean_text
                or (
                    f"两侧文件内容一致（{counts.get('same', 0):,} 个文件）。"
                    if content_checked else
                    f"两侧文件结构一致（{counts.get('same', 0):,} 个文件）；内容尚未校验，建议继续做【内容校验】。"
                )
            )
        else:
            bits = [f"{text} {counts.get(key, 0):,}"
                    for key, text in CATEGORY_TEXT.items()
                    if counts.get(key)]
            same = counts.get("same", 0)
            match_scope = "内容一致" if content_checked else "路径和大小匹配"
            self.status_label.setText(
                (f"发现差异：{' · '.join(bits)}（其余 {same:,} 个{match_scope}）。" if bits else "存在读取或扫描异常，未能完整确认内容。") +
                "差异已按目录结构列在下面：标红的文件就是问题项，"
                "鼠标悬停或点击可看两侧大小、时间和指纹。"
            )

    def _set_cards(self, counts: dict[str, int], clean: bool, *, content_checked: bool = False) -> None:
        self.card_history_missing.setVisible(content_checked)
        # 旧记录没有评估此项，有异常的本次记录也不能把未评估显示成零。
        assessed = (self._result_record or {}).get("scope", {}).get("history_missing_checked")
        missing_text = f"{counts.get('history_missing', 0):,}" if assessed is True else "待复核" if assessed is False else "未评估"
        self.card_history_missing.set_value(missing_text,
                                           theme.WARN if counts.get("history_missing") else None)
        self.card_same.set_value(f"{counts.get('same', 0):,}",
                                 theme.OK if clean else None)
        self.card_only_a.set_value(f"{counts.get('only_a', 0):,}",
                                   theme.WARN if counts.get("only_a") else None)
        self.card_only_b.set_value(f"{counts.get('only_b', 0):,}",
                                   theme.WARN if counts.get("only_b") else None)
        self.card_size.set_value(f"{counts.get('size_diff', 0):,}",
                                 theme.CRIT if counts.get("size_diff") else None)
        self.card_content.set_value(f"{counts.get('content_diff', 0):,}" if content_checked else "未校验",
                                    theme.CRIT if counts.get("content_diff") else None)

    def _warn(self, message: str) -> None:
        box = QMessageBox(self)
        box.setWindowTitle("提示")
        box.setIcon(QMessageBox.Warning)
        box.setText(message)
        box.addButton("知道了", QMessageBox.AcceptRole)
        box.exec()
