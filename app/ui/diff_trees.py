"""差异树视图：两种展示形态共用一棵「路径并集」目录树。

* DiffTrees —— 盘对校验：左右两棵行结构一致的树 + 同步滚动 + 详情条；
* TreePanel —— 单盘自检 / 历史：单棵树（当前 vs 基线）。

设计要点（与盘对页一致）：
  * 行上只显示"文件名 + 关键问题"，大小/时间/指纹/建议放 tooltip 与底部详情；
  * 修改时间不参与判断（拷贝时间本来就会不同），文件是否同一份看名字+大小+指纹；
  * 有问题就是红色：内容损坏/大小不同加粗标红，缺失/只在单侧标红，
    新增/已修改这类正常变动用蓝色加粗并加浅蓝底；父级文件夹跟随子树中最严重的问题着色；
  * 没有问题的文件夹默认收缩，且只有在展开时才真正创建子项（大目录不卡）。
"""
from __future__ import annotations

from html import escape
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import difftree
from ..difftree import DirNode, FileNode
from ..pairing import _fmt_ts
from . import theme
from .common import BackgroundTasks, StyledComboBox, fmt_size

# 一个文件夹里有太多问题文件时不自动展开，避免一次创建上万项卡住界面
AUTO_EXPAND_LIMIT = 400

# 差异项均加粗：2/1 用红色表示风险，0 用醒目蓝色区分正常变动与未变化文件。
SEV_COLOR = {2: theme.CRIT, 1: theme.CRIT, 0: theme.ACCENT}


# ---------------------------------------------------------------------- #
# 行构造（DiffTrees 与 TreePanel 共用）
# ---------------------------------------------------------------------- #
def _filter_text(root: DirNode, all_root: DirNode, category: str) -> str:
    """懒加载目录只显示已有统计，避免为展示数量而遍历清单。"""
    visible = root.known_total_files
    total = all_root.known_total_files
    if category == "problems" and visible == 0:
        return "没有问题文件明细"
    if visible is None:
        return "按目录查看文件"
    if total is None:
        return f"显示 {visible:,} 个文件"
    return f"显示 {visible:,} / {total:,} 个文件"


def _dir_item(node: DirNode) -> QTreeWidgetItem:
    item = QTreeWidgetItem([node.name, ""])
    item.setData(0, Qt.UserRole, ("dir", node))
    item.setData(0, Qt.UserRole + 1, False)  # 子项是否已创建
    item.setChildIndicatorPolicy(QTreeWidgetItem.ShowIndicator)
    font = item.font(0)
    font.setBold(True)
    item.setFont(0, font)
    count = node.known_total_files
    file_count = f"{count:,} 个文件" if count is not None else ""
    problem_count = f"{node.total_problems:,} 个问题" if node.has_problem else ""
    item.setToolTip(0, "\n".join(text for text in (f"{node.path}/", file_count, problem_count) if text))
    if node.worst_sev >= 0:
        color = SEV_COLOR[node.worst_sev]
        item.setForeground(0, QColor(color))
        item.setForeground(1, QColor(color))
        item.setText(1, f"{node.total_problems:,} 个问题")
    else:
        item.setForeground(1, QColor(theme.TEXT_FAINT))
        item.setText(1, file_count)
    return item


def _file_item(node: FileNode, side: str, names: dict[str, str]) -> QTreeWidgetItem:
    issue = node.issue_text(side)
    item = QTreeWidgetItem([node.name, issue])
    item.setData(0, Qt.UserRole, ("file", node))
    item.setToolTip(0, _file_tooltip(node, side, names))
    sev = node.sev
    if sev >= 0:
        color = SEV_COLOR[sev]
        item.setForeground(0, QColor(color))
        item.setForeground(1, QColor(color))
        font = item.font(0)
        font.setBold(True)
        item.setFont(0, font)
        item.setFont(1, font)
        if sev == 0:
            # 浅蓝底覆盖文件名和状态两列，让新增、已修改等变动在灰色普通行中容易找到。
            item.setBackground(0, QColor(theme.ACCENT_SOFT))
            item.setBackground(1, QColor(theme.ACCENT_SOFT))
    else:
        item.setForeground(0, QColor(theme.TEXT_MUTED))
    return item


def _history_text(node: FileNode, side: str) -> str:
    """同侧历史只提供版本线索，不据此自动选择覆盖方向。"""
    text = {"unchanged": "与历史参照指纹一致", "changed": "与历史参照指纹不同",
            "changed_after_difference": "与上次同侧指纹不同（上次两侧不一致）",
            "new": "无同侧历史指纹", "not_read": "沿用历史，本次未重读",
            "unreadable": "本次无法确认指纹"}.get(getattr(node, f"history_{side}"), "")
    previous = getattr(node, f"previous_sha_{side}")
    return text + (f"（参照 SHA {previous[:12]}…）" if previous else "")


def _file_tooltip(node: FileNode, side: str, names: dict[str, str]) -> str:
    lines = [node.path, ""]
    for s, label in (("a", names["a"]), ("b", names["b"])):
        if not node.exists(s):
            lines.append(f"{label}：缺失")
            continue
        sha = node.side_sha(s)
        bits = [fmt_size(node.side_size(s))]
        if node.side_mtime(s):
            bits.append(_fmt_ts(node.side_mtime(s)))
        if sha:
            bits.append(f"SHA {sha[:12]}")
        lines.append(f"{label}：{' · '.join(bits)}")
        history = _history_text(node, s)
        if history:
            lines.append(history)
    text = node.issue_text(side)
    if text:
        lines.append("")
        lines.append(f"问题：{text}")
        adv = difftree.advice(node)
        if adv:
            lines.append(adv)
    return "\n".join(lines)


class _DetailBar(QFrame):
    """底部详情条：行上装不下的信息全部放这里。"""

    def __init__(self, hint: str) -> None:
        super().__init__()
        self.setObjectName("Card")
        self._hint = hint
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(4)
        self.lbl_path = QLabel(hint)
        self.lbl_path.setObjectName("Muted")
        self.lbl_path.setWordWrap(True)
        self.lbl_a = QLabel("")
        self.lbl_a.setWordWrap(True)
        self.lbl_b = QLabel("")
        self.lbl_b.setWordWrap(True)
        self.lbl_advice = QLabel("")
        self.lbl_advice.setObjectName("Muted")
        self.lbl_advice.setWordWrap(True)
        layout.addWidget(self.lbl_path)
        layout.addWidget(self.lbl_a)
        layout.addWidget(self.lbl_b)
        layout.addWidget(self.lbl_advice)
        self.reset()

    def reset(self) -> None:
        self.lbl_path.setText(self._hint)
        self.lbl_a.setText("")
        self.lbl_b.setText("")
        self.lbl_advice.setText("")
        # 尚未选中文件时只显示一行引导，空白字段不应挤占文件列表高度。
        for label in (self.lbl_a, self.lbl_b, self.lbl_advice):
            label.hide()

    def show_dir(self, node: DirNode) -> None:
        count = node.known_total_files
        details = [f"{node.path}/"]
        if count is not None:
            details.append(f"共 {count:,} 个文件")
        if node.has_problem:
            details.append(f"{node.total_problems:,} 个问题")
        self.lbl_path.setText(" · ".join(details))
        self.lbl_a.setText("")
        self.lbl_b.setText("")
        self.lbl_advice.setText("")
        for label in (self.lbl_a, self.lbl_b, self.lbl_advice):
            label.hide()

    def show_file(self, node: FileNode, names: dict[str, str]) -> None:
        color = SEV_COLOR[node.sev] if node.sev >= 0 else theme.TEXT
        # 文件名中的 & 等字符必须作为文字显示，不能被详情条当作 HTML 实体解析。
        self.lbl_path.setText(f"<b style='color:{color}'>{escape(node.path)}</b>")
        for label in (self.lbl_a, self.lbl_b, self.lbl_advice):
            label.show()
        for label, side in ((self.lbl_a, "a"), (self.lbl_b, "b")):
            if not node.exists(side):
                label.setText(
                    f"<span style='color:{theme.TEXT_FAINT}'>{names[side]}：缺失</span>"
                )
                continue
            bits = [f"<b>{fmt_size(node.side_size(side))}</b>"]
            if node.side_mtime(side):
                bits.append(_fmt_ts(node.side_mtime(side)))
            sha = node.side_sha(side)
            if sha:
                bits.append(f"SHA-256 {sha[:12]}…")
            history = _history_text(node, side)
            if history:
                bits.append(history)
            label.setText(f"{names[side]}：" + " · ".join(bits))

        if node.has_problem:
            self.lbl_advice.setText(
                f"<span style='color:{SEV_COLOR[max(node.sev, 1)]}; font-weight:600;'>"
                f"{difftree.CAT_TEXT.get(node.issue, node.issue)}</span> · "
                f"{difftree.advice(node)}"
            )
        else:
            self.lbl_advice.setText(
                "两侧记录的 SHA-256 指纹一致；本次实读与历史沿用范围请查看校验说明。"
                if node.sha_a and node.sha_b else
                "两侧文件名、大小一致，内容尚未校验；修改时间不同不算结构差异。"
            )


def _expand_history_folder(item: QTreeWidgetItem, _column: int) -> None:
    """历史目录可单击展开，复用展开事件按需读取这一层。"""
    payload = item.data(0, Qt.UserRole)
    if payload and payload[0] == "dir" and payload[1].loads_on_demand and not item.isExpanded():
        item.setExpanded(True)


def _make_tree() -> QTreeWidget:
    tree = QTreeWidget()
    tree.itemClicked.connect(_expand_history_folder)
    tree.setColumnCount(2)
    tree.setHeaderLabels(["名称", "问题"])
    tree.setUniformRowHeights(True)   # 大目录下的关键性能开关
    tree.setAnimated(False)
    tree.setIndentation(18)
    tree.setSelectionMode(QTreeWidget.SingleSelection)
    tree.setEditTriggers(QTreeWidget.NoEditTriggers)
    tree.setAlternatingRowColors(True)   # 隔行浅色，宽表好扫读
    tree.setExpandsOnDoubleClick(True)
    tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
    header = tree.header()
    header.setSectionResizeMode(0, QHeaderView.Stretch)
    header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
    header.setStretchLastSection(False)
    return tree


class TreePanel(QWidget):
    """单棵差异树（单盘自检 / 历史明细）：当前 vs 基线。"""

    def __init__(
        self,
        hint: str = "选中一个文件，这里显示两侧的大小、时间、指纹和处置建议。",
        names: dict[str, str] | None = None,
        title: str = "差异明细",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._names = names or {"a": "当前", "b": "基线"}
        self._root: DirNode | None = None
        self._all_root: DirNode | None = None
        self._base_path = ""
        self._index: dict[str, QTreeWidgetItem] = {}
        self._layers = BackgroundTasks(self)
        self._expand_requested = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        caption = QLabel(title)
        caption.setObjectName("SectionTitle")
        bar.addWidget(caption)
        self.lbl_summary = QLabel("")
        self.lbl_summary.setObjectName("Faint")
        bar.addWidget(self.lbl_summary)
        bar.addStretch(1)

        self.btn_expand = QPushButton("展开全部问题")
        self.btn_expand.setToolTip("把所有含问题的文件夹一次展开")
        self.btn_expand.clicked.connect(self.expand_problems)
        bar.addWidget(self.btn_expand)

        self.btn_collapse = QPushButton("全部收起")
        self.btn_collapse.setToolTip("收起所有文件夹，只看顶层结构")
        self.btn_collapse.clicked.connect(self.collapse_all)
        bar.addWidget(self.btn_collapse)
        layout.addLayout(bar)

        # 单盘自检与盘对页采用相同筛选方式，仅从已加载清单筛选，不重新读盘。
        filters = QHBoxLayout()
        filters.addWidget(QLabel("显示"))
        self.filter_combo = StyledComboBox()
        for text, category in (("全部文件", "all"), ("仅问题文件", "problems"),
                               ("新增", "new"), ("丢失", "missing"), ("已修改", "modified"),
                               ("内容损坏", "corrupt"), ("无法读取", "unreadable")):
            self.filter_combo.addItem(text, category)
        self.filter_combo.currentIndexChanged.connect(self._apply_filter)
        filters.addWidget(self.filter_combo)
        self.lbl_filtered = QLabel("")
        self.lbl_filtered.setObjectName("Muted")
        filters.addWidget(self.lbl_filtered, 1)
        layout.addLayout(filters)

        self.label_side = QLabel("")
        self.label_side.setObjectName("Muted")
        self.label_side.setWordWrap(True)
        self.label_side.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.label_side)

        self.tree = _make_tree()
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        self.tree.itemExpanded.connect(self._on_expanded)
        self.tree.currentItemChanged.connect(self._on_current)
        layout.addWidget(self.tree, 1)

        self.detail = _DetailBar(hint)
        layout.addWidget(self.detail)

    # ------------------------------------------------------------------ #
    def clear(self) -> None:
        self._layers.cancel()
        self._expand_requested = False
        self._root = None
        self._all_root = None
        self._base_path = ""
        self.lbl_filtered.clear()
        self._index = {}
        self.tree.clear()
        self.lbl_summary.setText("")
        self.label_side.setText("")
        self.detail.reset()

    def set_tree(self, root: DirNode | None, caption: str, source: str,
                 *, coverage_complete: bool = True, baseline_only: bool = False,
                 base_path: str = "") -> None:
        self.clear()
        self._base_path = base_path
        self.label_side.setText(caption)
        if root is None:
            return
        self._all_root = root
        self._apply_filter()

        problems = root.total_problems
        files = root.known_total_files
        # 基线建立没有差异结论，未完成记录不能因为没有问题标记就显示全部一致。
        conclusion = ("检查未完整结束，请查看异常说明" if not coverage_complete else
                      "仅记录文件状态，未作差异判断" if baseline_only else
                      f"{problems:,} 项差异" if problems else "未发现差异")
        count = f"共 {files:,} 个文件，" if files is not None else ""
        self.lbl_summary.setText(f"· {source}结果 · {count}{conclusion}")
        self.lbl_summary.setStyleSheet(
            f"color:{theme.WARN if not coverage_complete else theme.TEXT_MUTED if baseline_only else theme.CRIT if problems else theme.OK}; font-size:12px;"
        )
    def _apply_filter(self, _index: int = 0) -> None:
        """保留原始清单，切换筛选时按需重建可见目录树。"""
        if self._all_root is None:
            return
        category = self.filter_combo.currentData()

        original = self._all_root
        self._layers.cancel()
        self._expand_requested = False
        self._root = None
        self.detail.reset()
        self.tree.clear()
        self._index = {}
        self.lbl_filtered.setText("正在读取目录…")
        def load(_control: Any, _tell: Any) -> DirNode:
            root = original.filtered(category)
            root.load_children()
            return root

        self._layers.submit(load,
                            lambda root: self._display_root(root, category),
                            lambda message: self.lbl_filtered.setText(f"读取目录失败：{message}"))

    def _display_root(self, root: DirNode, category: str) -> None:
        self._root = root
        self.detail.reset()
        self._fill_top(self._root)
        self.lbl_filtered.setText(_filter_text(root, self._all_root, category))
        # 历史明细初始只显示根目录，用户可按需展开问题目录。
        if not self._root.loads_on_demand:
            self.expand_problems()

    def _show_context_menu(self, position: Any) -> None:
        """只打开自检目录所在位置；历史路径已消失时退回最近存在的父目录。"""
        item = self.tree.itemAt(position)
        if item is None or not self._base_path:
            return
        payload = item.data(0, Qt.UserRole)
        if not payload:
            return
        self.tree.setCurrentItem(item)
        kind, node = payload
        try:
            root = Path(self._base_path).resolve()
            folder = (root / node.path).resolve()
        except (OSError, ValueError) as exc:
            QMessageBox.information(self, "无法打开目录", str(exc))
            return
        if not folder.is_relative_to(root):
            return
        if kind == "file":
            folder = folder.parent
        while not folder.is_dir() and folder != root and folder != folder.parent:
            folder = folder.parent
        menu = QMenu(self)
        # 与盘对文件树复用同一菜单样式，避免系统默认菜单出现黑色背景。
        menu.setObjectName("FileContextMenu")
        action = menu.addAction("打开此文件夹" if kind == "dir" else "打开所在文件夹")
        if menu.exec(self.tree.viewport().mapToGlobal(position)) is action:
            if not folder.is_dir() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                QMessageBox.information(self, "无法打开目录", "该目录无法打开，请确认硬盘仍已连接。")
        menu.deleteLater()

    def _fill_top(self, root: DirNode) -> None:
        self.tree.clear()
        self._index = {}
        for node in root.sorted_dirs():
            item = _dir_item(node)
            self.tree.addTopLevelItem(item)
            self._index[node.path] = item
        for node in root.sorted_files():
            item = _file_item(node, "a", self._names)
            self.tree.addTopLevelItem(item)
            self._index[node.path] = item

    def _ensure_children(self, item: QTreeWidgetItem) -> bool:
        if item.data(0, Qt.UserRole + 1):
            return True
        payload: Any = item.data(0, Qt.UserRole)
        if not payload or payload[0] != "dir":
            return False
        node: DirNode = payload[1]
        if node.loads_on_demand and not node.children_loaded:
            if item.data(0, Qt.UserRole + 2):
                return False
            item.setData(0, Qt.UserRole + 2, True)
            text = item.text(1)
            item.setText(1, "正在读取…")

            def loaded(_result: Any) -> None:
                item.setData(0, Qt.UserRole + 2, False)
                item.setText(1, text)
                self._ensure_children(item)
                if self._expand_requested:
                    item.setExpanded(True)
                    self._expand_node(self.tree, node)

            def failed(message: str) -> None:
                item.setData(0, Qt.UserRole + 2, False)
                item.setText(1, text)
                self.lbl_filtered.setText(f"读取目录失败：{message}")

            self._layers.submit(lambda _control, _tell: node.load_children(), loaded, failed, replace=False)
            return False
        item.setData(0, Qt.UserRole + 1, True)
        for child in node.sorted_dirs():
            sub = _dir_item(child)
            item.addChild(sub)
            self._index[child.path] = sub
        for file_node in node.sorted_files():
            item.addChild(_file_item(file_node, "a", self._names))
        return True

    def _on_expanded(self, item: QTreeWidgetItem) -> None:
        self._ensure_children(item)

    def _on_current(self, current: QTreeWidgetItem | None, _prev) -> None:
        if current is None:
            return
        payload = current.data(0, Qt.UserRole)
        if not payload:
            return
        if payload[0] == "file":
            self.detail.show_file(payload[1], self._names)
        else:
            if not payload[1].loads_on_demand:
                self._ensure_children(current)
            self.detail.show_dir(payload[1])

    def expand_problems(self) -> None:
        if self._root is None:
            return
        self._expand_requested = True
        self._expand_node(self.tree, self._root)

    def _expand_node(self, tree: QTreeWidget, node: DirNode) -> None:
        for child in node.sorted_dirs():
            if not child.has_problem:
                continue
            if child.total_problems > AUTO_EXPAND_LIMIT:
                continue
            item = self._index.get(child.path)
            if item is None or not self._ensure_children(item):
                continue
            item.setExpanded(True)
            self._expand_node(tree, child)

    def collapse_all(self) -> None:
        self._expand_requested = False
        self.tree.collapseAll()

    def set_base_path(self, path: str) -> None:
        """原卷迁移盘符后仅更新目录定位，无需重新查询整份结果。"""
        self._base_path = path
        self.label_side.setText(f"路径 · {path}")


class DiffTrees(QWidget):
    """左右两棵对齐的文件树 + 同步滚动 + 详情条（盘对校验用）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._root: DirNode | None = None
        self._all_root: DirNode | None = None
        self._index: dict[str, dict[str, QTreeWidgetItem]] = {"a": {}, "b": {}}
        self._syncing = False
        self._names = {"a": "A 侧", "b": "B 侧"}
        self._paths: dict[str, str] = {}
        self._layers = BackgroundTasks(self)
        self._expand_requested = False
        self._build_ui()

    # ------------------------------------------------------------------ #
    # 界面
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        title = QLabel("差异明细")
        title.setObjectName("SectionTitle")
        bar.addWidget(title)
        self.lbl_summary = QLabel("")
        self.lbl_summary.setObjectName("Faint")
        bar.addWidget(self.lbl_summary)
        bar.addStretch(1)

        self.btn_expand = QPushButton("展开全部问题")
        self.btn_expand.setToolTip("把所有含问题的文件夹一次展开")
        self.btn_expand.clicked.connect(self.expand_problems)
        bar.addWidget(self.btn_expand)

        self.btn_collapse = QPushButton("全部收起")
        self.btn_collapse.setToolTip("收起所有文件夹，只看顶层结构")
        self.btn_collapse.clicked.connect(self.collapse_all)
        bar.addWidget(self.btn_collapse)

        self.chk_sync = QCheckBox("锁定同步滚动")
        self.chk_sync.setChecked(True)
        self.chk_sync.setToolTip(
            "开启后：左右两棵树滚动、展开/收起、选中都保持一致，\n"
            "同一个文件永远停在同一行，方便上下对照。"
        )
        bar.addWidget(self.chk_sync)
        layout.addLayout(bar)

        # 筛选重新构建共享行结构，仍按需创建子项，左右不会出现行错位。
        filters = QHBoxLayout()
        filters.addWidget(QLabel("显示"))
        self.filter_combo = StyledComboBox()
        for text, category in (("全部文件", "all"), ("仅问题文件", "problems"),
                               ("只在 A", "only_a"), ("只在 B", "only_b"),
                               ("大小不同", "size_diff"), ("内容不同", "content_diff"),
                               ("无法读取", "unreadable"), ("历史内容变化", "history_changed"),
                               ("历史文件两侧缺失", "history_missing")):
            self.filter_combo.addItem(text, category)
        self.filter_combo.currentIndexChanged.connect(self._apply_filter)
        filters.addWidget(self.filter_combo)
        self.lbl_filtered = QLabel("")
        self.lbl_filtered.setObjectName("Muted")
        filters.addWidget(self.lbl_filtered, 1)
        layout.addLayout(filters)

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.box_a, self.tree_a, self.label_a = self._build_side()
        self.box_b, self.tree_b, self.label_b = self._build_side()
        self.splitter.addWidget(self.box_a)
        self.splitter.addWidget(self.box_b)
        self.splitter.setSizes([500, 500])
        layout.addWidget(self.splitter, 1)

        self.detail = _DetailBar(
            "在上表中选择一个文件，这里显示两侧的大小、时间、指纹和处置建议。"
        )
        layout.addWidget(self.detail)

    def _build_side(self) -> tuple[QWidget, QTreeWidget, QLabel]:
        box = QWidget()
        box_layout = QVBoxLayout(box)
        box_layout.setContentsMargins(0, 0, 0, 0)
        box_layout.setSpacing(4)

        label = QLabel("A")
        label.setObjectName("Muted")
        label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box_layout.addWidget(label)

        tree = _make_tree()
        tree.setContextMenuPolicy(Qt.CustomContextMenu)
        tree.customContextMenuRequested.connect(lambda pos, t=tree: self._show_context_menu(t, pos))
        tree.itemExpanded.connect(lambda item, t=tree: self._on_expanded(t, item))
        tree.itemCollapsed.connect(lambda item, t=tree: self._on_collapsed(t, item))
        tree.currentItemChanged.connect(lambda cur, prev, t=tree: self._on_current(t, cur))
        tree.verticalScrollBar().valueChanged.connect(
            lambda value, t=tree: self._on_scrolled(t, value)
        )
        box_layout.addWidget(tree, 1)
        return box, tree, label

    # ------------------------------------------------------------------ #
    # 装载
    # ------------------------------------------------------------------ #
    def clear(self) -> None:
        self._layers.cancel()
        self._expand_requested = False
        self._root = None
        self._all_root = None
        self.lbl_filtered.clear()
        self._index = {"a": {}, "b": {}}
        self._paths = {}
        for tree in (self.tree_a, self.tree_b):
            tree.clear()
        self.lbl_summary.setText("")
        self.detail.reset()

    def set_tree(
        self, root: DirNode | None, path_a: str, path_b: str, source: str,
        *, coverage_complete: bool = True,
    ) -> None:
        self.clear()
        self._paths = {"a": path_a, "b": path_b}
        self.label_a.setText(f"A · {path_a}")
        self.label_b.setText(f"B · {path_b}")
        self.label_a.setToolTip(path_a)
        self.label_b.setToolTip(path_b)
        if root is None:
            return
        self._all_root = root
        self._apply_filter()

        problems = root.total_problems
        files = root.known_total_files
        # 增量沿用与扫描不完整不能被表述为本次全部内容均已检查通过。
        if not coverage_complete:
            conclusion = f"{problems:,} 个问题；存在未完成的读取或扫描" if problems else "读取范围不完整，请查看异常说明"
        elif problems:
            conclusion = f"{problems:,} 个问题"
        elif source.startswith("增量"):
            conclusion = "未发现差异，其余沿用历史"
        else:
            conclusion = "全部一致"
        count = f"共 {files:,} 个文件，" if files is not None else ""
        self.lbl_summary.setText(f"· {source}结果 · {count}{conclusion}")
        self.lbl_summary.setStyleSheet(
            f"color:{theme.CRIT if problems or not coverage_complete else theme.OK}; font-size:12px;"
        )
    def _apply_filter(self, _index: int = 0) -> None:
        if self._all_root is None:
            return
        category = self.filter_combo.currentData()

        original = self._all_root
        self._layers.cancel()
        self._expand_requested = False
        self._root = None
        self.detail.reset()
        for tree in (self.tree_a, self.tree_b):
            tree.clear()
        self._index = {"a": {}, "b": {}}
        self.lbl_filtered.setText("正在读取目录…")
        def load(_control: Any, _tell: Any) -> DirNode:
            root = original.filtered(category)
            root.load_children()
            return root

        self._layers.submit(load,
                            lambda root: self._display_root(root, category),
                            lambda message: self.lbl_filtered.setText(f"读取目录失败：{message}"))

    def _display_root(self, root: DirNode, category: str) -> None:
        self._root = root
        self.detail.reset()
        for tree, side in ((self.tree_a, "a"), (self.tree_b, "b")):
            self._fill_top(tree, self._root, side)
        text = _filter_text(root, self._all_root, category)
        self.lbl_filtered.setText(f"{text}；问题 {self._all_root.total_problems:,} 个" if category == "all" else text)
        if not self._root.loads_on_demand:
            self.expand_problems()

    def _fill_top(self, tree: QTreeWidget, root: DirNode, side: str) -> None:
        tree.clear()
        self._index[side] = {}
        for node in root.sorted_dirs():
            item = _dir_item(node)
            tree.addTopLevelItem(item)
            self._index[side][node.path] = item
        for node in root.sorted_files():
            item = _file_item(node, side, self._names)
            tree.addTopLevelItem(item)
            self._index[side][node.path] = item

    def _ensure_children(self, tree: QTreeWidget, item: QTreeWidgetItem, side: str) -> bool:
        if item.data(0, Qt.UserRole + 1):
            return True
        payload: Any = item.data(0, Qt.UserRole)
        if not payload or payload[0] != "dir":
            return False
        node: DirNode = payload[1]
        if node.loads_on_demand and not node.children_loaded:
            if item.data(0, Qt.UserRole + 2):
                return False
            item.setData(0, Qt.UserRole + 2, True)
            text = item.text(1)
            item.setText(1, "正在读取…")

            def loaded(_result: Any) -> None:
                item.setData(0, Qt.UserRole + 2, False)
                item.setText(1, text)
                self._ensure_children(tree, item, side)
                if self._expand_requested:
                    item.setExpanded(True)
                    self._expand_node(tree, node, side)
                if item.isExpanded():
                    self._on_expanded(tree, item)

            def failed(message: str) -> None:
                item.setData(0, Qt.UserRole + 2, False)
                item.setText(1, text)
                self.lbl_filtered.setText(f"读取目录失败：{message}")

            self._layers.submit(lambda _control, _tell: node.load_children(), loaded, failed, replace=False)
            return False
        item.setData(0, Qt.UserRole + 1, True)

        for child in node.sorted_dirs():
            sub = _dir_item(child)
            item.addChild(sub)
            self._index[side][child.path] = sub
        for file_node in node.sorted_files():
            child = _file_item(file_node, side, self._names)
            item.addChild(child)
            self._index[side][file_node.path] = child
        return True

    def _folder_target(self, tree: QTreeWidget, item: QTreeWidgetItem) -> Path | None:
        """按右键所在的一侧定位，缺失项目退回该侧最近存在的父目录。"""
        payload = item.data(0, Qt.UserRole)
        if not payload:
            return None
        side = "a" if tree is self.tree_a else "b"
        root = self._paths.get(side)
        if not root:
            return None
        base = Path(root).resolve()
        if not base.is_dir():
            raise OSError("该侧目录当前无法访问，请连接硬盘后重试。")
        kind, node = payload
        target = base.joinpath(*node.path.split("/")).resolve()
        if not target.is_relative_to(base):
            raise ValueError("目标超出当前冷备目录，无法打开。")
        # 文件打开父目录；文件夹打开自身；历史中已删除的目录逐级回退。
        folder = target if kind == "dir" else target.parent
        while not folder.is_dir() and folder != base:
            folder = folder.parent
        return folder

    def _context_menu_for(self, tree: QTreeWidget, item: QTreeWidgetItem) -> QMenu | None:
        """菜单只提供目录定位，不自动打开图片或修改源文件。"""
        folder = self._folder_target(tree, item)
        if folder is None:
            return None
        menu = QMenu(self)
        menu.setObjectName("FileContextMenu")
        kind = item.data(0, Qt.UserRole)[0]
        action = menu.addAction("打开此文件夹" if kind == "dir" else "打开所在文件夹")
        action.setToolTip(str(folder))
        action.triggered.connect(lambda checked=False, target=folder: self._open_folder(target))
        return menu

    def _show_context_menu(self, tree: QTreeWidget, position: Any) -> None:
        item = tree.itemAt(position)
        if item is None:
            return
        tree.setCurrentItem(item)
        try:
            menu = self._context_menu_for(tree, item)
        except (OSError, ValueError) as exc:
            QMessageBox.information(self, "无法打开目录", str(exc))
            return
        if menu is not None:
            try:
                menu.exec(tree.viewport().mapToGlobal(position))
            finally:
                menu.deleteLater()

    def _open_folder(self, folder: Path) -> None:
        """通过系统文件管理器打开目录，处理右键后目录再次离线的情况。"""
        if not folder.is_dir() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            QMessageBox.information(self, "无法打开目录", "该目录无法打开，请确认硬盘仍已连接。")

    def _on_expanded(self, tree: QTreeWidget, item: QTreeWidgetItem) -> None:
        side = "a" if tree is self.tree_a else "b"
        if not self._ensure_children(tree, item, side):
            return
        if not self._sync_on() or self._syncing:
            return
        payload = item.data(0, Qt.UserRole)
        if not payload:
            return
        twin = self._twin(tree, payload[1].path)
        if twin is not None and not twin.isExpanded():
            self._syncing = True
            try:
                twin.setExpanded(True)   # 触发对侧的 _on_expanded，自然递归
            finally:
                self._syncing = False

    def _on_collapsed(self, tree: QTreeWidget, item: QTreeWidgetItem) -> None:
        if not self._sync_on() or self._syncing:
            return
        payload = item.data(0, Qt.UserRole)
        if not payload:
            return
        twin = self._twin(tree, payload[1].path)
        if twin is not None and twin.isExpanded():
            self._syncing = True
            try:
                twin.setExpanded(False)
            finally:
                self._syncing = False

    def _on_scrolled(self, tree: QTreeWidget, value: int) -> None:
        if not self._sync_on() or self._syncing:
            return
        other = self.tree_b if tree is self.tree_a else self.tree_a
        if other.verticalScrollBar().value() == value:
            return
        self._syncing = True
        try:
            other.verticalScrollBar().setValue(value)
        finally:
            self._syncing = False

    def _on_current(self, tree: QTreeWidget, current: QTreeWidgetItem | None) -> None:
        payload = current.data(0, Qt.UserRole) if current is not None else None
        if payload:
            if payload[0] == "file":
                self.detail.show_file(payload[1], self._names)
            else:
                self.detail.show_dir(payload[1])
        if not self._sync_on() or self._syncing or current is None or not payload:
            return
        twin = self._twin(tree, payload[1].path)
        twin_tree = twin.treeWidget() if twin is not None else None
        if twin is not None and twin_tree is not None and twin_tree is not tree:
            self._syncing = True
            try:
                twin_tree.setCurrentItem(twin)
            finally:
                self._syncing = False

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    def _sync_on(self) -> bool:
        return self.chk_sync.isChecked()

    def _twin(self, tree: QTreeWidget, path: str) -> QTreeWidgetItem | None:
        other_side = "b" if tree is self.tree_a else "a"
        return self._index[other_side].get(path)

    def expand_problems(self) -> None:
        """把含问题的文件夹逐层展开（问题多到离谱的目录保持收起）。"""
        if self._root is None:
            return
        self._expand_requested = True
        for tree, side in ((self.tree_a, "a"), (self.tree_b, "b")):
            self._expand_node(tree, self._root, side)

    def _expand_node(self, tree: QTreeWidget, node: DirNode, side: str) -> None:
        for child in node.sorted_dirs():
            if not child.has_problem:
                continue
            if child.total_problems > AUTO_EXPAND_LIMIT:
                continue
            item = self._index[side].get(child.path)
            if item is None or not self._ensure_children(tree, item, side):
                continue
            item.setExpanded(True)
            self._expand_node(tree, child, side)

    def collapse_all(self) -> None:
        self._expand_requested = False
        for tree in (self.tree_a, self.tree_b):
            tree.collapseAll()
