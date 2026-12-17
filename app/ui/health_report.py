"""健康报告的共用呈现与整体报告页面；只使用已保存的快照，不触发检测。"""
from __future__ import annotations

from html import escape
from typing import Any
from urllib.parse import quote

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QLabel, QPushButton, QTextBrowser, QVBoxLayout, QWidget

from ..report import Report
from . import theme


def report_html(rep: Report, *, detailed: bool = True) -> str:
    """单盘与整体报告使用相同字段；动态内容统一转义，避免名称或错误文本被当作 HTML。"""
    color = theme.LEVEL_COLORS.get(rep.level, theme.INFO)
    chunks = [
        f'<p style="color:{color}; font-weight:600;">{escape(rep.level_text)} · {escape(rep.headline)}</p>',
        f'<p>建议行动：{escape(rep.action)}</p>',
    ]

    def section(title: str, lines: list[str]) -> None:
        if lines:
            chunks.append(f'<h3 style="font-size:13px;">{title}</h3><ul>' +
                          "".join(f"<li>{escape(line)}</li>" for line in lines) + "</ul>")

    if detailed:
        if rep.basis:
            chunks.append('<h3 style="font-size:13px;">判断依据（风险优先）</h3>')
            for item in rep.basis:
                item_color = theme.LEVEL_COLORS.get(item.level, theme.INFO)
                chunks.append(
                    f'<p><b style="color:{item_color};">{escape(item.label)}：{escape(item.value)}</b><br>'
                    f'<span style="color:{theme.TEXT_MUTED};">{escape(item.why)}</span></p>'
                )
        elif rep.level == "ok":
            chunks.append('<p>已读取的监测指标未发现需要单独说明的异常；未提供的指标不作正常判断。</p>')
        else:
            chunks.append('<p>尚无足够的健康判断依据，请先完成有效检测。</p>')
    if rep.readings:
        # 简要模式仍展示关键读数，详细模式再展开全部依据、趋势和建议。
        cells = "".join(
            f'<tr><td style="color:{theme.TEXT_MUTED}; padding-right:18px;">{escape(label)}</td>'
            f'<td>{escape(value)}</td></tr>' for label, value in rep.readings
        )
        chunks.append('<h3 style="font-size:13px;">关键指标（本次已读取）</h3>' +
                      f'<table cellspacing="3">{cells}</table>')
    if detailed:
        section("趋势观察", rep.trends)
        section("建议", rep.advice)
        if rep.meta:
            chunks.append(f'<p style="color:{theme.TEXT_MUTED}; font-size:11px;">' +
                          "<br>".join(escape(line) for line in rep.meta) + "</p>")
    return (f'<div style="font-family:Microsoft YaHei UI; color:{theme.TEXT}; font-size:13px;">' +
            "".join(chunks) + "</div>")


class OverallHealthReport(QWidget):
    """把已接入设备和历史档案放在一起，点击硬盘名称切换至该盘的健康报告。"""

    disk_requested = Signal(str)
    refresh_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._records: list[dict[str, Any]] = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        bar = QHBoxLayout()
        title = QLabel("整体健康报告")
        title.setObjectName("SectionTitle")
        bar.addWidget(title)
        bar.addStretch(1)
        self.details = QCheckBox("显示详细依据与趋势")
        self.details.toggled.connect(self._render)
        bar.addWidget(self.details)
        refresh = QPushButton("刷新报告")
        refresh.setToolTip("重新汇总已有快照，不扫描硬盘或启动检测")
        refresh.clicked.connect(self.refresh_requested)
        bar.addWidget(refresh)
        layout.addLayout(bar)
        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        self.summary.setObjectName("Muted")
        layout.addWidget(self.summary)
        self.view = QTextBrowser()
        self.view.setOpenLinks(False)
        self.view.setOpenExternalLinks(False)
        self.view.document().setDocumentMargin(16)
        self.view.anchorClicked.connect(lambda url: self.disk_requested.emit(url.path()) if url.scheme() == "disk" else None)
        layout.addWidget(self.view, 1)

    def set_records(self, records: list[dict[str, Any]], scan_note: str = "") -> None:
        self._records = records
        online = sum(record["online"] for record in records)
        risk = sum(record["report"].level in ("crit", "warn") for record in records)
        unknown = sum(record["report"].level == "unknown" for record in records)
        pending = sum(record["online"] and not record["checked"] for record in records)
        self.summary.setText(
            f"共 {len(records)} 块 · 已接入 {online} 块 · 历史档案 {len(records) - online} 块\n"
            f"最近记录中需处理 {risk} 块 · 无法判断 {unknown} 块 · 本次尚未完成有效检测 {pending} 块\n"
            "点击硬盘名称查看该盘报告。结论基于各盘最近快照；未检测、读取失败和未接入均不代表当前健康。"
            + (f"\n{scan_note}" if scan_note else "")
        )
        self._render()

    def _render(self, _checked: bool = False) -> None:
        if not self._records:
            self.view.setHtml('<h3>暂时没有可汇总的硬盘</h3><p>扫描硬盘或接入已保存历史的硬盘后，可在这里查看报告。</p>')
            return
        # 报告按最近记录中的风险排序，读取失败优先展示，但不修改其历史健康等级。
        order = {"crit": 0, "warn": 1, "unknown": 2, "info": 3, "ok": 4}
        records = sorted(self._records, key=lambda row: (-1 if row["error"] else order.get(row["report"].level, 2), row["model"]))
        # 简要表一次列出所有硬盘；勾选后再在下方展开每块盘的完整报告。
        chunks = [
            f'<table width="100%" cellpadding="9" cellspacing="0"><tr bgcolor="{theme.BG}">'
            '<th align="left">硬盘</th><th align="left">接入与检测状态</th>'
            '<th align="left">最近报告</th><th align="left">建议行动</th></tr>'
        ]
        for row in records:
            link = escape(quote(row["token"], safe=""), quote=True)
            color = theme.LEVEL_COLORS.get(row["report"].level, theme.INFO)
            age = f'<br><span style="color:{theme.WARN};">已 {row["age_days"]} 天未检测</span>' if row["age_days"] is not None and row["age_days"] >= 30 else ""
            error = f'<br><span style="color:{theme.CRIT};">{escape(row["error"])}</span>' if row["error"] else ""
            chunks.append(
                '<tr><td valign="top">'
                f'<a href="disk:{link}"><b>{escape(row["model"])}</b></a><br>'
                f'{escape(row["capacity"])} · {escape(row["serial"] or "无序列号")}<br>{escape(row["location"])}'
                '</td><td valign="top">'
                f'{escape(row["status"])}<br>{escape(row["timestamp"] or "暂无记录")}{age}{error}'
                '</td><td valign="top">'
                f'<b style="color:{color};">{escape(row["report"].level_text)}</b><br>{escape(row["report"].headline)}'
                '</td><td valign="top">'
                f'{escape(row["report"].action)}</td></tr>'
            )
        chunks.append("</table>")
        if not self.details.isChecked():
            self.view.setHtml("".join(chunks))
            return
        for row in records:
            link = escape(quote(row["token"], safe=""), quote=True)
            heading = f'<h2 style="font-size:15px;"><a href="disk:{link}" style="color:{theme.ACCENT};">{escape(row["model"])}</a></h2>'
            identity = f"{row['capacity']} · 序列号：{row['serial'] or '未提供'} · {row['location']}"
            context = f"{row['status']} · 最近检测：{row['timestamp'] or '暂无'} · {row['count']} 次记录"
            chunks.extend([heading, f"<p>{escape(identity)}<br>{escape(context)}</p>"])
            if row["age_days"] is not None and row["age_days"] >= 30:
                chunks.append(f'<p style="color:{theme.WARN};">距离最近检测已 {row["age_days"]} 天，建议接入后重新检测。</p>')
            if row["error"]:
                chunks.append(f'<p style="color:{theme.CRIT};">数据读取未成功：{escape(row["error"])}。下方结论仅表示已保存的记录。</p>')
            if not row["serial"]:
                chunks.append('<p>设备未提供序列号，同型号同容量设备可能无法可靠区分。</p>')
            chunks.append(report_html(row["report"], detailed=self.details.isChecked()))
            chunks.append("<hr>")
        self.view.setHtml("".join(chunks))
