"""主窗口。

交互原则：启动时自动扫描，用户选中未检测硬盘时自动保存首次快照；手动检测需二次确认。
采集在子线程执行，避免 smartctl 卡住时界面假死。
"""
from __future__ import annotations

import ctypes
import csv
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import pyqtgraph as pg
from PySide6.QtCore import QEvent, QSize, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .. import backup, collector, normalize, report
from ..collector import CollectError, DiskDevice, Snapshot
from ..store import Store, StoreIndexError
from . import theme
from .common import StyledComboBox
from .recycle_bin import RecycleBinDialog
from .log_viewer import LogViewerDialog
from .health_report import OverallHealthReport, report_html

pg.setConfigOptions(antialias=True, background="#ffffff", foreground="#6b7280")

BADGE = {
    "ok": ("良好", "#e8f6ee", "#16803c"),
    "warn": ("注意", "#fdf3e3", "#b45309"),
    "warning": ("注意", "#fdf3e3", "#b45309"),
    "crit": ("警告", "#fdeaea", "#b91c1c"),
    "error": ("警告", "#fdeaea", "#b91c1c"),
    "info": ("提示", "#eef1f5", "#64748b"),
    "unknown": ("无法判断", "#f1f3f5", "#6b7280"),
    "none": ("未检测", "#f1f3f5", "#6b7280"),
}


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


class Worker(QThread):
    """把耗时调用放到子线程，结果通过信号回到 UI 线程。"""

    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, task: Callable[[], Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._task = task

    def run(self) -> None:  # noqa: D102
        try:
            self.succeeded.emit(self._task())
        except CollectError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")


# --------------------------------------------------------------------------- #
# 小部件
# --------------------------------------------------------------------------- #

class DiskItemWidget(QFrame):
    def __init__(
        self, title: str, subtitle: str, badge: str, muted: bool = False,
        health_level: str | None = None,
    ) -> None:
        super().__init__()
        if health_level is not None:
            # 底色保留上次健康结论，选中时只加边框，不用蓝底遮住风险颜色。
            background = {
                "ok": "#e8f6ee", "info": "#eef1f5",
                "warn": "#fdf3e3", "crit": "#fdeaea",
            }.get(health_level, "#eef1f5")
            self.setObjectName("HealthDiskItem")
            self.setStyleSheet(
                f"QFrame#HealthDiskItem {{ background:{background};"
                "border:1px solid transparent; border-radius:8px; }"
                "QFrame#HealthDiskItem[selected=\"true\"] {"
                f"border-color:{theme.ACCENT}; }}"
            )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(2)

        top = QHBoxLayout()
        top.setSpacing(6)
        title_label = QLabel(title)
        title_label.setObjectName("DiskTitle")
        if muted:
            # 历史记录（当前未接入本机）整体调灰，与在线硬盘一眼区分
            title_label.setStyleSheet(f"color:{theme.TEXT_MUTED};")
        title_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        top.addWidget(title_label, 1)

        badge_label = QLabel(badge)
        if muted:
            badge_label.setStyleSheet(
                f"color:{theme.TEXT_FAINT}; background:transparent; border-radius:7px;"
                f"border:1px dashed #d7dae0; padding:0px 6px; font-size:11px;"
            )
        else:
            badge_label.setStyleSheet(
                f"color:{theme.TEXT_MUTED}; background:#f1f3f5; border-radius:7px;"
                "padding:1px 7px; font-size:11px;"
            )
        top.addWidget(badge_label, 0, Qt.AlignRight | Qt.AlignVCenter)
        layout.addLayout(top)

        sub_label = QLabel(subtitle)
        sub_label.setObjectName("DiskSub")
        layout.addWidget(sub_label)


class GroupRowWidget(QWidget):
    """列表里的分组标题（不可选中，只用于分隔"已接入 / 历史记录"）。"""

    def __init__(self, text: str) -> None:
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 10, 10, 2)
        label = QLabel(text)
        label.setObjectName("DiskGroup")
        layout.addWidget(label)


class StatCard(QFrame):
    def __init__(self, title: str) -> None:
        super().__init__()
        self.setObjectName("Card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(3)
        self.title_label = QLabel(title)
        self.title_label.setObjectName("CardTitle")
        self.value_label = QLabel("—")
        self.value_label.setObjectName("CardValue")
        layout.addWidget(self.title_label)
        layout.addWidget(self.value_label)

    def set_value(self, text: str, color: str | None = None) -> None:
        self.value_label.setText(text)
        self.value_label.setStyleSheet(f"color:{color};" if color else "")


# --------------------------------------------------------------------------- #
# 主窗口
# --------------------------------------------------------------------------- #

class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("DiskSentinel · 磁盘哨兵")
        self.resize(1180, 760)

        self.store = Store()
        self.devices: list[DiskDevice] = []
        self.current_device: DiskDevice | None = None
        self.current_key: str | None = None
        self._worker: Worker | None = None
        self._busy = False
        self._suppress_select = False
        # 只有用户真的点了列表项（或键盘操作）才切换右侧内容。
        # 列表重建时 Qt 可能自行设置 current index，那种"选中"必须忽略。
        self._user_pick = False
        self._last_report: report.Report | None = None
        self._backup_worker: Worker | None = None
        self._log_dialog: LogViewerDialog | None = None
        # 会话检测状态与历史快照分开，旧的良好记录不能代表本次读取已经成功。
        self._checked_this_session: dict[str, str] = {}
        self._collection_errors: dict[str, str] = {}
        self._scan_completed = False
        self._scan_error = ""
        self._operation = ""
        self._active_collect_identity: str | None = None
        self._view_snapshot_id: str | None = None
        self._overall_report_open = False
        # 保留线程直到 finished，关闭窗口时异步等待，避免销毁仍在运行的 QThread。
        self._health_workers: set[Worker] = set()
        self._closing_workers: set[QThread] = set()
        self._close_pending = False

        self._build_ui()
        self._load_archived_only()
        self._update_status_bar()
        # 等界面初始化完成后复用扫描按钮的逻辑，启动时直接查找已接入硬盘。
        QTimer.singleShot(0, self.on_scan)

    # ------------------------------------------------------------------ #
    # 构造界面
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("Root")
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(16, 12, 16, 8)
        root_layout.setSpacing(10)

        root_layout.addLayout(self._build_topbar())

        # 顶层功能切换：硬盘健康 / 文件功能，两个完全独立的页面
        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_health_page())
        self.stack.addWidget(self._build_files_page())
        root_layout.addWidget(self.stack, 1)
        self._mode_group.idClicked.connect(self.stack.setCurrentIndex)

        self.setCentralWidget(root)
        self.statusBar().showMessage("就绪")
        self._build_status_widgets()

    def _build_topbar(self) -> QHBoxLayout:
        bar = QHBoxLayout()
        bar.setSpacing(10)

        # 品牌区与窗口标题栏共用应用图标，缩小后仍保持一致的识别标记。
        logo = QLabel()
        logo.setFixedSize(32, 32)
        logo.setPixmap(QApplication.windowIcon().pixmap(QSize(32, 32)))
        logo.setToolTip("DiskSentinel · 磁盘哨兵")
        bar.addWidget(logo)

        title = QLabel("DISKSENTINEL")
        title.setObjectName("AppTitle")
        bar.addWidget(title)

        subtitle = QLabel("磁盘哨兵 · 硬盘健康与文件维护")
        subtitle.setObjectName("Faint")
        bar.addWidget(subtitle)

        # 长任务（内容校验 / 单盘复检）进行中的全局指示：切到别的页签也看得到，
        # 点一下直接跳回正在跑的页面。空闲时整个按钮隐藏。
        self.btn_activity = QPushButton("")
        self.btn_activity.setObjectName("ActivityPill")
        self.btn_activity.setCursor(Qt.PointingHandCursor)
        self.btn_activity.setToolTip("点击回到正在运行的页面")
        self.btn_activity.clicked.connect(self._goto_activity)
        self.btn_activity.hide()
        bar.addWidget(self.btn_activity)
        self._activity_source = ""
        self._activity_text = ""

        bar.addStretch(1)

        # 顶栏只放两个模式开关（连体分段样式）；「数据目录」在底部状态栏，
        # 「扫描/检测」贴近左侧列表，右上角不再堆按钮。
        mode_switch = QFrame()
        mode_switch.setObjectName("ModeSwitcher")
        mode_layout = QHBoxLayout(mode_switch)
        mode_layout.setContentsMargins(3, 3, 3, 3)
        mode_layout.setSpacing(2)
        self.btn_mode_health = QPushButton("硬盘健康")
        self.btn_mode_health.setObjectName("ModeFirst")
        self.btn_mode_health.setCheckable(True)
        self.btn_mode_health.setChecked(True)
        self.btn_mode_health.setToolTip(
            "硬盘 SMART 健康监控：检测硬盘、保存快照、趋势与健康报告。"
        )
        mode_layout.addWidget(self.btn_mode_health)

        self.btn_mode_files = QPushButton("文件功能")
        self.btn_mode_files.setObjectName("ModeSecond")
        self.btn_mode_files.setCheckable(True)
        self.btn_mode_files.setToolTip(
            "冷备硬盘文件管理：文件比对、内容校验，检查两块备份盘的同步与文件状态。"
        )
        mode_layout.addWidget(self.btn_mode_files)
        bar.addWidget(mode_switch)

        mode_group = QButtonGroup(self)
        mode_group.setExclusive(True)
        mode_group.addButton(self.btn_mode_health, 0)
        mode_group.addButton(self.btn_mode_files, 1)
        self._mode_group = mode_group
        return bar

    def _build_health_page(self) -> QWidget:
        """硬盘健康功能页：左侧列表/详情分栏，动作按钮在左侧面板顶部。"""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_left_panel())
        splitter.addWidget(self._build_right_panel())
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([340, 820])
        layout.addWidget(splitter, 1)
        return page

    def _build_files_page(self) -> QWidget:
        """文件功能页：盘对校验 / 单盘自检 / 校验历史，三块互不干扰的子页签。"""
        from .history_tab import HistoryTab
        from .pair_tab import PairTab
        from .watch_tab import WatchTab

        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 6, 0, 0)
        layout.setSpacing(0)

        self.files_tabs = QTabWidget()
        self.files_tabs.setDocumentMode(True)
        self.tab_pair = PairTab()
        self.tab_watch = WatchTab()
        self.tab_history = HistoryTab(self.tab_pair.store, self.tab_watch.watch)
        self.files_tabs.addTab(self.tab_pair, "盘对校验")
        self.files_tabs.addTab(self.tab_watch, "单盘自检")
        self.files_tabs.addTab(self.tab_history, "校验历史")
        # 切到历史页时自动刷新，省得用户手动点刷新
        self.files_tabs.currentChanged.connect(self._on_files_tab_changed)
        layout.addWidget(self.files_tabs, 1)

        self.tab_pair.activity.connect(lambda text: self._set_activity("pair", text))
        self.tab_watch.activity.connect(lambda text: self._set_activity("watch", text))
        return page

    def _set_activity(self, source: str, text: str) -> None:
        if text:
            self._activity_source = source
            self._activity_text = text
            self.btn_activity.setText(text)
            self.btn_activity.show()
        else:
            self._activity_source = ""
            self._activity_text = ""
            self.btn_activity.hide()
            # 自检续跑会更新同一个任务 ID，完成后刷新当前历史页，避免继续显示旧清单。
            if self.files_tabs.currentWidget() is self.tab_history:
                self.tab_history.refresh()

    def _goto_activity(self) -> None:
        """点顶栏的进行中指示：切到文件功能里对应的子页签。"""
        if not self._activity_source:
            return
        target = self.tab_pair if self._activity_source == "pair" else self.tab_watch
        self._mode_group.button(1).setChecked(True)
        self.stack.setCurrentIndex(1)
        self.files_tabs.setCurrentWidget(target)
        self.files_tabs.setFocus()

    def _on_files_tab_changed(self, index: int) -> None:
        if self.files_tabs.widget(index) is self.tab_history:
            self.tab_history.refresh()

    def _build_left_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("Panel")
        panel.setMinimumWidth(300)
        panel.setMaximumWidth(430)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 10, 8, 10)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setContentsMargins(6, 0, 0, 0)
        header.setSpacing(8)
        title = QLabel("硬盘")
        title.setObjectName("SectionTitle")
        header.addWidget(title)
        header.addStretch(1)
        self.btn_scan = QPushButton("扫描硬盘")
        self.btn_scan.setToolTip("查找当前接入本机的所有硬盘")
        self.btn_scan.clicked.connect(self.on_scan)
        header.addWidget(self.btn_scan)
        self.btn_collect = QPushButton("立即检测")
        self.btn_collect.setObjectName("Primary")
        self.btn_collect.setEnabled(False)
        self.btn_collect.setToolTip("选中左侧一块硬盘后可用：读取并保存一次 SMART 快照")
        self.btn_collect.clicked.connect(self.on_collect)
        header.addWidget(self.btn_collect)
        layout.addLayout(header)

        self.disk_list = QListWidget()
        self.disk_list.setSelectionMode(QListWidget.SingleSelection)
        self.disk_list.currentRowChanged.connect(self.on_disk_selected)
        self.disk_list.itemSelectionChanged.connect(self._update_disk_selection)
        self.disk_list.itemPressed.connect(self._mark_user_pick)
        self.disk_list.itemActivated.connect(self._mark_user_pick)
        self.disk_list.installEventFilter(self)
        layout.addWidget(self.disk_list, 1)

        self.left_hint = QLabel("尚未扫描")
        self.left_hint.setObjectName("Faint")
        self.left_hint.setContentsMargins(6, 0, 0, 0)
        self.left_hint.setWordWrap(True)
        footer = QHBoxLayout()
        footer.addWidget(self.left_hint, 1)
        self.btn_overall_report = QPushButton("整体报告")
        self.btn_overall_report.setToolTip("汇总所有已接入和历史硬盘的最近报告，不触发检测")
        self.btn_overall_report.clicked.connect(self._show_overall_report)
        footer.addWidget(self.btn_overall_report)
        layout.addLayout(footer)
        return panel

    def _build_right_panel(self) -> QWidget:
        panel = QWidget()
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        panel_layout.setSpacing(8)

        self.overall_report = OverallHealthReport()
        self.overall_report.disk_requested.connect(self._select_report_disk)
        self.overall_report.refresh_requested.connect(self._show_overall_report)
        self.overall_report.hide()
        panel_layout.addWidget(self.overall_report, 1)

        # 未选中硬盘时只显示居中占位，不渲染一堆空 tab
        self.placeholder = QLabel(
            '<div style="text-align:center;">'
            f'<p style="font-size:17px; font-weight:600; color:{theme.TEXT_MUTED}; margin:0 0 10px 0;">未选择硬盘</p>'
            f'<p style="font-size:12px; color:{theme.TEXT_FAINT}; margin:0 0 4px 0;">'
            "在左侧选择一块硬盘查看数据</p>"
            f'<p style="font-size:12px; color:{theme.TEXT_FAINT}; margin:0;">'
            "列表为空时，请先点【扫描硬盘】</p></div>"
        )
        self.placeholder.setAlignment(Qt.AlignCenter)
        self.placeholder.setWordWrap(True)
        panel_layout.addWidget(self.placeholder, 1, Qt.AlignCenter)

        # 扫描中的状态直接放在内容区正中：状态栏那行小字太容易被忽略
        self.scan_state = QWidget()
        scan_layout = QVBoxLayout(self.scan_state)
        scan_layout.setContentsMargins(0, 0, 0, 0)
        scan_layout.setSpacing(10)
        scan_layout.addStretch(1)
        scan_title = QLabel("正在扫描硬盘…")
        scan_title.setAlignment(Qt.AlignCenter)
        scan_title.setStyleSheet(
            f"font-size:17px; font-weight:600; color:{theme.TEXT_MUTED};"
        )
        scan_layout.addWidget(scan_title)
        self.scan_bar = QProgressBar()
        self.scan_bar.setRange(0, 0)  # 不确定进度，Qt 自动滚动
        self.scan_bar.setTextVisible(False)
        self.scan_bar.setFixedSize(220, 4)
        self.scan_bar.setObjectName("ScanBar")
        scan_layout.addWidget(self.scan_bar, 0, Qt.AlignCenter)
        scan_hint = QLabel("正在枚举本机的 SATA / NVMe 设备并读取识别信息，通常几秒钟。")
        scan_hint.setAlignment(Qt.AlignCenter)
        scan_hint.setStyleSheet(f"font-size:12px; color:{theme.TEXT_FAINT};")
        scan_layout.addWidget(scan_hint)
        scan_layout.addStretch(1)
        self.scan_state.hide()
        panel_layout.addWidget(self.scan_state, 1)

        # 选中"历史记录"（当前未接入本机）时的引导条。放在页签之外，
        # 这样任何页签下用户都能看到"为什么看不到实时数据、下一步该做什么"。
        self.offline_notice = QFrame()
        self.offline_notice.setObjectName("Info")
        offline_layout = QHBoxLayout(self.offline_notice)
        offline_layout.setContentsMargins(12, 8, 12, 8)
        offline_layout.setSpacing(10)
        self.offline_label = QLabel("")
        self.offline_label.setObjectName("InfoText")
        self.offline_label.setWordWrap(True)
        offline_layout.addWidget(self.offline_label, 1)
        self.btn_rescan = QPushButton("重新扫描")
        self.btn_rescan.clicked.connect(self.on_scan)
        offline_layout.addWidget(self.btn_rescan, 0, Qt.AlignVCenter)
        self.offline_notice.hide()
        panel_layout.addWidget(self.offline_notice)

        # 全局快照选择控制概览、属性、报告和原始数据，趋势也截止到该次检测。
        self.record_bar = QFrame()
        self.record_bar.setObjectName("RecordBar")
        record_layout = QVBoxLayout(self.record_bar)
        record_layout.setContentsMargins(14, 10, 14, 10)
        record_layout.setSpacing(7)
        record_selector = QHBoxLayout()
        record_selector.setSpacing(10)
        record_title = QLabel("检测记录")
        record_title.setObjectName("SectionTitle")
        record_selector.addWidget(record_title)
        self.health_snapshot_combo = StyledComboBox()
        self.health_snapshot_combo.setMinimumWidth(220)
        self.health_snapshot_combo.currentIndexChanged.connect(self._on_health_snapshot_changed)
        record_selector.addWidget(self.health_snapshot_combo)
        record_selector.addStretch(1)
        # 将本次会话状态单独呈现，避免重复时间和长提示挤在同一行。
        self.record_session = QLabel("本次未检测")
        self.record_session.setObjectName("SessionBadge")
        self.record_session.setAlignment(Qt.AlignCenter)
        record_selector.addWidget(self.record_session)
        record_layout.addLayout(record_selector)
        self.record_status = QLabel("")
        self.record_status.setWordWrap(True)
        record_layout.addWidget(self.record_status)
        self.record_bar.hide()
        panel_layout.addWidget(self.record_bar)

        self.tabs = QTabWidget()
        self.tabs.setObjectName("HealthTabs")
        self.tabs.setDocumentMode(True)
        self.tabs.hide()

        self.tab_overview = self._build_overview_tab()
        self.tab_attrs = self._build_attrs_tab()
        self.tab_trend = self._build_trend_tab()
        self.tab_report = self._build_report_tab()
        self.tab_raw = self._build_raw_tab()

        self.tabs.addTab(self.tab_overview, "概览")
        self.tabs.addTab(self.tab_attrs, "属性表")
        self.tabs.addTab(self.tab_trend, "趋势")
        self.tabs.addTab(self.tab_report, "健康报告")
        self.tabs.addTab(self.tab_raw, "原始数据")
        panel_layout.addWidget(self.tabs, 1)
        return panel

    def _show_overall_report(self) -> None:
        """汇总左侧已经识别出的设备与档案，仅读取各盘最近的已保存快照。"""
        if self._busy or self._close_pending:
            return
        entries = self.store.disks()
        records = []
        for device, key in self._rows:
            if device is None and key is None:
                continue  # 左侧分组标题不是硬盘。
            entry = entries.get(key or "", {})
            model = (device.model or device.name) if device else entry.get("model") or "未知型号"
            serial = device.serial if device else str(entry.get("serial") or "")
            error = (self._collection_errors.get(device.identity) or device.error) if device else ""
            if device and not device.reachable and not error:
                error = "设备当前不可访问"
            history = []
            raw = None
            try:
                history = self.store.history(key) if key else []
                if history:
                    raw = self.store.load_raw(key, str(history[-1].get("snapshot_id")))
                rep = report.build(history, raw, model=model, is_ssd=device.is_ssd if device else None)
            except (OSError, ValueError, TypeError) as exc:
                # 某个档案损坏不能阻止其他硬盘的报告显示，也不能借用别盘的结论。
                error = str(exc)
                rep = report.build([], model=model)
                rep.headline = "该硬盘的历史数据未能完整读取，暂时无法汇总。"
            timestamp = str(history[-1].get("timestamp") or "") if history else ""
            age_days = None
            if timestamp:
                try:
                    recorded = datetime.fromisoformat(timestamp)
                    age_days = max(0, (datetime.now(recorded.tzinfo) - recorded).days)
                except ValueError:
                    pass
            checked = bool(device and device.identity in self._checked_this_session and not error)
            status = ("已接入 · 读取失败" if error else "已接入 · 本次已检测" if checked else
                      "已接入 · 本次未完成有效检测") if device else "未接入 · 仅历史记录"
            records.append({
                "token": f"live:{device.identity}" if device else f"saved:{key}",
                "model": model, "serial": serial,
                "capacity": device.capacity_text if device else _capacity_text(entry.get("capacity_bytes", 0)),
                "location": (device.letters_text or device.name) if device else "当前未接入",
                "online": device is not None, "checked": checked, "status": status,
                "timestamp": timestamp.replace("T", " "), "count": len(history),
                "age_days": age_days, "error": error, "report": rep,
            })
        scan_note = f"最近扫描失败：{self._scan_error}" if self._scan_error else (
            "尚未完成本次硬盘扫描，接入状态可能不完整。" if not self._scan_completed else "")
        self.overall_report.set_records(records, scan_note)
        self._overall_report_open = True
        for widget in (self.placeholder, self.scan_state, self.offline_notice, self.record_bar, self.tabs):
            widget.hide()
        self.overall_report.show()

    def _select_report_disk(self, token: str) -> None:
        """报告导航复用左侧的设备身份，直接查看报告，不附带触发首次检测。"""
        if self._busy or self._close_pending:
            return
        for row, (device, key) in enumerate(self._rows):
            if device is None and key is None:
                continue
            current = f"live:{device.identity}" if device else f"saved:{key}"
            if current != token:
                continue
            self._suppress_select = True
            self.disk_list.setCurrentRow(row)
            self._suppress_select = False
            self._user_pick = False
            self._apply_selection(device, key)
            self.tabs.setCurrentWidget(self.tab_report)
            return
        self.statusBar().showMessage("该硬盘的列表状态已经变化，请重新扫描或刷新报告。", 5000)
        self._show_overall_report()

    def _build_overview_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(12)

        self.header_card = QFrame()
        self.header_card.setObjectName("Card")
        header_layout = QHBoxLayout(self.header_card)
        header_layout.setContentsMargins(16, 14, 16, 14)
        header_layout.setSpacing(12)

        text_box = QVBoxLayout()
        text_box.setSpacing(3)
        self.lbl_model = QLabel("未选择硬盘")
        self.lbl_model.setStyleSheet("font-size:16px; font-weight:600;")
        self.lbl_sub = QLabel("—")
        self.lbl_sub.setObjectName("Muted")
        self.lbl_sub.setWordWrap(True)
        text_box.addWidget(self.lbl_model)
        text_box.addWidget(self.lbl_sub)
        header_layout.addLayout(text_box, 1)

        # 对标 CrystalDiskInfo 的关键识别信息：固件 / 接口 / 盘符 / 主机总计写入
        grid_box = QGridLayout()
        grid_box.setHorizontalSpacing(10)
        grid_box.setVerticalSpacing(3)
        self.kv_labels: dict[str, QLabel] = {}
        for row, title in enumerate(("固件版本", "接口", "盘符", "主机总计写入")):
            name = QLabel(title)
            name.setObjectName("Faint")
            value = QLabel("—")
            value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            grid_box.addWidget(name, row, 0)
            grid_box.addWidget(value, row, 1)
            self.kv_labels[title] = value
        header_layout.addLayout(grid_box)

        self.lbl_badge = QLabel("未检测")
        self.lbl_badge.setAlignment(Qt.AlignCenter)
        header_layout.addWidget(self.lbl_badge, 0, Qt.AlignTop)
        layout.addWidget(self.header_card)

        # 健康结论卡：用户只想知道"这盘还能不能用"，所以结论放在最上面，
        # 参数明细留在下面按需查看。
        self.verdict_card = QFrame()
        self.verdict_card.setObjectName("VerdictCard")
        verdict_layout = QHBoxLayout(self.verdict_card)
        verdict_layout.setContentsMargins(16, 12, 16, 12)
        verdict_layout.setSpacing(12)

        self.verdict_bar = QFrame()
        self.verdict_bar.setFixedWidth(3)
        self.verdict_bar.setStyleSheet(f"background:{theme.OK}; border-radius:1px;")
        verdict_layout.addWidget(self.verdict_bar)

        verdict_text = QVBoxLayout()
        verdict_text.setSpacing(4)
        self.lbl_verdict_tag = QLabel("健康结论")
        self.lbl_verdict_tag.setObjectName("Faint")
        self.lbl_verdict_headline = QLabel("—")
        self.lbl_verdict_headline.setWordWrap(True)
        self.lbl_verdict_headline.setStyleSheet("font-size:15px; font-weight:600;")
        self.lbl_verdict_action = QLabel("")
        self.lbl_verdict_action.setObjectName("Muted")
        self.lbl_verdict_action.setWordWrap(True)
        verdict_text.addWidget(self.lbl_verdict_tag)
        verdict_text.addWidget(self.lbl_verdict_headline)
        verdict_text.addWidget(self.lbl_verdict_action)
        verdict_layout.addLayout(verdict_text, 1)

        self.btn_open_report = QPushButton("完整报告")
        self.btn_open_report.setToolTip("查看按指标与趋势生成的完整文字报告，可整段复制")
        self.btn_open_report.clicked.connect(
            lambda: self.tabs.setCurrentWidget(self.tab_report)
        )
        verdict_layout.addWidget(self.btn_open_report, 0, Qt.AlignTop)
        layout.addWidget(self.verdict_card)

        cards = QHBoxLayout()
        cards.setSpacing(12)
        self.card_status = StatCard("综合健康结论")
        self.card_hours = StatCard("通电时间")
        self.card_temp = StatCard("检测温度")
        self.card_wear = StatCard("剩余寿命估算")
        for card in (self.card_status, self.card_hours, self.card_temp, self.card_wear):
            cards.addWidget(card, 1)
        layout.addLayout(cards)

        self.notice = QFrame()
        self.notice.setObjectName("Notice")
        notice_layout = QHBoxLayout(self.notice)
        notice_layout.setContentsMargins(12, 8, 12, 8)
        self.notice_label = QLabel("")
        self.notice_label.setObjectName("Muted")
        self.notice_label.setWordWrap(True)
        notice_layout.addWidget(self.notice_label)
        self.notice.hide()
        layout.addWidget(self.notice)

        # 表格与说明共用一个卡片，保持标题、数据列和滚动区域的边界一致。
        metrics_card = QFrame()
        metrics_card.setObjectName("Card")
        metrics_layout = QVBoxLayout(metrics_card)
        metrics_layout.setContentsMargins(14, 12, 14, 6)
        metrics_layout.setSpacing(8)
        metrics_header = QHBoxLayout()
        table_title = QLabel("关键指标")
        table_title.setObjectName("SectionTitle")
        metrics_header.addWidget(table_title)
        metrics_header.addStretch(1)
        self.metrics_context = QLabel("")
        self.metrics_context.setObjectName("Faint")
        metrics_header.addWidget(self.metrics_context)
        metrics_layout.addLayout(metrics_header)

        self.metrics_table = QTableWidget(0, 5)
        self.metrics_table.setHorizontalHeaderLabels(["指标", "本次", "上次", "变化", "类型"])
        for column in range(5):
            alignment = Qt.AlignLeft if column == 0 else Qt.AlignRight
            self.metrics_table.horizontalHeaderItem(column).setTextAlignment(alignment | Qt.AlignVCenter)
        self.metrics_table.verticalHeader().setVisible(False)
        self.metrics_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.metrics_table.setSelectionMode(QTableWidget.NoSelection)
        self.metrics_table.setShowGrid(False)
        self.metrics_table.setAlternatingRowColors(True)
        header = self.metrics_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for column in range(1, 5):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        metrics_layout.addWidget(self.metrics_table, 1)
        layout.addWidget(metrics_card, 1)
        return page

    def _build_attrs_tab(self) -> QWidget:
        """对标 CrystalDiskInfo 的完整属性表。"""
        page = QWidget()
        page.setObjectName("HealthContent")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        bar = QHBoxLayout()
        self.attrs_hint = QLabel("")
        self.attrs_hint.setObjectName("Faint")
        bar.addWidget(self.attrs_hint)
        bar.addStretch(1)
        self.btn_export_attrs = QPushButton("导出 CSV")
        self.btn_export_attrs.setToolTip("把当前快照的完整属性表导出成 CSV")
        self.btn_export_attrs.clicked.connect(self._export_attrs_csv)
        bar.addWidget(self.btn_export_attrs)
        layout.addLayout(bar)

        self.attrs_table = QTableWidget(0, 0)
        self.attrs_table.verticalHeader().setVisible(False)
        self.attrs_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.attrs_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.attrs_table.setAlternatingRowColors(True)
        layout.addWidget(self.attrs_table, 1)
        return page

    def _render_attrs(self, raw: dict[str, Any] | None, snapshot_id: str) -> None:
        self.attrs_table.setRowCount(0)
        self.attrs_table.setColumnCount(0)
        if not raw:
            self.attrs_hint.setText("尚无快照，点击【立即检测】后可查看完整属性表")
            return

        self.attrs_hint.setText(f"当前展示检测快照：{_format_snapshot_id(snapshot_id)}（鼠标悬停可查看各项说明）")
        table = (raw.get("ata_smart_attributes") or {}).get("table") or []

        if table:
            self.attrs_table.setColumnCount(7)
            self.attrs_table.setHorizontalHeaderLabels(
                ["ID", "属性名称", "当前值", "最差值", "临界值", "原始值", "类型"]
            )
            rows = sorted(table, key=lambda a: a.get("id", 0))
            self.attrs_table.setRowCount(len(rows))
            for row, item in enumerate(rows):
                attr_id = item.get("id")
                name = item.get("name") or "(厂商自定义)"
                flags = item.get("flags") or {}
                attr_type = "Pre-fail" if flags.get("prefail") else "Old-age"
                when_failed = item.get("when_failed") or ""
                thresh = item.get("thresh")
                raw_block = item.get("raw") or {}

                values = [
                    str(attr_id),
                    name,
                    str(item.get("value", "—")),
                    str(item.get("worst", "—")),
                    str(thresh) if isinstance(thresh, int) else "—",
                    str(raw_block.get("string") or raw_block.get("value", "—")),
                    attr_type,
                ]
                tooltip = normalize.ata_attr_info(attr_id) if isinstance(attr_id, int) else ""
                if not tooltip:
                    tooltip = f"{name}：厂商自定义属性，含义由厂商定义，观察其变化趋势即可。"
                if when_failed and when_failed != "-":
                    tooltip += f"（当前状态：{when_failed}）"

                for col, text in enumerate(values):
                    cell = QTableWidgetItem(text)
                    if col in (0, 2, 3, 4, 5, 6):
                        cell.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    if col == 5 and isinstance(raw_block.get("value"), int):
                        cell.setToolTip(f"HEX：{raw_block['value'] & 0xFFFFFFFFFFFF:012X}")
                    elif tooltip:
                        cell.setToolTip(tooltip)
                    self.attrs_table.setItem(row, col, cell)
        else:
            log = raw.get("nvme_smart_health_information_log") or {}
            self.attrs_table.setColumnCount(3)
            self.attrs_table.setHorizontalHeaderLabels(["属性", "当前值", "说明"])
            rows = list(log.items())
            self.attrs_table.setRowCount(len(rows))
            for row, (field, value) in enumerate(rows):
                if field == "nsid":
                    continue
                value_text = (
                    f"{value} °C" if field == "temperature" else str(value)
                )
                cells = [field, value_text, normalize.NVME_INFO.get(field, "")]
                for col, text in enumerate(cells):
                    cell = QTableWidgetItem(text)
                    if col == 1:
                        cell.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    self.attrs_table.setItem(row, col, cell)

        header = self.attrs_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        for col in range(2, self.attrs_table.columnCount()):
            header.setSectionResizeMode(col, QHeaderView.ResizeToContents)

    def _build_trend_tab(self) -> QWidget:
        page = QWidget()
        page.setObjectName("HealthContent")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        bar.addWidget(QLabel("指标"))
        self.metric_combo = StyledComboBox()
        self.metric_combo.currentIndexChanged.connect(self._redraw_trend)
        bar.addWidget(self.metric_combo)

        bar.addSpacing(10)
        bar.addWidget(QLabel("对比"))
        self.metric_combo2 = StyledComboBox()
        self.metric_combo2.setToolTip(
            "在同一张图上叠加第二个指标（用右侧 Y 轴），方便看两个量之间的关系，\n"
            "例如温度升高时寿命消耗是否加快。"
        )
        self.metric_combo2.currentIndexChanged.connect(self._redraw_trend)
        bar.addWidget(self.metric_combo2)
        bar.addStretch(1)
        self.trend_legend = QLabel("")
        self.trend_legend.setObjectName("Faint")
        bar.addWidget(self.trend_legend)
        self.trend_hint = QLabel("")
        self.trend_hint.setObjectName("Faint")
        bar.addWidget(self.trend_hint)
        self.btn_export_trend = QPushButton("导出 CSV")
        self.btn_export_trend.setToolTip("把这块硬盘的全部历史指标导出成 CSV，方便长期归档或做表格分析")
        self.btn_export_trend.clicked.connect(self._export_history_csv)
        bar.addWidget(self.btn_export_trend)
        layout.addLayout(bar)

        self.plot = pg.PlotWidget(axisItems={"bottom": pg.DateAxisItem(orientation="bottom")})
        self.plot.showGrid(x=False, y=True, alpha=0.15)
        self.plot.setMouseEnabled(x=True, y=False)
        self.plot.getAxis("left").setWidth(56)
        self.plot.showAxis("right")
        self.plot.getAxis("right").setWidth(56)
        self.plot.getAxis("right").hide()
        # 第二个指标画在独立的 ViewBox 里，共用 X 轴、各用一条 Y 轴
        self._second_view = pg.ViewBox()
        self.plot.scene().addItem(self._second_view)
        self.plot.getAxis("right").linkToView(self._second_view)
        self._second_view.setXLink(self.plot.getViewBox())
        self.plot.getViewBox().sigResized.connect(self._sync_second_view)
        # 数据不足时显示明确的空状态，不展示与检测记录无关的默认 0~1 坐标轴。
        self.trend_empty = QLabel("")
        self.trend_empty.setAlignment(Qt.AlignCenter)
        self.trend_empty.setWordWrap(True)
        layout.addWidget(self.trend_empty, 1)
        self.plot.hide()
        layout.addWidget(self.plot, 1)
        return page

    def _sync_second_view(self) -> None:
        self._second_view.setGeometry(self.plot.getViewBox().sceneBoundingRect())
        self._second_view.linkedViewChanged(
            self.plot.getViewBox(), self._second_view.XAxis
        )

    def _build_report_tab(self) -> QWidget:
        page = QWidget()
        page.setObjectName("HealthContent")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.report_hint = QLabel("")
        self.report_hint.setObjectName("Faint")
        self.report_hint.setWordWrap(True)
        bar.addWidget(self.report_hint, 1)
        self.btn_export_report = QPushButton("导出…")
        self.btn_export_report.setToolTip("把这份报告存成 TXT 或 HTML 文件（HTML 可直接打开/打印）")
        self.btn_export_report.clicked.connect(self._export_report)
        bar.addWidget(self.btn_export_report, 0, Qt.AlignTop)
        self.btn_copy_report = QPushButton("复制报告")
        self.btn_copy_report.setToolTip("把整份报告复制成纯文本，方便存档或粘给别的工具")
        self.btn_copy_report.clicked.connect(self._copy_report)
        bar.addWidget(self.btn_copy_report, 0, Qt.AlignTop)
        layout.addLayout(bar)

        self.report_view = QTextBrowser()
        self.report_view.document().setDocumentMargin(14)
        self.report_view.setOpenExternalLinks(False)
        layout.addWidget(self.report_view, 1)
        return page

    def _copy_report(self) -> None:
        if not self._last_report:
            return
        QApplication.clipboard().setText(self._last_report.text)
        self.statusBar().showMessage("报告已复制到剪贴板", 4000)

    def _export_report(self) -> None:
        if not self._last_report:
            return
        from PySide6.QtWidgets import QFileDialog

        model = self.lbl_model.text().strip() or "硬盘"
        default = str(
            Path.home() / "Desktop"
            / f"{_safe_filename(model)}-健康报告-{datetime.now().strftime('%Y%m%d')}.txt"
        )
        path, selected = QFileDialog.getSaveFileName(
            self, "导出健康报告", default, "文本文件 (*.txt);;网页文件 (*.html)"
        )
        if not path:
            return
        if not path.lower().endswith((".txt", ".html", ".htm")):
            path += ".html" if "html" in (selected or "").lower() else ".txt"

        html = path.lower().endswith((".html", ".htm"))
        try:
            Path(path).write_text(
                self._last_report.html if html else self._last_report.text,
                encoding="utf-8",
            )
        except OSError as exc:
            QMessageBox.warning(self, "导出失败", f"写文件失败：{exc}")
            return

        self.statusBar().showMessage(f"报告已导出：{path}", 8000)
        box = QMessageBox(self)
        box.setWindowTitle("导出完成")
        box.setIcon(QMessageBox.Information)
        box.setText("报告已导出。")
        box.setInformativeText(path)
        open_btn = box.addButton("打开", QMessageBox.ActionRole)
        box.addButton("知道了", QMessageBox.AcceptRole)
        box.exec()
        if box.clickedButton() is open_btn:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _ask_csv_path(self, suffix: str) -> str | None:
        from PySide6.QtWidgets import QFileDialog

        model = _safe_filename(self.lbl_model.text().strip() or "硬盘")
        default = str(
            Path.home() / "Desktop"
            / f"{model}-{suffix}-{datetime.now().strftime('%Y%m%d')}.csv"
        )
        path, _filter = QFileDialog.getSaveFileName(
            self, "导出 CSV", default, "CSV 文件 (*.csv)"
        )
        if not path:
            return None
        return path if path.lower().endswith(".csv") else path + ".csv"

    def _export_attrs_csv(self) -> None:
        """导出当前快照的完整属性表（ATA 与 NVMe 都走表格内容，格式统一）。"""
        if self.attrs_table.columnCount() == 0 or self.attrs_table.rowCount() == 0:
            QMessageBox.information(self, "没有可导出的数据", "当前没有属性表可导出，请先做一次检测。")
            return
        path = self._ask_csv_path("属性表")
        if not path:
            return

        headers = []
        for column in range(self.attrs_table.columnCount()):
            item = self.attrs_table.horizontalHeaderItem(column)
            headers.append(item.text() if item else "")
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(headers)
                for row in range(self.attrs_table.rowCount()):
                    writer.writerow([
                        (self.attrs_table.item(row, column).text()
                         if self.attrs_table.item(row, column) else "")
                        for column in range(self.attrs_table.columnCount())
                    ])
        except OSError as exc:
            QMessageBox.warning(self, "导出失败", f"写文件失败：{exc}")
            return
        self.statusBar().showMessage(f"属性表已导出：{path}", 8000)

    def _export_history_csv(self) -> None:
        if not self.current_key:
            return
        history = self.store.history(self.current_key)
        if not history:
            QMessageBox.information(self, "没有可导出的数据", "这块硬盘还没有检测记录。")
            return
        path = self._ask_csv_path("指标历史")
        if not path:
            return

        keys = [
            key for key in normalize.METRIC_KEYS
            if any(isinstance(row.get(key), (int, float)) for row in history)
        ]
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(
                    ["检测时间"]
                    + [
                        normalize.label_of(key)
                        + (f" ({normalize.unit_of(key)})" if normalize.unit_of(key) else "")
                        for key in keys
                    ]
                )
                for row in history:
                    writer.writerow(
                        [str(row.get("timestamp") or "").replace("T", " ")]
                        + [row.get(key, "") for key in keys]
                    )
        except OSError as exc:
            QMessageBox.warning(self, "导出失败", f"写文件失败：{exc}")
            return
        self.statusBar().showMessage(f"指标历史已导出：{path}", 8000)

    def _build_raw_tab(self) -> QWidget:
        page = QWidget()
        page.setObjectName("HealthContent")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        bar.addWidget(QLabel("快照"))
        self.snapshot_combo = StyledComboBox()
        self.snapshot_combo.currentIndexChanged.connect(self._on_raw_snapshot_changed)
        bar.addWidget(self.snapshot_combo)
        bar.addStretch(1)
        self.raw_path_label = QLabel("")
        self.raw_path_label.setObjectName("Faint")
        bar.addWidget(self.raw_path_label)
        layout.addLayout(bar)

        self.raw_view = QPlainTextEdit()
        self.raw_view.setObjectName("RawData")
        self.raw_view.setReadOnly(True)
        self.raw_view.setLineWrapMode(QPlainTextEdit.NoWrap)
        font = QFont("Consolas")
        font.setStyleHint(QFont.Monospace)
        font.setPointSize(9)
        self.raw_view.setFont(font)
        layout.addWidget(self.raw_view, 1)
        return page

    def _build_status_widgets(self) -> None:
        # 日志入口位于备份按钮左侧，与其他底部入口使用相同样式。
        self.btn_logs = QPushButton("软件日志")
        self.btn_logs.setObjectName("LinkButton")
        self.btn_logs.setCursor(Qt.PointingHandCursor)
        self.btn_logs.setToolTip("按时间倒序查看运行日志，支持级别过滤和内容搜索")
        self.btn_logs.clicked.connect(self._open_logs)
        self.statusBar().addPermanentWidget(self.btn_logs)
        # 底部右侧：备份数据 / 回收站 / 数据目录。都是低频操作，放这里不占顶部空间。
        self.btn_backup = QPushButton("备份数据")
        self.btn_backup.setObjectName("LinkButton")
        self.btn_backup.setCursor(Qt.PointingHandCursor)
        self.btn_backup.setToolTip("把整个 data 目录打包成 zip，换电脑或重装前先备份一份")
        self.btn_backup.clicked.connect(self._backup_data)
        self.statusBar().addPermanentWidget(self.btn_backup)

        self.btn_recycle = QPushButton("回收站")
        self.btn_recycle.setObjectName("LinkButton")
        self.btn_recycle.setCursor(Qt.PointingHandCursor)
        self.btn_recycle.setToolTip("查看已移除的冷备对 / 自检目标，可恢复")
        self.btn_recycle.clicked.connect(self._open_recycle_bin)
        self.statusBar().addPermanentWidget(self.btn_recycle)

        # 「数据目录」不是功能按钮，放底部状态栏，做成蓝色文字链接
        self.btn_dir = QPushButton("数据目录")
        self.btn_dir.setObjectName("LinkButton")
        self.btn_dir.setCursor(Qt.PointingHandCursor)
        self.btn_dir.setToolTip("打开数据保存目录（disks.json 与各硬盘的快照文件）")
        self.btn_dir.clicked.connect(self._open_data_dir)
        self.statusBar().addPermanentWidget(self.btn_dir)

        self.lbl_smartctl = QLabel("")
        self.lbl_smartctl.setObjectName("Faint")
        self.statusBar().addPermanentWidget(self.lbl_smartctl)

        self._refresh_recycle_badge()

    def _open_logs(self) -> None:
        """复用日志窗口，关闭后仍由主窗口管理后台读取线程的生命周期。"""
        if self._log_dialog is None:
            self._log_dialog = LogViewerDialog(self)
        self._log_dialog.refresh()
        self._log_dialog.show()
        self._log_dialog.raise_()
        self._log_dialog.activateWindow()

    def _recycle_count(self) -> int:
        try:
            return (len(self.tab_pair.store.deleted_pairs())
                    + len(self.tab_watch.watch.deleted_targets()))
        except Exception:  # noqa: BLE001
            return 0

    def _refresh_recycle_badge(self) -> None:
        count = self._recycle_count()
        self.btn_recycle.setText(f"回收站 ({count})" if count else "回收站")

    def _open_recycle_bin(self) -> None:
        dialog = RecycleBinDialog(self.tab_pair.store, self.tab_watch.watch, self)
        dialog.changed.connect(self._after_recycle_changed)
        dialog.exec()
        self._refresh_recycle_badge()

    def _after_recycle_changed(self) -> None:
        # 恢复/彻底删除都会改变列表，三个页签都重新从库里读一遍
        self._refresh_recycle_badge()
        self.tab_pair._reload()
        self.tab_watch._reload()
        self.tab_history.refresh()
        self.statusBar().showMessage("回收站已更新", 4000)

    def _backup_data(self) -> None:
        from PySide6.QtWidgets import QFileDialog

        default = str(Path.home() / "Desktop" / backup.default_backup_name())
        target, _filter = QFileDialog.getSaveFileName(
            self, "备份数据到…", default, "Zip 压缩包 (*.zip)"
        )
        if not target:
            return
        if not target.lower().endswith(".zip"):
            target += ".zip"

        self.btn_backup.setEnabled(False)
        self.statusBar().showMessage("正在打包数据…")
        worker = Worker(lambda: backup.backup_data(target), self)
        worker.succeeded.connect(lambda result: self._backup_done(target, result))
        worker.failed.connect(self._backup_failed)
        worker.finished.connect(worker.deleteLater)
        self._backup_worker = worker
        worker.start()

    def _backup_done(self, target: str, result: tuple[int, int]) -> None:
        self.btn_backup.setEnabled(True)
        files, size = result
        self.statusBar().showMessage(f"已备份 {files:,} 个文件", 8000)
        box = QMessageBox(self)
        box.setWindowTitle("备份完成")
        box.setIcon(QMessageBox.Information)
        box.setText("数据已备份完成。")
        box.setInformativeText(
            f"{target}\n{files:,} 个文件，约 {_format_bytes(size)}\n\n"
            "恢复方式：关闭本软件，把压缩包里的 data 目录解压回项目根目录即可。"
        )
        open_btn = box.addButton("打开所在文件夹", QMessageBox.ActionRole)
        box.addButton("知道了", QMessageBox.AcceptRole)
        box.exec()
        if box.clickedButton() is open_btn:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(target).parent)))

    def _backup_failed(self, message: str) -> None:
        self.btn_backup.setEnabled(True)
        self.statusBar().showMessage("备份失败", 5000)
        QMessageBox.warning(self, "备份失败", message)

    # ------------------------------------------------------------------ #
    # 状态
    # ------------------------------------------------------------------ #
    def _update_status_bar(self) -> None:
        """状态栏只留一句话摘要，完整路径等细节进 tooltip。"""
        text_parts: list[str] = []
        tip_parts: list[str] = []
        try:
            path = collector.find_smartctl()
            text_parts.append(f"smartctl {collector.smartctl_version()}")
            tip_parts.append(f"smartctl 路径：{path}")
        except CollectError:
            text_parts.append("未找到 smartctl")
        if not is_admin():
            text_parts.append("非管理员模式")
            tip_parts.append(
                "非管理员运行时错误日志/自检日志可能读取不到。"
                "需要完整数据时用 run_as_admin.bat 启动。"
            )
        self.lbl_smartctl.setText("   ·   ".join(text_parts))
        self.lbl_smartctl.setToolTip("\n".join(tip_parts))

    def _set_busy(self, busy: bool, message: str = "") -> None:
        self._busy = busy
        self.btn_scan.setEnabled(not busy)
        self.btn_collect.setEnabled(not busy and self.current_device is not None and self.current_device.reachable)
        # 操作期间固定当前选择，避免连续点选导致检测结果与选中硬盘错位。
        self.disk_list.setEnabled(not busy)
        self.btn_overall_report.setEnabled(not busy)
        self.health_snapshot_combo.setEnabled(not busy and self.health_snapshot_combo.count() > 0)
        if message:
            self.statusBar().showMessage(message)

    def _run(self, task: Callable[[], Any], on_ok: Callable[[Any], None], busy_message: str) -> None:
        self._set_busy(True, busy_message)
        worker = Worker(task, self)
        worker.succeeded.connect(lambda result: self._finish(on_ok, result))
        worker.failed.connect(self._fail)
        self._health_workers.add(worker)
        worker.finished.connect(lambda w=worker: self._health_worker_finished(w))
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def _health_worker_finished(self, worker: Worker) -> None:
        """线程真正退出后才允许关闭窗口，不在主线程阻塞等待磁盘超时。"""
        self._health_workers.discard(worker)
        if self._close_pending and not self._health_workers:
            self.close()

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        # 文件校验线程属于各页签；不能只等待硬盘健康线程就直接退出。
        running = [worker for worker in self.findChildren(QThread) if worker.isRunning()]
        if running or self._health_workers or self._closing_workers:
            self._close_pending = True
            event.ignore()
            self.centralWidget().setEnabled(False)
            for worker in running:
                control = getattr(worker, "control", None)
                if control is not None:
                    control.pause()
                if worker not in self._closing_workers:
                    self._closing_workers.add(worker)
                    worker.finished.connect(lambda w=worker: self._closing_worker_finished(w))
                    # 线程可能恰好在枚举后结束，补一次检查，避免错过 finished 而一直等待。
                    if not worker.isRunning():
                        QTimer.singleShot(0, lambda w=worker: self._closing_worker_finished(w))
            self.statusBar().showMessage("正在保存任务进度并等待操作结束，完成后自动关闭…")
            return
        super().closeEvent(event)

    def _closing_worker_finished(self, worker: QThread) -> None:
        """结果与暂停信号处理完后再关闭，保持界面响应并避免销毁运行中的线程。"""
        self._closing_workers.discard(worker)
        if self._close_pending:
            QTimer.singleShot(0, self.close)

    def _finish(self, on_ok: Callable[[Any], None], result: Any) -> None:
        self._set_busy(False)
        self._worker = None
        try:
            on_ok(result)
        except StoreIndexError as exc:
            # 后台操作完成时索引也可能刚好损坏，沿用失败提示而不是展示空档案。
            self._fail(str(exc))

    def _fail(self, message: str) -> None:
        self._set_busy(False)
        self._worker = None
        # 失败提示跟随硬盘身份保存；切换后返回也不能把旧结果当作本次成功。
        if self._operation == "collect" and self._active_collect_identity:
            self._collection_errors[self._active_collect_identity] = message
        elif self._operation == "scan":
            self._scan_error = message
        self._operation = ""
        self._active_collect_identity = None
        self._set_scanning(False)
        try:
            self._rebuild_list(self.devices, self._selected_identity())
        except StoreIndexError as exc:
            # 索引故障不能在失败回调里再次抛出，保留原列表并说明恢复方式。
            message = str(exc)
        self.statusBar().showMessage("操作失败", 5000)
        if self._close_pending:
            return
        box = QMessageBox(self)
        box.setWindowTitle("操作失败")
        box.setIcon(QMessageBox.Warning)
        box.setText(message)
        box.addButton("知道了", QMessageBox.AcceptRole)
        box.exec()

    # ------------------------------------------------------------------ #
    # 左侧列表
    # ------------------------------------------------------------------ #
    def _load_archived_only(self) -> None:
        self._rebuild_list([], keep_identity=None)

    def _rebuild_list(self, devices: list[DiskDevice], keep_identity: str | None) -> None:
        # 先读取并校验索引，失败时保留当前列表与选择状态，再由调用方提示恢复方式。
        entries = self.store.disks()
        self._suppress_select = True
        self._user_pick = False
        self.disk_list.clear()
        self._rows: list[tuple[DiskDevice | None, str | None]] = []
        connected_keys: set[str] = set()

        for device in devices:
            key = self.store.find_key(device, disks=entries)
            if key:
                connected_keys.add(key)
            # 使用最近一次快照的实际检测日期，扫描或登记时间不代表完成过检测。
            history = self.store.history(key) if key else []
            badge = "新设备"
            if history:
                badge = str(history[-1].get("timestamp") or "")[:10] or "未检测"
            if not device.reachable or device.identity in self._collection_errors:
                badge = "读取失败"
            subtitle = f"{device.capacity_text} · {device.serial or '无序列号'}"
            self._add_row(device.model or device.name, subtitle, badge, device, key, history=history)

        connected_serials = {
            (device.serial.strip().upper(), device.model)
            for device in devices
            if device.serial.strip()
        }
        archived: list[tuple[str, dict[str, Any]]] = []
        for key, entry in entries.items():
            if key in connected_keys:
                continue
            # 同序列号但 key 不同（历史脏数据）的条目也不再重复显示
            if (str(entry.get("serial") or "").strip().upper(), entry.get("model", "")) in connected_serials:
                continue
            archived.append((key, entry))

        if archived:
            if devices:
                # 分组说明行：把"在线"和"只是之前记录过"分开，避免用户把历史条目当成故障盘
                self._add_group_row("以下本次未发现 · 仅历史记录")
            for key, entry in archived:
                subtitle = f"{_capacity_text(entry.get('capacity_bytes', 0))} · {entry.get('serial') or '无序列号'}"
                self._add_row(
                    entry.get("model") or key, subtitle, "未发现", None, key, muted=True
                )

        if self._rows:
            online = len(devices)
            offline = len(archived)
            if online and offline:
                self.left_hint.setText(f"已接入 {online} 块 · 历史记录 {offline} 块")
            elif online:
                self.left_hint.setText(f"已接入 {online} 块硬盘")
            else:
                self.left_hint.setText("本次未发现可识别的硬盘，以下均为历史记录")
        else:
            self.left_hint.setText("尚未扫描到硬盘")
        if self._scan_error:
            self.left_hint.setText("本次扫描失败，列表信息可能已过期，请重新扫描")
        elif not self._scan_completed:
            self.left_hint.setText("尚未完成扫描，当前仅显示历史记录")

        # 启动/重建后默认不选中任何硬盘，右侧显示「未选择硬盘」占位；
        # 只有重扫后能找回原选中盘（keep_identity）时才恢复选中。
        target = -1
        if keep_identity:
            for index, (device, key) in enumerate(self._rows):
                if (device and device.identity == keep_identity) or key == keep_identity:
                    target = index
                    break

        if target >= 0:
            self.disk_list.setCurrentRow(target)
            self._suppress_select = False
            device, key = self._rows[target]
            self._apply_selection(device, key)
        else:
            self.disk_list.clearSelection()
            self.disk_list.setCurrentRow(-1)
            self._suppress_select = False
            self._apply_selection(None, None)
            # Qt 有可能在布局/获得焦点时自行挑第一行，这里等事件循环空闲再清一次
            QTimer.singleShot(0, self._clear_artifact_selection)

    def _add_row(
        self,
        title: str,
        subtitle: str,
        badge: str,
        device: DiskDevice | None,
        key: str | None,
        muted: bool = False,
        history: list[dict[str, Any]] | None = None,
    ) -> None:
        item = QListWidgetItem()
        item.setSizeHint(QSize(0, 64))
        self.disk_list.addItem(item)
        # 在线与未接入硬盘都复用详情页的报告规则，不能仅用 SMART 总体状态着色。
        if history is None:
            history = self.store.history(key) if key else []
        health_report = None
        if history:
            raw = self.store.load_raw(key, str(history[-1].get("snapshot_id"))) if key else None
            health_report = report.build(
                history, raw, model=title, is_ssd=device.is_ssd if device else None
            )
        widget = DiskItemWidget(
            title, subtitle, badge, muted=muted,
            health_level=health_report.level if health_report else None,
        )
        if health_report:
            widget.setToolTip(
                f"上次检测：{history[-1].get('timestamp', '')}\n"
                f"健康结论：{health_report.level_text}\n{health_report.headline}"
            )
        if device and (not device.reachable or device.identity in self._collection_errors):
            error = self._collection_errors.get(device.identity) or device.error
            widget.setToolTip(f"读取失败：{error}\n底色仅表示上次记录的健康结论，请重新扫描或重试检测。")
        self.disk_list.setItemWidget(item, widget)
        self._rows.append((device, key))

    def _update_disk_selection(self) -> None:
        """同步硬盘块的选中边框，让健康底色在选中、取消选中时保持一致。"""
        for index in range(self.disk_list.count()):
            item = self.disk_list.item(index)
            widget = self.disk_list.itemWidget(item)
            if isinstance(widget, DiskItemWidget):
                widget.setProperty("selected", item.isSelected())
                widget.style().unpolish(widget)
                widget.style().polish(widget)
                widget.update()

    def _add_group_row(self, text: str) -> None:
        item = QListWidgetItem()
        item.setSizeHint(QSize(0, 30))
        item.setFlags(Qt.NoItemFlags)  # 不可选中、不可点
        self.disk_list.addItem(item)
        self.disk_list.setItemWidget(item, GroupRowWidget(text))
        self._rows.append((None, None))  # 占位，保持列表行号与 _rows 索引一致

    # ------------------------------------------------------------------ #
    # 动作
    # ------------------------------------------------------------------ #
    def on_scan(self) -> None:
        if self._busy or self._close_pending:
            return
        self._operation = "scan"
        self._set_scanning(True)
        self._run(collector.scan_devices, self._on_scanned, "正在扫描硬盘…")

    def _set_scanning(self, scanning: bool) -> None:
        """把扫描状态放到内容区正中，并让按钮自身也表达"正在做事"。"""
        self.btn_scan.setText("扫描中…" if scanning else "扫描硬盘")
        self.btn_scan.setEnabled(not scanning)
        if scanning:
            self._overall_report_open = False
            self.overall_report.hide()
            self.record_bar.hide()
            self.placeholder.hide()
            self.tabs.hide()
            self.offline_notice.hide()
            self.scan_state.show()
            self.left_hint.setText("正在扫描本机硬盘…")
        else:
            self.scan_state.hide()

    def _on_scanned(self, devices: list[DiskDevice]) -> None:
        self._set_scanning(False)
        self._operation = ""
        self._scan_completed = True
        self._scan_error = ""
        self.devices = devices
        # 只沿用"用户自己选中过"的那块盘；用户没选就保持未选中状态
        keep = self._selected_identity()
        self._rebuild_list(devices, keep)
        reachable = [d for d in devices if d.reachable]
        self.statusBar().showMessage(
            f"扫描完成：{len(reachable)} 块可访问，{len(devices) - len(reachable)} 块读取失败", 6000
        )

    def _selected_identity(self) -> str | None:
        if self.current_device is not None:
            return self.current_device.identity
        if self.current_key:
            return self.current_key
        return None

    def _mark_user_pick(self, *_args: Any) -> None:
        """鼠标点选/回车确认 = 用户真的想切换这块盘。"""
        self._user_pick = True
        # 同一行重试不会触发 currentRowChanged，鼠标点按或回车也安排一次处理。
        if _args and isinstance(_args[0], QListWidgetItem):
            row = self.disk_list.row(_args[0])
            QTimer.singleShot(0, lambda r=row: self._apply_row_if_user(r))

    def eventFilter(self, obj: Any, event: Any) -> bool:  # noqa: N802 (Qt 命名)
        # 键盘上下键同样是用户主动选择
        if (
            obj is getattr(self, "disk_list", None)
            and event.type() == QEvent.KeyPress
            and event.key()
            in (
                Qt.Key_Up,
                Qt.Key_Down,
                Qt.Key_Home,
                Qt.Key_End,
                Qt.Key_PageUp,
                Qt.Key_PageDown,
            )
        ):
            self._user_pick = True
        return super().eventFilter(obj, event)

    def _clear_artifact_selection(self) -> None:
        """把 Qt 自行设置的"假选中"纠正回来。

        有正在展示的硬盘时把高亮恢复到它；否则清空选中，
        避免出现"列表高亮某一行、右侧却是未选择硬盘"的不一致。
        """
        target = -1
        for index, (device, key) in enumerate(self._rows):
            if self.current_device is not None and device is self.current_device:
                target = index
                break
            if self.current_key and key == self.current_key:
                target = index
                break

        self._suppress_select = True
        if target >= 0:
            self.disk_list.setCurrentRow(target)
        else:
            self.disk_list.clearSelection()
            self.disk_list.setCurrentRow(-1)
        self._suppress_select = False
        self._user_pick = False

    def on_disk_selected(self, row: int) -> None:
        if self._suppress_select or row < 0 or row >= len(self._rows):
            return
        # 注意：Qt 的事件顺序是 currentRowChanged → itemPressed → itemClicked，
        # 所以不能在信号里立刻判断"是不是用户点的"，必须延后一帧再看。
        QTimer.singleShot(0, lambda r=row: self._apply_row_if_user(r))

    def _apply_row_if_user(self, row: int) -> None:
        if self._busy or row != self.disk_list.currentRow():
            return
        picked = self._user_pick
        self._user_pick = False
        if not picked:
            # 列表重建时 Qt 可能自行挑一行，那种"选中"要纠正回来，否则会出现
            # 左边高亮、右边仍是"未选择硬盘"（或内容与高亮不符）的不一致。
            self._clear_artifact_selection()
            return
        if row < 0 or row >= len(self._rows):
            return
        device, key = self._rows[row]
        self._apply_selection(device, key)
        # 仅在用户主动选中在线且没有快照的硬盘时，免确认执行首次检测。
        if device is not None and device.reachable and (key is None or not self.store.history(key)):
            self._start_collect(confirm=False)

    def _apply_selection(self, device: DiskDevice | None, key: str | None) -> None:
        self._overall_report_open = False
        self.overall_report.hide()
        self.current_device = device
        self.current_key = key
        self._view_snapshot_id = None
        self.btn_collect.setEnabled(device is not None and device.reachable and not self._busy)
        if device is None:
            self.btn_collect.setToolTip(
                "该硬盘当前未接入本机，无法读取实时数据。\n"
                "请接上硬盘后点【扫描硬盘】，再选中它进行检测。"
            )
        elif not device.reachable:
            self.btn_collect.setToolTip("设备识别失败，请检查连接或权限后重新扫描。")
        else:
            self.btn_collect.setToolTip(
                "读取并保存一次 SMART 快照（只读取，不会修改硬盘内容）"
            )
        self._refresh_detail()

    def on_collect(self) -> None:
        self._start_collect(confirm=True)

    def _start_collect(self, *, confirm: bool) -> None:
        """共用检测入口：手动点击需确认，首次自动检测直接执行。"""
        device = self.current_device
        if device is None or not device.reachable or self._busy or self._close_pending:
            return
        if confirm and not self._confirm_collect(device):
            return
        self._operation = "collect"
        self._active_collect_identity = device.identity
        self._run(
            lambda: self._collect_task(device),
            self._on_collected,
            f"正在读取 {device.model or device.name} 的 SMART 信息…",
        )

    def _collect_task(self, device: DiskDevice) -> tuple[str, Snapshot, dict[str, Any]]:
        snapshot = collector.read_snapshot(device)
        metrics = normalize.extract_metrics(snapshot.raw)
        key, _ = self.store.save_snapshot(snapshot, metrics)
        return key, snapshot, metrics

    def _on_collected(self, result: tuple[str, Snapshot, dict[str, Any]]) -> None:
        key, snapshot, metrics = result
        self._operation = ""
        old_identity = self._active_collect_identity
        self._active_collect_identity = None
        self.current_key = key
        identity = snapshot.device.identity
        # 同步重新核实后的设备对象；序列号、设备路径和档案使用同一份身份信息。
        self.devices = [snapshot.device if d.name == snapshot.device.name else d for d in self.devices]
        self._collection_errors.pop(old_identity or identity, None)
        self._collection_errors.pop(identity, None)
        if not report.assessment_gaps(metrics, snapshot.raw):
            self._checked_this_session[identity] = snapshot.snapshot_id
        else:
            self._checked_this_session.pop(identity, None)
        self._rebuild_list(self.devices, identity)
        self.statusBar().showMessage(
            f"已保存快照 {snapshot.snapshot_id} · {snapshot.device.model}", 6000
        )

    def _confirm_collect(self, device: DiskDevice) -> bool:
        box = QMessageBox(self)
        box.setWindowTitle("确认检测")
        box.setIcon(QMessageBox.Question)
        box.setText("即将读取并保存一次 SMART 快照：")
        box.setInformativeText(
            f"型号：{device.model or '未知'}\n"
            f"序列号：{device.serial or '无'}\n"
            f"设备：{device.name}\n"
            f"容量：{device.capacity_text}\n\n"
            "该操作只读取数据，不会修改硬盘内容。是否继续？"
        )
        confirm = box.addButton("开始检测", QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(confirm)
        box.exec()
        return box.clickedButton() is confirm

    def _open_data_dir(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.store.root)))

    # ------------------------------------------------------------------ #
    # 详情渲染
    # ------------------------------------------------------------------ #
    def _show_no_selection(self) -> None:
        """右侧只显示居中的「未选择硬盘」，空 tab 一概不展示。"""
        self.scan_state.hide()
        self.placeholder.show()
        self.tabs.hide()
        self.offline_notice.hide()
        self.record_bar.hide()

    def _fill_health_snapshot_combo(self, history: list[dict[str, Any]]) -> None:
        """统一选择检测记录；切换硬盘默认最新，历史记录按时间倒序展示。"""
        self.health_snapshot_combo.blockSignals(True)
        self.health_snapshot_combo.clear()
        for index, row in enumerate(reversed(history)):
            snapshot_id = str(row.get("snapshot_id") or "")
            text = str(row.get("timestamp") or "未知时间").replace("T", " ")
            self.health_snapshot_combo.addItem(("最新 · " if index == 0 else "历史 · ") + text, snapshot_id)
        if self._view_snapshot_id:
            index = self.health_snapshot_combo.findData(self._view_snapshot_id)
            if index >= 0:
                self.health_snapshot_combo.setCurrentIndex(index)
            else:
                self._view_snapshot_id = None
        self.health_snapshot_combo.blockSignals(False)
        self.health_snapshot_combo.setEnabled(bool(history) and not self._busy)

    def _on_health_snapshot_changed(self) -> None:
        """只改变查看范围，不运行检测，也不生成新的快照。"""
        chosen = self.health_snapshot_combo.currentData()
        self._view_snapshot_id = str(chosen) if self.health_snapshot_combo.currentIndex() > 0 else None
        self._refresh_detail()

    def _on_raw_snapshot_changed(self) -> None:
        """原始数据里的时间选择同步到整个健康页面，避免各页签展示不同记录。"""
        index = self.health_snapshot_combo.findData(self.snapshot_combo.currentData())
        if index >= 0 and index != self.health_snapshot_combo.currentIndex():
            self.health_snapshot_combo.setCurrentIndex(index)
        else:
            self._redraw_raw()

    def _update_record_status(self, history: list[dict[str, Any]]) -> None:
        """同时表达记录时效与本次会话结果，读取失败时继续明确标注旧数据来源。"""
        parts: list[str] = []
        color = theme.TEXT_MUTED
        session_text = "本次未检测"
        session_color = theme.TEXT_MUTED
        session_background = "#f1f3f5"
        # 从最近记录向前找数据完整的检测，不把只保存了残缺数据算成成功维护。
        last_valid = None
        for row in reversed(history):
            raw = self.store.load_raw(self.current_key, str(row.get("snapshot_id"))) if self.current_key else None
            if not report.assessment_gaps(row, raw):
                last_valid = row
                break
        if last_valid:
            stamp = str(last_valid.get("timestamp") or "")
            parts.append(f"最近有效检测：{stamp.replace('T', ' ')[:16]}")
            try:
                days = max(0, (datetime.now().date() - datetime.fromisoformat(stamp).date()).days)
                parts.append(f"距今 {days} 天")
                if days >= 30:
                    parts.append("已超过 30 天，建议复检")
                    color = theme.WARN
            except ValueError:
                parts.append("检测日期无法解析，请重新检测")
        else:
            parts.append("尚无完整的有效健康检测记录")

        device = self.current_device
        error = self._collection_errors.get(device.identity, "") if device else ""
        if self._scan_error:
            parts.append("本次扫描失败，设备连接状态尚未确认")
            session_text = "扫描失败"
            session_color = theme.CRIT
            session_background = "#fdeaea"
            color = theme.CRIT
        if device and not device.reachable:
            parts.append("设备读取失败，请检查连接或权限后重新扫描")
            session_text = "读取失败"
            session_color = theme.CRIT
            session_background = "#fdeaea"
            color = theme.CRIT
        elif error:
            parts.append("本次检测失败，当前显示已有记录；悬停可查看失败详情")
            session_text = "检测失败"
            session_color = theme.CRIT
            session_background = "#fdeaea"
            color = theme.CRIT
        elif device:
            if device.identity in self._checked_this_session:
                session_text = "本次已检测"
                session_color = theme.ACCENT_DARK
                session_background = theme.ACCENT_SOFT
            if not device.serial:
                parts.append("设备未提供序列号，同型号同容量硬盘无法可靠区分")
        elif not self._scan_error:
            session_text = "仅历史记录"
        self.record_session.setText(session_text)
        self.record_session.setStyleSheet(
            f"color:{session_color}; background:{session_background};"
            "border-radius:5px; padding:5px 10px; font-size:12px;"
        )
        detail = error or (device.error if device else "") or self._scan_error
        session_hint = detail or "此状态表示本次打开软件后是否检测过，硬盘健康情况请查看下方健康结论。"
        self.record_session.setToolTip(session_hint)
        self.record_status.setToolTip(detail)
        self.record_status.setText(" · ".join(parts))
        self.record_status.setStyleSheet(f"color:{color};")

    def _refresh_detail(self) -> None:
        if self._overall_report_open:
            self._show_overall_report()
            return
        device = self.current_device
        key = self.current_key

        if device is None and key is None:
            self._show_no_selection()
            return

        self.scan_state.hide()
        self.placeholder.hide()
        self.tabs.show()
        self.record_bar.show()
        self.notice.hide()
        self.notice_label.clear()

        entry = self.store.disks().get(key or "", {})
        history: list[dict[str, Any]] = self.store.history(key) if key else []
        self._fill_health_snapshot_combo(history)
        self._update_record_status(history)
        # 查看某次历史时仅使用当时及之前的记录，未来数据不能进入当时的结论。
        if self._view_snapshot_id:
            for index, row in enumerate(history):
                if str(row.get("snapshot_id")) == self._view_snapshot_id:
                    history = history[:index + 1]
                    break
        current = history[-1] if history else None

        model = device.model if device else entry.get("model", "")
        serial = device.serial if device else entry.get("serial", "")
        capacity = device.capacity_text if device else _capacity_text(entry.get("capacity_bytes", 0))

        self.lbl_model.setText(model or "未知型号")
        bits = [capacity, f"序列号 {serial or '无'}"]
        if device:
            bits.append(device.protocol or device.dev_type)
            bits.append(device.name)
            if not device.reachable:
                bits.append("当前不可访问")
        else:
            bits.append("当前未接入本机")
        self.lbl_sub.setText(" · ".join(b for b in bits if b))

        self._update_offline_notice(history)

        raw = (
            self.store.load_raw(key, str(current.get("snapshot_id")))
            if key and current
            else None
        )
        self._fill_header_kv(device, entry, raw)
        if current:
            notes = report.collection_notes(current, raw)
            self.notice_label.setText("\n".join(notes))
            self.notice.setVisible(bool(notes))

        if current is None:
            self._set_badge("none")
            for card in (self.card_status, self.card_hours, self.card_temp, self.card_wear):
                card.set_value("—")
            self.metrics_table.setRowCount(0)
            self.metrics_context.clear()
            hint = (
                "该硬盘尚未保存任何快照。点击左上角【立即检测】开始第一次记录。"
                if device
                else "这块硬盘目前没有接入本机，也没有任何历史快照。接上后再扫描即可检测。"
            )
            self._last_report = report.build([], None, model=str(model or ""))
            self._last_report.headline = hint
            self._last_report.action = "检测一次之后，这里会生成可读的健康结论。"
            self._render_verdict(self._last_report)
            self._render_report(self._last_report)
            self.metric_combo.clear()
            self.metric_combo2.clear()
            self.snapshot_combo.blockSignals(True)
            self.snapshot_combo.clear()
            self.snapshot_combo.blockSignals(False)
            self.plot.clear()
            self._second_view.clear()
            self.raw_view.setPlainText("")
            self.raw_path_label.setText("")
            self.attrs_table.setRowCount(0)
            self.attrs_table.setColumnCount(0)
            self.attrs_hint.setText("尚无快照，点击【立即检测】后可查看完整属性表")
            return

        self._render_overview(current, history)
        self._render_attrs(raw, str(current.get("snapshot_id", "")))

        # 报告只用一套逻辑生成，概览的结论卡和「健康报告」页签共享同一份
        is_ssd = device.is_ssd if device else None
        self._last_report = report.build(
            history, raw, model=str(model or ""), is_ssd=is_ssd
        )
        self._render_verdict(self._last_report)
        self._render_report(self._last_report)
        self._fill_metric_combo(history)
        self._fill_snapshot_combo(key or "")

    def _update_offline_notice(self, history: list[dict[str, Any]]) -> None:
        """选中"历史记录"时，说明为什么没有实时数据、下一步该点哪里。"""
        if self.current_device is not None:
            self.offline_notice.hide()
            return

        count = len(history)
        last = str(history[-1].get("timestamp") or "").replace("T", " ")[:16] if history else ""
        if last:
            detail = f"最近一次记录于 {last}，共 {count} 次"
        else:
            detail = "还没有任何历史记录"

        self.offline_label.setText(
            f"本次扫描未识别到这块硬盘（{detail}），显示的是历史数据。"
            "可能未接入，也可能识别失败；请检查连接和权限，再【重新扫描】并检测。"
        )
        self.offline_notice.show()

    def _fill_header_kv(
        self,
        device: DiskDevice | None,
        entry: dict[str, Any],
        raw: dict[str, Any] | None,
    ) -> None:
        """头部识别信息区（对标 CrystalDiskInfo 的固件/接口/盘符/主机总计写入）。"""
        firmware = device.firmware if device else entry.get("firmware", "")
        protocol = (device.protocol if device else entry.get("protocol", "")) or "—"
        if protocol == "ATA":
            protocol = "SATA (ATA)"
        letters = device.letters_text if device else ""
        written = normalize.host_written_bytes(raw) if raw else None

        self.kv_labels["固件版本"].setText(firmware or "—")
        self.kv_labels["接口"].setText(protocol)
        self.kv_labels["盘符"].setText(letters or "—")
        self.kv_labels["主机总计写入"].setText(_format_bytes(written) if written else "—")
        self.kv_labels["主机总计写入"].setToolTip(
            "开机以来累计写入的数据量，对应 CrystalDiskInfo 的\"主机总计写入\"。\n"
            "这是估算 SSD 寿命消耗最直接的参考。"
        )

    def _render_overview(self, current: dict[str, Any], history: list[dict[str, Any]]) -> None:
        wear = current.get("life_used")
        if wear is None and isinstance(current.get("ssd_life_left"), (int, float)):
            wear = 100 - current["ssd_life_left"]

        self.card_status.setToolTip(
            "与健康报告和左侧底色采用相同的综合判断。\n"
            "剩余寿命估算单独展示，不代表硬盘无故障或未来不会故障。"
        )

        hours = current.get("power_on_hours")
        self.card_hours.set_value(
            f"{int(hours):,} 小时" if isinstance(hours, (int, float)) else "—"
        )
        self.card_hours.setToolTip(
            "累计通电工作小时数，对应 CrystalDiskInfo 的\"通电时间\"。\n"
            "机械盘按万小时计寿命；SSD 更应关注下方的写入量与磨损指标。"
        )

        temp = current.get("temperature")
        if isinstance(temp, (int, float)):
            color = theme.CRIT if temp >= 55 else (theme.WARN if temp >= 50 else None)
            self.card_temp.set_value(f"{int(temp)} °C", color)
        else:
            self.card_temp.set_value("—")
        self.card_temp.setToolTip(
            "盘体当前温度。持续超过 55°C 会加速老化，建议改善机箱风道。\n"
            "空闲时 40~50°C 属于常见范围。"
        )

        if isinstance(wear, (int, float)):
            color = theme.WARN if wear >= 80 else None
            self.card_wear.set_value(f"{max(0, 100 - int(wear))} %", color)
        else:
            self.card_wear.set_value("—")
        self.card_wear.setToolTip(
            "按厂商写入磨损指标估算的剩余寿命，100% 减去寿命消耗。\n"
            "这个百分比不是健康评分，也不是故障概率；无此指标时显示 —。"
        )

        previous = history[-2] if len(history) >= 2 else None
        self.metrics_context.setText(
            f"对比 {str(previous.get('timestamp') or '').replace('T', ' ')[:16]}"
            if previous else "首份记录 · 暂无上次数据"
        )
        keys = [k for k in normalize.METRIC_KEYS if k in current]
        self.metrics_table.setRowCount(len(keys))
        for row, key in enumerate(keys):
            definition = normalize.DEF_BY_KEY[key]
            now_value = current.get(key)
            prev_value = previous.get(key) if previous else None

            name_item = QTableWidgetItem(definition.label)
            name_item.setToolTip(normalize.info_of(key))
            self.metrics_table.setItem(row, 0, name_item)

            now_item = QTableWidgetItem(normalize.format_value(key, now_value))
            now_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            now_item.setToolTip(normalize.info_of(key))
            self.metrics_table.setItem(row, 1, now_item)

            prev_item = QTableWidgetItem(normalize.format_value(key, prev_value) if previous else "—")
            prev_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            prev_item.setForeground(QColor(theme.TEXT_MUTED))
            self.metrics_table.setItem(row, 2, prev_item)

            delta_item = QTableWidgetItem(_delta_text(key, now_value, prev_value))
            delta_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            color = _delta_color(key, now_value, prev_value)
            if color:
                delta_item.setForeground(QColor(color))
            self.metrics_table.setItem(row, 3, delta_item)

            group_item = QTableWidgetItem(_group_text(definition.group))
            group_item.setForeground(QColor(theme.TEXT_MUTED))
            group_item.setToolTip(normalize.group_info_of(definition.group))
            self.metrics_table.setItem(row, 4, group_item)

    def _set_badge(self, severity: str) -> None:
        text, background, foreground = BADGE.get(severity, BADGE["none"])
        if (self.current_device is None and self.current_key) or self._view_snapshot_id:
            text = f"{text} · 历史"
        self.lbl_badge.setText(text)
        self.lbl_badge.setStyleSheet(
            f"color:{foreground}; background:{background}; border-radius:10px;"
            "padding:4px 14px; font-size:12px; font-weight:600;"
        )

    def _render_verdict(self, rep: report.Report) -> None:
        """概览顶部的一句话结论：等级色条 + 结论 + 建议行动。"""
        color = theme.LEVEL_COLORS.get(rep.level, theme.INFO)
        background = BADGE.get(rep.level, BADGE["none"])[1]
        self.verdict_card.setStyleSheet(
            f"QFrame#VerdictCard {{ background:{background};"
            f"border:1px solid {background}; border-radius:10px; }}"
        )
        # 徽章、状态卡和文字结论始终采用同一份综合报告，避免同时出现良好与警告。
        self._set_badge(rep.level)
        self.card_status.set_value(rep.level_text, color)
        self.verdict_bar.setStyleSheet(f"background:{color}; border-radius:1px;")
        self.lbl_verdict_tag.setText(f"健康结论 · {rep.level_text}")
        self.lbl_verdict_tag.setStyleSheet(f"color:{color}; font-size:12px; font-weight:600;")
        self.lbl_verdict_headline.setText(rep.headline)
        self.lbl_verdict_headline.setStyleSheet(
            f"font-size:15px; font-weight:600; color:{theme.TEXT};"
        )
        self.lbl_verdict_action.setText(rep.action)

    def _render_report(self, rep: report.Report) -> None:
        """单盘与整体报告复用同一呈现，确保依据、关键读数和结论一致。"""
        self.report_view.setHtml(report_html(rep))
        self.report_hint.setText("基于所选检测记录；可复制或导出，未检查文件内容")

    def _fill_metric_combo(self, history: list[dict[str, Any]]) -> None:
        keys = [
            key
            for key in normalize.METRIC_KEYS
            if normalize.DEF_BY_KEY[key].plot
            and any(isinstance(row.get(key), (int, float)) for row in history)
        ]
        previous_selection = self.metric_combo.currentData()
        previous_second = self.metric_combo2.currentData()
        for combo in (self.metric_combo, self.metric_combo2):
            combo.blockSignals(True)
        self.metric_combo.clear()
        for key in keys:
            self.metric_combo.addItem(normalize.label_of(key), key)
        if previous_selection in keys:
            self.metric_combo.setCurrentIndex(keys.index(previous_selection))

        self.metric_combo2.clear()
        self.metric_combo2.addItem("（不叠加）", None)
        for key in keys:
            self.metric_combo2.addItem(normalize.label_of(key), key)
        if previous_second in keys:
            self.metric_combo2.setCurrentIndex(keys.index(previous_second) + 1)
        for combo in (self.metric_combo, self.metric_combo2):
            combo.blockSignals(False)
        self._redraw_trend()

    def _fill_snapshot_combo(self, key: str) -> None:
        # 与顶部检测记录保持同一时间范围，避免只有原始数据切到了另一份快照。
        ids = [self.health_snapshot_combo.itemData(i) for i in range(self.health_snapshot_combo.count())]
        previous = self.health_snapshot_combo.currentData()
        self.snapshot_combo.blockSignals(True)
        self.snapshot_combo.clear()
        for snapshot_id in ids:
            self.snapshot_combo.addItem(_format_snapshot_id(snapshot_id), snapshot_id)
        if previous in ids:
            self.snapshot_combo.setCurrentIndex(ids.index(previous))
        self.snapshot_combo.blockSignals(False)
        self._redraw_raw()

    # ------------------------------------------------------------------ #
    # 图表与原始数据
    # ------------------------------------------------------------------ #
    def _redraw_trend(self) -> None:
        self.plot.clear()
        self.plot.hide()
        self.trend_empty.show()
        self.trend_empty.setText(
            f'<p style="font-size:17px; font-weight:600; color:{theme.TEXT_MUTED};">暂无趋势数据</p>'
            f'<p style="font-size:13px; color:{theme.TEXT_FAINT};">积累至少两次有效检测后，可查看指标变化趋势。</p>'
        )
        self._second_view.clear()
        self.plot.getAxis("right").hide()
        self.trend_legend.setText("")
        key = self.metric_combo.currentData()
        if not key or not self.current_key:
            self.trend_hint.setText("")
            return

        history = self.store.history(self.current_key)
        if self._view_snapshot_id:
            for index, row in enumerate(history):
                if str(row.get("snapshot_id")) == self._view_snapshot_id:
                    history = history[:index + 1]
                    break
        points = _points_for(history, key)
        if len(points) < 2:
            self.trend_hint.setText(f"当前 {len(points)} 个数据点")
            return

        self.trend_empty.hide()
        self.plot.show()
        self.plot.plot(
            [p[0] for p in points],
            [p[1] for p in points],
            pen=pg.mkPen(theme.ACCENT, width=2),
            symbol="o",
            symbolSize=6,
            symbolBrush=theme.ACCENT,
            symbolPen=pg.mkPen("#ffffff", width=1),
        )
        self.plot.setLabel("left", normalize.label_of(key), units=normalize.unit_of(key) or None)

        key2 = self.metric_combo2.currentData()
        points2 = _points_for(history, key2) if key2 and key2 != key else []
        if len(points2) >= 2:
            secondary = "#d97706"
            curve = pg.PlotCurveItem(
                [p[0] for p in points2],
                [p[1] for p in points2],
                pen=pg.mkPen(secondary, width=2, style=Qt.DashLine),
                symbol="t",
                symbolSize=6,
                symbolBrush=secondary,
                symbolPen=pg.mkPen("#ffffff", width=1),
            )
            self._second_view.addItem(curve)
            self._second_view.enableAutoRange(axis=pg.ViewBox.YAxis)
            self.plot.getAxis("right").show()
            self.plot.setLabel(
                "right", normalize.label_of(key2), units=normalize.unit_of(key2) or None
            )
            self.plot.getAxis("right").setPen(pg.mkPen(secondary))
            self.plot.getAxis("right").setTextPen(pg.mkPen(secondary))
            self.trend_legend.setText(
                f'<span style="color:{theme.ACCENT};">● {normalize.label_of(key)}（左轴）</span>'
                f'&nbsp;&nbsp;<span style="color:{secondary};">▲ {normalize.label_of(key2)}（右轴）</span>'
            )

        self.plot.enableAutoRange()
        self.trend_hint.setText(f"共 {len(points)} 个数据点")

    def _redraw_raw(self) -> None:
        snapshot_id = self.snapshot_combo.currentData()
        if not snapshot_id or not self.current_key:
            self.raw_view.setPlainText("")
            self.raw_path_label.setText("")
            return
        raw = self.store.load_raw(self.current_key, snapshot_id)
        if raw is None:
            self.raw_view.setPlainText("原始文件已不存在。")
            return
        self.raw_view.setPlainText(json.dumps(raw, ensure_ascii=False, indent=2))
        path = self.store.disk_dir(self.current_key) / "raw" / f"{snapshot_id}.json"
        self.raw_path_label.setText(str(path))


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #

def _capacity_text(value: Any) -> str:
    try:
        size = int(value or 0)
    except (TypeError, ValueError):
        return "未知容量"
    if size <= 0:
        return "未知容量"
    gb = size / 1_000_000_000
    return f"{gb:.0f} GB" if gb < 1000 else f"{gb / 1000:.2f} TB"


def _delta_text(key: str, now: Any, before: Any) -> str:
    if before is None or now is None:
        return "—"
    if not isinstance(now, (int, float)) or not isinstance(before, (int, float)):
        return "—"
    diff = now - before
    if diff == 0:
        return "0"
    sign = "+" if diff > 0 else "−"
    return f"{sign}{normalize.format_value(key, abs(diff))}"


def _delta_color(key: str, now: Any, before: Any) -> str | None:
    if before is None or not isinstance(now, (int, float)) or not isinstance(before, (int, float)):
        return None
    diff = now - before
    if diff == 0:
        return theme.TEXT_FAINT
    group = normalize.group_of(key)
    if diff > 0:
        if group in (normalize.GROUP_CRITICAL, normalize.GROUP_INTERFACE):
            return theme.CRIT
        if key == "temperature":
            return theme.WARN
        return theme.TEXT
    return theme.OK if group == normalize.GROUP_CRITICAL else theme.TEXT_MUTED


def _group_text(group: str) -> str:
    return {
        normalize.GROUP_CRITICAL: "关键",
        normalize.GROUP_INTERFACE: "接口",
        normalize.GROUP_WEAR: "磨损",
        normalize.GROUP_RUNTIME: "运行",
    }.get(group, group)


def _format_bytes(size: int | None) -> str:
    if not size:
        return "—"
    gb = size / 1_000_000_000
    if gb < 1:
        return f"{size / 1_000_000:,.0f} MB"
    return f"{gb:,.0f} GB" if gb < 1000 else f"{gb / 1000:.2f} TB"


def _format_snapshot_id(snapshot_id: str) -> str:
    # 新 ID 的随机后缀只用于唯一识别，界面展示时间；旧秒级 ID 继续兼容。
    time_part = snapshot_id.split("_", 1)[0]
    for pattern in ("%Y%m%dT%H%M%S.%f", "%Y%m%dT%H%M%S"):
        try:
            stamp = datetime.strptime(time_part, pattern)
        except ValueError:
            continue
        display = stamp.strftime("%Y-%m-%d %H:%M:%S")
        return display + (f".{stamp.microsecond:06d}" if "." in time_part else "")
    return snapshot_id


def _safe_filename(text: str) -> str:
    """去掉 Windows 文件名不允许的字符，避免保存对话框里报错。"""
    cleaned = "".join("_" if ch in '\\/:*?"<>|' else ch for ch in text)
    return cleaned.strip().strip(".") or "硬盘"


def _points_for(history: list[dict[str, Any]], key: str) -> list[tuple[float, float]]:
    """把某指标的历史取值转成 (时间戳, 值) 序列，跳过缺失/非数值的点。"""
    out: list[tuple[float, float]] = []
    if not key:
        return out
    for row in history:
        value = row.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        try:
            stamp = datetime.fromisoformat(str(row.get("timestamp"))).timestamp()
        except ValueError:
            continue
        out.append((stamp, float(value)))
    return out
