"""把 SMART 指标和趋势翻译成人话报告。

设计原则（沿用 docs/设计.md）：
  * 不给玄学健康分，只给"结论 + 依据 + 建议"；
  * 依据必须能对上具体指标，用户能自己去【属性表】核对；
  * 结论优先于参数——先告诉用户这块盘能不能继续用、要不要备份，
    再解释是哪些数据支撑这个判断；
  * 区分"硬盘要坏"和"线缆/供电有问题"，两者的建议完全不同。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import normalize

LEVEL_ORDER = {"unknown": -1, "ok": 0, "info": 1, "warn": 2, "crit": 3}
LEVEL_TEXT = {"unknown": "无法判断", "ok": "良好", "info": "提示", "warn": "注意", "crit": "警告"}

# 坏道类：一旦出现就是"盘面/闪存已经在损失可用容量"
BAD_SECTOR_KEYS = {
    "reallocated_sectors": "重映射扇区",
    "pending_sectors": "待映射扇区",
    "uncorrectable_sectors": "不可校正扇区",
    "media_errors": "介质错误",
    "runtime_bad_block": "运行时坏块",
    "added_bad_flash_block": "新增坏块",
}
# 这几项意味着"数据此刻就可能读不出来"，非零就要报出来
SEVERE_BAD_KEYS = ("pending_sectors", "uncorrectable_sectors", "media_errors")
# 累计型计数：裸值的语义由厂商定义（例如三星 252 的裸值是累计值，
# 固件归一化值仍是 100/阈值 10），只能看"是否增长"，绝对值不能当结论。
CUMULATIVE_KEYS = (
    "reallocated_sectors",
    "runtime_bad_block",
    "added_bad_flash_block",
    "ecc_errors",
)

TEMPERATURE_INFO = 50
TEMPERATURE_WARN = 55
LIFE_USED_INFO = 80
LIFE_USED_WARN = 90
SPARE_WARN = 10
# 最近一个月发生过的增长告警继续保留，连续点几次检测不能证明异常已经恢复。
RECENT_WARNING_DAYS = 30


@dataclass
class Basis:
    """一条判断依据：指标 -> 实测值 -> 为什么重要。"""

    label: str
    value: str
    why: str
    level: str = "info"


@dataclass
class Report:
    level: str
    headline: str
    action: str
    basis: list[Basis] = field(default_factory=list)
    trends: list[str] = field(default_factory=list)
    advice: list[str] = field(default_factory=list)
    meta: list[str] = field(default_factory=list)
    # 正常读数也提供可核对的依据；缺失指标不补零，也不据此判正常。
    readings: list[tuple[str, str]] = field(default_factory=list)

    @property
    def level_text(self) -> str:
        return LEVEL_TEXT.get(self.level, self.level)

    @property
    def text(self) -> str:
        """纯文本版，方便整段复制给别人或大模型。"""
        lines = [f"硬盘健康报告", f"结论：{self.headline}", f"建议行动：{self.action}", ""]
        if self.readings:
            lines.append("关键指标（本次已读取）")
            lines.extend(f"- {label}：{value}" for label, value in self.readings)
            lines.append("")
        if self.basis:
            lines.append("一、判断依据")
            lines.extend(f"- {b.label}：{b.value}。{b.why}" for b in self.basis)
            lines.append("")
        if self.trends:
            lines.append("二、趋势观察")
            lines.extend(f"- {t}" for t in self.trends)
            lines.append("")
        if self.advice:
            lines.append("三、建议")
            lines.extend(f"{i}. {a}" for i, a in enumerate(self.advice, 1))
            lines.append("")
        if self.meta:
            lines.append("数据说明：" + "；".join(self.meta))
        return "\n".join(lines).strip() + "\n"

    @property
    def html(self) -> str:
        """独立 HTML 版：方便存档、打印或发给别人看。"""
        colors = {
            "unknown": ("#6b7280", "#f1f3f5"),
            "ok": ("#16803c", "#e8f6ee"),
            "info": ("#2563eb", "#eef3ff"),
            "warn": ("#b45309", "#fdf3e3"),
            "crit": ("#b91c1c", "#fdeaea"),
        }
        fg, bg = colors.get(self.level, colors["info"])

        def esc(text: str) -> str:
            return (
                str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            )

        basis_html = "".join(
            f'<li><span class="label">{esc(b.label)}</span>'
            f'<span class="value">{esc(b.value)}</span>'
            f'<span class="why">{esc(b.why)}</span></li>'
            for b in self.basis
        )
        trends_html = "".join(f"<li>{esc(t)}</li>" for t in self.trends)
        advice_html = "".join(f"<li>{esc(a)}</li>" for a in self.advice)
        meta = "；".join(esc(m) for m in self.meta)

        sections = []
        if self.readings:
            readings_html = "".join(f"<li>{esc(label)}：{esc(value)}</li>" for label, value in self.readings)
            sections.append(f"<h2>关键指标（本次已读取）</h2><ul>{readings_html}</ul>")
        if basis_html:
            sections.append(f"<h2>一、判断依据</h2><ul class='basis'>{basis_html}</ul>")
        if trends_html:
            sections.append(f"<h2>二、趋势观察</h2><ul>{trends_html}</ul>")
        if advice_html:
            sections.append(f"<h2>三、建议</h2><ol>{advice_html}</ol>")

        generated = datetime.now().strftime("%Y-%m-%d %H:%M")
        return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>硬盘健康报告</title>
<style>
  body {{ font-family: "Microsoft YaHei UI", "Microsoft YaHei", sans-serif;
         color:#1f2328; background:#fff; margin:0; padding:32px 40px; line-height:1.7; }}
  .wrap {{ max-width: 860px; margin: 0 auto; }}
  .head {{ border-left: 5px solid {fg}; background: {bg}; border-radius: 8px;
           padding: 16px 20px; margin-bottom: 24px; }}
  .tag {{ display:inline-block; font-size: 12px; color:{fg}; border:1px solid {fg};
          border-radius: 999px; padding: 1px 10px; margin-bottom: 8px; }}
  .head h1 {{ font-size: 20px; margin: 0 0 6px 0; color: {fg}; }}
  .head .action {{ font-size: 14px; color:#374151; margin:0; }}
  h2 {{ font-size: 15px; margin: 26px 0 10px; padding-bottom: 6px;
        border-bottom: 1px solid #eef0f2; }}
  ul, ol {{ padding-left: 22px; }}
  li {{ margin: 8px 0; }}
  ul.basis {{ list-style: none; padding-left: 0; }}
  ul.basis li {{ display: flex; gap: 10px; align-items: baseline; flex-wrap: wrap; }}
  ul.basis .label {{ font-weight: 600; min-width: 120px; }}
  ul.basis .value {{ color: {fg}; font-weight: 600; }}
  ul.basis .why {{ color: #6b7280; font-size: 13px; flex: 1 1 320px; }}
  .meta {{ margin-top: 28px; padding-top: 12px; border-top: 1px solid #eef0f2;
           color: #9aa1a9; font-size: 12px; }}
</style></head>
<body><div class="wrap">
  <div class="head">
    <span class="tag">{esc(self.level_text)}</span>
    <h1>{esc(self.headline)}</h1>
    <p class="action">建议行动：{esc(self.action)}</p>
  </div>
  {''.join(sections)}
  <div class="meta">{meta}<br>生成时间：{generated}</div>
</div></body></html>
"""


# ---------------------------------------------------------------------- #
# 小工具
# ---------------------------------------------------------------------- #
def _num(row: dict[str, Any] | None, key: str) -> float | None:
    if not row:
        return None
    value = row.get(key)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _fmt(key: str, value: float | None) -> str:
    if value is None:
        return "—"
    return normalize.format_value(key, int(value) if float(value).is_integer() else value)


def _fmt_bytes(size: float | None) -> str:
    if size is None or size <= 0:
        return "—"
    units = [("TB", 1e12), ("GB", 1e9), ("MB", 1e6), ("KB", 1e3)]
    for unit, scale in units:
        if size >= scale:
            return f"{size / scale:.1f} {unit}"
    return f"{int(size)} B"


def _when(row: dict[str, Any]) -> str:
    text = str(row.get("timestamp") or "").replace("T", " ")
    return text[:16] if text else "未知时间"


def _nice_date(row: dict[str, Any]) -> str:
    text = str(row.get("timestamp") or "")
    try:
        return datetime.fromisoformat(text).strftime("%Y-%m-%d")
    except ValueError:
        return text[:10] or "未知日期"


def _first_nonzero(history: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
    for row in history:
        value = _num(row, key)
        if value is not None and value > 0:
            return row
    return None


def _span_text(history: list[dict[str, Any]]) -> str:
    if len(history) < 2:
        return ""
    try:
        start = datetime.fromisoformat(str(history[0].get("timestamp")))
        end = datetime.fromisoformat(str(history[-1].get("timestamp")))
    except ValueError:
        return ""
    days = (end - start).total_seconds() / 86400
    if days < 1:
        hours = max(1, round(days * 24))
        return f"{hours} 小时"
    return f"{days:.0f} 天"


def assessment_gaps(current: dict[str, Any], raw: dict[str, Any] | None) -> list[str]:
    """检查判断健康所需的数据，缺失值不能被当作正常的零值。"""
    if raw is None:
        return ["原始 SMART 数据缺失，无法核实本次数据完整性。"]
    if int(_num(current, "exit_status") or 0) & 0x03:
        return ["本次 SMART 读取失败，不能将残留字段当作完整健康数据。"]
    support = raw.get("smart_support") or {}
    if support.get("available") is False:
        return ["设备未提供 SMART 支持，无法完成健康判断。"]
    if support.get("enabled") is False:
        return ["设备的 SMART 未启用，无法完成健康判断。"]
    gaps: list[str] = []
    has_ata = bool((raw.get("ata_smart_attributes") or {}).get("table"))
    has_nvme = bool(raw.get("nvme_smart_health_information_log"))
    if not has_ata and not has_nvme:
        gaps.append("没有读取到有效的 ATA 属性表或 NVMe 健康日志。")
    passed = (raw.get("smart_status") or {}).get("passed")
    if not isinstance(passed, bool) and _num(current, "critical_warning") is None:
        gaps.append("没有读取到固件健康状态或 NVMe 严重告警标志。")
    health_keys = (*BAD_SECTOR_KEYS, "critical_warning", "life_used", "ssd_life_left")
    if not any(_num(current, key) is not None for key in health_keys):
        gaps.append("缺少介质错误、坏道或寿命等关键健康指标。")
    return gaps


def collection_notes(current: dict[str, Any], raw: dict[str, Any] | None) -> list[str]:
    """从当次快照恢复读取限制提示，切盘、重启和查看历史时均能正确展示。"""
    notes = assessment_gaps(current, raw)
    rc = int(_num(current, "exit_status") or 0)
    if rc & 0x04:
        notes.append("部分 SMART 命令失败；可能涉及权限、设备支持或数据校验，结果仅覆盖成功读取的项目。")
    if raw and "ata_smart_attributes" in raw:
        has_error_log = any(key in raw for key in ("ata_smart_error_log", "ata_smart_extended_error_log"))
        has_selftest_log = any(key in raw for key in ("ata_smart_self_test_log", "ata_smart_selftest_log"))
        if not has_error_log or not has_selftest_log:
            notes.append("错误日志或自检日志未完整读取；可用管理员权限重新检测，设备本身也可能不支持这些日志。")
    return notes


def _last_increase(history: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
    """寻找最近一次真实增长；跳过缺失值，计数下降也不抹掉已发生的异常。"""
    previous = None
    changed = None
    for row in history:
        value = _num(row, key)
        if value is None:
            continue
        if previous is not None:
            if value > previous:
                changed = row
        previous = value
    return changed


def _recent_increase(current: dict[str, Any], changed: dict[str, Any] | None) -> bool:
    """按被查看快照的时间计算观察期，查看旧记录时不受今天日期影响。"""
    if changed is None:
        return False
    try:
        age = datetime.fromisoformat(str(current.get("timestamp"))) - datetime.fromisoformat(str(changed.get("timestamp")))
        return 0 <= age.total_seconds() <= RECENT_WARNING_DAYS * 86400
    except (ValueError, TypeError):
        return True


# ---------------------------------------------------------------------- #
# 主入口
# ---------------------------------------------------------------------- #
def build(
    history: list[dict[str, Any]],
    raw: dict[str, Any] | None = None,
    model: str = "",
    is_ssd: bool | None = None,
) -> Report:
    """history 按时间升序，最后一条为本次。"""
    if not history:
        return Report(
            level="unknown",
            headline="这块硬盘还没有任何检测记录。",
            action="点击【立即检测】保存第一份快照，之后这里会自动给出可读的健康结论。",
            advice=["先做一次检测，攒到 2 次以上才能看趋势。"],
        )

    current = history[-1]
    previous = history[-2] if len(history) >= 2 else None
    basis: list[Basis] = []
    levels: list[str] = []

    def add(label: str, value: str, why: str, level: str) -> None:
        basis.append(Basis(label, value, why, level))
        levels.append(level)

    # 1) 固件自己的判定最优先 ------------------------------------------------
    severity = str(current.get("severity") or "")
    rc = int(_num(current, "exit_status") or 0)
    if severity == "error" or rc & 0x08 or (raw is not None and (raw.get("smart_status") or {}).get("passed") is False):
        add(
            "固件 SMART 健康状态",
            "失败",
            "这是硬盘固件自己给出的结论，说明它认为自身已不可靠，优先级高于任何单项指标。",
            "crit",
        )
    elif severity == "warning":
        add("固件健康提示", "存在异常", "采集结果报告了属性阈值异常，需要结合下方指标复查。", "warn")
    # 退出码分别表示当前阈值异常、历史阈值异常、错误日志和自检失败，不能漏掉。
    if rc & 0x10:
        add("当前属性阈值", "达到预失效阈值", "至少一项预失效属性当前已达到厂商阈值。", "crit")
    if rc & 0x20:
        add("历史属性阈值", "曾达到阈值", "存在历史阈值异常，应结合后续记录持续观察。", "info")
    if rc & 0x40:
        add("设备错误日志", "存在历史错误记录", "日志有记录不等于当前介质已损坏，需结合错误类型和新增情况判断。", "info")
    if rc & 0x80:
        add("硬盘自检日志", "存在未被后续成功长自检覆盖的失败记录", "需要关注硬盘内部自检失败，当前操作仅读取这些记录，不会启动自检。", "warn")
    if raw:
        # 直接分析日志内容，兼容旧快照没有保留相应退出位的情况。
        error_log = raw.get("ata_smart_error_log") or {}
        error_count = max((_num(error_log.get(kind), "count") or 0 for kind in ("summary", "extended")), default=0)
        logged_errors = _num(current, "num_err_log_entries") or 0
        previous_errors = _num(previous, "num_err_log_entries")
        if (error_count or logged_errors) and not rc & 0x40:
            add("设备错误日志", f"累计 {int(max(error_count, logged_errors))} 条", "包含历史命令和传输错误，日志条数不能直接当作坏道数。", "info")
        if previous_errors is not None and logged_errors > previous_errors:
            add("设备错误日志变化", f"本次新增 {int(logged_errors - previous_errors)} 条", "请结合日志中的错误类型判断原因，单凭新增条数不能认定介质已损坏。", "info")

        selftest_log = raw.get("ata_smart_self_test_log") or raw.get("ata_smart_selftest_log") or {}
        active_failures = 0
        outdated_failures = 0
        for kind in ("standard", "extended"):
            section = selftest_log.get(kind) or {}
            total = _num(section, "error_count_total")
            outdated = _num(section, "error_count_outdated") or 0
            if total is not None:
                active_failures = max(active_failures, total - outdated)
                outdated_failures = max(outdated_failures, outdated)
            elif section.get("table"):
                # 摘要缺失时只采用最新一条的明确失败，不把中断或仍在执行当作失败。
                latest_status = section["table"][0].get("status") or {}
                if latest_status.get("passed") is False:
                    active_failures = max(active_failures, 1)
        last_test = ((raw.get("ata_smart_data") or {}).get("self_test") or {}).get("status") or {}
        if (active_failures or last_test.get("passed") is False) and not rc & 0x80:
            add("硬盘自检日志", "存在自检失败", "设备内部自检有失败记录，需要结合错误类型与后续检测继续关注。", "warn")
        elif outdated_failures and not active_failures and not rc & 0x80:
            add("历史自检失败", "已被后续成功长自检覆盖", "历史失败仍保留供追溯，当前没有据此判为正在失败。", "info")
    warning = _num(current, "critical_warning")
    if warning:
        # NVMe 告警为位图，逐项解释已有原始值，不把所有非零值说成同一种故障。
        warning_bits = (
            (0x01, "备用容量低于设备阈值"), (0x02, "温度超出设备阈值"),
            (0x04, "介质或内部错误导致可靠性下降"), (0x08, "介质已进入只读模式"),
            (0x10, "易失性内存备份装置故障"), (0x20, "持久内存区域只读或不可靠"),
        )
        reasons = [text for bit, text in warning_bits if int(warning) & bit]
        if int(warning) & ~0x3F:
            reasons.append("含未识别告警位，请核对原始日志")
        add(
            "NVMe 严重告警标志",
            f"0x{int(warning):02X}",
            "；".join(reasons) + "。",
            "crit",
        )

    # 2) 坏道类 ------------------------------------------------------------
    # 2a. 决定性指标：非零即代表"有数据现在可能读不出来"
    for key in SEVERE_BAD_KEYS:
        value = _num(current, key)
        if value is None:
            # 本次漏读不能消除上次异常，保留最近一次已知的风险并说明无法复核。
            last_known = next((v for row in reversed(history[:-1]) if (v := _num(row, key)) is not None), None)
            if last_known is not None and last_known > 0:
                add(BAD_SECTOR_KEYS[key], "本次未读取，历史异常待复核", "最近一次已知计数非零，本次缺失该项，不能视为异常消失。", "crit")
            continue
        if value <= 0:
            continue
        first_row = _first_nonzero(history, key)
        since = f"，最早出现在 {_nice_date(first_row)} 的检测" if first_row else ""
        explanation = {
            "pending_sectors": "存在待重新评估的扇区，相关位置曾读取不稳定，可能影响数据访问。",
            "uncorrectable_sectors": "设备记录了离线扫描中的不可校正扇区，需要核实受影响的数据。",
            "media_errors": "这是累计的介质与数据完整性错误次数，不等于当前不可读扇区数，也不能直接定位损坏文件。",
        }[key]
        add(
            BAD_SECTOR_KEYS[key],
            _fmt(key, value),
            f"{explanation}{since}。请优先确认备份，并结合文件校验和后续变化复核。",
            "crit",
        )

    # 2b. 累计型计数：增长后的观察期内保留告警，避免短时间复测把异常抹掉。
    for key in CUMULATIVE_KEYS:
        value = _num(current, key)
        changed = _last_increase(history, key)
        if value is None:
            if _recent_increase(current, changed):
                add(
                    BAD_SECTOR_KEYS.get(key) or normalize.label_of(key), "本次未读取，近期增长待复核",
                    f"最近增长于 {_when(changed)}，本次缺少该项，继续保留观察提示。",
                    "crit" if key in ("reallocated_sectors", "runtime_bad_block") else "warn",
                )
            continue
        if value <= 0 and changed is None:
            continue
        label = BAD_SECTOR_KEYS.get(key) or normalize.label_of(key)
        prev_value = _num(previous, key)
        first_row = _first_nonzero(history, key)
        since = f"，最早出现在 {_nice_date(first_row)} 的检测" if first_row else ""

        if _recent_increase(current, changed):
            severe = key in ("reallocated_sectors", "runtime_bad_block")
            # 最近一次快照未增长时，仍明确告诉用户该异常正在观察期内。
            change_text = "本次新增" if changed is current else "近期新增，本次未继续增长"
            add(
                label,
                f"{_fmt(key, value)}（{change_text}）",
                f"最近一次增长记录于 {_when(changed)}{since}。"
                f"保留 {RECENT_WARNING_DAYS} 天观察提示，连续复测不增长不代表异常已经恢复。",
                "crit" if severe else "warn",
            )
        elif changed or key in ("reallocated_sectors", "runtime_bad_block"):
            # 重映射扇区是最被广泛认可的坏道信号，即使已稳定也值得备注一句
            add(
                label,
                _fmt(key, value),
                f"存在历史计数{since}，近期没有观察到增长；历史异常仍需定期关注。",
                "info",
            )
        if prev_value is not None and value < prev_value:
            add(label + "计数变化", "计数下降", "计数可能发生重置或读取语义改变，不能直接作为健康恢复的依据。", "info")
        # 新增坏块 / ECC 的绝对值语义由厂商定义，没有增长历史时不据此报警。

    # 3) 接口类：是线的问题，不是盘的问题 -----------------------------------
    crc = _num(current, "crc_errors")
    if crc is not None and crc > 0:
        first_row = _first_nonzero(history, "crc_errors")
        since = f"，最早出现在 {_nice_date(first_row)} 的检测" if first_row else ""
        crc_changed = _last_increase(history, "crc_errors")
        if _recent_increase(current, crc_changed):
            add(
                "接口 CRC 错误",
                f"{_fmt('crc_errors', crc)}（最近增长于 {_when(crc_changed)}）",
                f"存在近期新增的传输校验错误{since}，观察期内继续保留提示。这类错误多数来自 SATA 线缆老化、"
                "接口氧化或供电不稳，通常换根数据线就能解决，不代表硬盘要坏。",
                "warn",
            )
        else:
            add(
                "接口 CRC 错误",
                _fmt("crc_errors", crc),
                f"历史上出现过传输校验失败{since}，最近没有继续增加。建议顺手检查一下线缆。",
                "info",
            )

    # 4) 寿命 / 备用块 -----------------------------------------------------
    life_used = _num(current, "life_used")
    if life_used is None:
        left = _num(current, "ssd_life_left")
        life_used = 100 - left if left is not None else None
    if life_used is not None:
        if life_used >= LIFE_USED_WARN:
            add(
                "寿命消耗",
                f"{int(life_used)}%",
                "已经用掉九成以上标称写入寿命，剩余寿命不多，适合尽早安排替换并把数据迁走。",
                "warn",
            )
        elif life_used >= LIFE_USED_INFO:
            add(
                "寿命消耗",
                f"{int(life_used)}%",
                "写入寿命已经用掉大半，健康度正常但不再年轻，重要数据请保持双份备份。",
                "info",
            )

    spare = _num(current, "available_spare")
    # 原始 NVMe 日志已包含厂商阈值，优先采用；旧快照缺失时才使用现有默认值。
    threshold = _num((raw or {}).get("nvme_smart_health_information_log"), "available_spare_threshold")
    threshold = threshold if threshold is not None and 0 <= threshold <= 100 else None
    spare_limit = threshold if threshold is not None else SPARE_WARN
    if spare is not None and spare < spare_limit:
        add(
            "可用备用块",
            f"{int(spare)}%",
            f"低于{'设备上报' if threshold is not None else '程序默认'}阈值 {spare_limit:g}%，需要确认备份并关注可靠性。",
            "warn",
        )

    # 5) 温度 -------------------------------------------------------------
    temp = _num(current, "temperature")
    if temp is not None:
        if temp >= TEMPERATURE_WARN:
            add(
                "工作温度",
                f"{int(temp)} °C",
                "持续高于 55 °C 会加速电子元件和闪存老化，建议改善风道、清理灰尘或加装散热片。",
                "warn",
            )
        elif temp >= TEMPERATURE_INFO:
            add(
                "工作温度",
                f"{int(temp)} °C",
                "略高于理想区间但在常见范围内，先观察长时间运行后是否继续升高。",
                "info",
            )

    # 6) 结论 -------------------------------------------------------------
    gaps = assessment_gaps(current, raw)
    for note in collection_notes(current, raw):
        add("读取范围", "数据受限", note, "info")
    level = max(levels, key=lambda item: LEVEL_ORDER.get(item, 0)) if levels else "ok"
    if gaps and level not in ("warn", "crit"):
        level = "unknown"
    headline, action = _verdict(level, is_ssd=is_ssd)
    # 传输或散热问题与介质风险分别给建议，不将线缆问题直接解释为盘体损坏。
    active = [item for item in basis if item.level in ("warn", "crit")]
    if active and all(item.label in ("接口 CRC 错误", "工作温度") for item in active):
        headline = "发现接口或散热方面的异常，需要检查运行条件。"
        action = "确认重要数据已有备份，检查异常对应的连接或散热条件，处理后重新检测并观察变化。"
    basis.sort(key=lambda item: LEVEL_ORDER.get(item.level, 0), reverse=True)

    report = Report(level=level, headline=headline, action=action, basis=basis)
    report.trends = _trend_lines(history, current, previous)
    report.advice = _advice(level, basis)
    report.meta = _meta(history, raw, model)
    report.readings = [
        (normalize.label_of(key), _fmt(key, value))
        for key in ("temperature", "power_on_hours", "reallocated_sectors", "pending_sectors",
                    "uncorrectable_sectors", "media_errors", "crc_errors", "life_used",
                    "ssd_life_left", "available_spare")
        if (value := _num(current, key)) is not None
    ]
    return report


def _verdict(level: str, is_ssd: bool | None = None) -> tuple[str, str]:
    if level == "unknown":
        return (
            "有效健康数据不足，暂时无法判断这块硬盘是否健康。",
            "查看读取范围提示，检查连接、设备支持和权限后重新检测。",
        )
    if level == "crit":
        return (
            "这块硬盘已经出现数据损坏风险，不建议继续存放唯一副本。",
            "先把重要数据备份到另一块盘，备份完成前不要在这块盘上做整理、扩容等写入操作，再考虑更换。",
        )
    if level == "warn":
        return (
            "这块硬盘出现需要处理的风险，请结合依据确认备份和后续使用安排。",
            "建议一周内补一份备份，并缩短检测间隔（比如每周一次），看相关计数是否继续增长。",
        )
    if level == "info":
        return (
            "本次检测有需要关注的提示，请结合下方依据和历史变化判断。",
            "关注历史异常及读取限制，按具体提示处理并定期复检。",
        )
    return (
        "这块硬盘目前没有发现任何影响数据安全的迹象。",
        "按现在的节奏使用即可，建议每月检测一次，数据保持双份备份。",
    )


def _trend_lines(
    history: list[dict[str, Any]],
    current: dict[str, Any],
    previous: dict[str, Any] | None,
) -> list[str]:
    out: list[str] = []

    if len(history) < 2:
        out.append("目前只有 1 次检测记录，还看不出趋势；积累 2~3 次之后这里会给出变化情况。")
        return out

    span = _span_text(history)
    span_text = f"，跨度 {span}" if span else ""
    out.append(
        f"共 {len(history)} 次检测，从 {_nice_date(history[0])} 到 {_nice_date(history[-1])}{span_text}。"
    )

    # 温度
    temps = [t for t in (_num(row, "temperature") for row in history) if t is not None]
    if len(temps) >= 2:
        low, high = min(temps), max(temps)
        if high >= TEMPERATURE_WARN:
            out.append(f"已记录温度范围为 {int(low)}~{int(high)} °C，曾达到程序高温提示范围，需结合当时负载和散热情况复核。")
        elif high - low < 3:
            out.append(f"温度很稳定，全部记录都在 {int(low)}~{int(high)} °C 之间。")
        elif temps[-1] > sum(temps[:-1]) / len(temps[:-1]) + 3:
            out.append(
                f"温度在 {int(low)}~{int(high)} °C 之间，最近一次 {int(temps[-1])} °C 高于以往平均，留意散热。"
            )
        else:
            out.append(f"已记录温度在 {int(low)}~{int(high)} °C 之间波动，未达到程序高温提示阈值。")
        if _num(current, "temperature") is None:
            out.append("本次未读取温度，上述范围只包含历史中实际记录的温度。")

    # 坏道类计数
    bad_keys = [k for k in BAD_SECTOR_KEYS if any((_num(r, k) or 0) > 0 for r in history)]
    if not bad_keys:
        # 没有上报某项指标与明确读取到零不同，趋势说明不能把缺失值解释为正常。
        out.append("已读取的坏道相关指标中没有发现非零记录；设备未提供的指标不作正常判断。")
    else:
        for key in bad_keys:
            values = [value for r in history if (value := _num(r, key)) is not None]
            first_row = _first_nonzero(history, key)
            first_text = (
                f"自 {_nice_date(first_row)} 首次出现以来"
                if first_row
                else "从首次记录起"
            )
            label = BAD_SECTOR_KEYS[key]
            if all(value == values[0] for value in values):
                out.append(f"{label}{first_text}一直是 {int(values[-1])}，没有再增加。")
            else:
                out.append(
                    f"{label}在记录范围内从 {int(values[0])} 变化为 {int(values[-1])}"
                    f"（期间最高 {int(max(values))}），请结合最近增长记录判断。"
                )
            if _num(current, key) is None:
                out.append(f"本次未读取{label}，上述记录不能代表本次计数。")

    # 通电时间
    hours_now = _num(current, "power_on_hours")
    hours_prev = _num(previous, "power_on_hours")
    if hours_now is not None and hours_prev is not None:
        delta = hours_now - hours_prev
        if delta > 0:
            out.append(
                f"通电时间从上次的 {int(hours_prev):,} 小时增加到 {int(hours_now):,} 小时"
                f"（两次检测之间增加了 {int(delta)} 小时）。"
            )

    # 写入量
    lba_now = _num(current, "lba_written")
    lba_prev = _num(previous, "lba_written")
    if lba_now is not None and lba_prev is not None and lba_now > lba_prev:
        written = (lba_now - lba_prev) * 512
        out.append(
            f"两次检测之间写入了约 {_fmt_bytes(written)}，累计写入 {_fmt_bytes(lba_now * 512)}。"
        )

    # 寿命消耗
    life_now = _num(current, "life_used")
    life_prev = _num(previous, "life_used")
    if life_now is not None and life_prev is not None and life_now > life_prev:
        out.append(f"寿命消耗估算从 {int(life_prev)}% 上升到 {int(life_now)}%；该比例不能换算为剩余可用年限。")

    return out


def _advice(level: str, basis: list[Basis]) -> list[str]:
    labels = {b.label for b in basis}
    out: list[str] = []
    active = [item for item in basis if item.level in ("warn", "crit")]
    environmental_only = bool(active) and all(item.label in ("接口 CRC 错误", "工作温度") for item in active)

    if environmental_only:
        out.append("先确认重要数据已有独立备份，处理接口或散热异常后重新检测，观察相关指标是否改善。")
    elif level == "unknown":
        out.append("先确认能否读取有效的 SMART 健康数据；数据缺失不能当作硬盘正常。")
    elif level == "crit":
        out.append("立刻在另一块硬盘上保留一份完整备份，备份完成前不要动这块盘上的数据。")
        out.append("对重要文件做一次抽查：打开照片、文档确认能正常读取，而不只是看文件是否存在。")
        out.append("继续每次开机后检测一次，若坏道或不可校正扇区仍在增加，尽快更换硬盘。")
    elif level == "warn":
        out.append("一周内把重要数据再备份一份，并核对关键文件能正常打开。")
        out.append("把检测间隔缩短到每周一次，重点看对应计数是否继续增长。")
    else:
        out.append("保持每月检测一次的频率，数据保持双份备份即可。")

    if "接口 CRC 错误" in labels:
        out.append("换一根新的 SATA 数据线并重新插拔两端接口，接头氧化也会导致 CRC 错误。")
    if "工作温度" in labels:
        out.append("改善散热：清理机箱灰尘、补齐风道，必要时给硬盘加装散热片。")
    if "寿命消耗" in labels or "可用备用块" in labels:
        out.append("持续关注寿命估算与备用块变化；达到设备阈值或持续恶化时安排替换，重要数据保留独立副本。")
    return out


def _meta(history: list[dict[str, Any]], raw: dict[str, Any] | None, model: str) -> list[str]:
    parts: list[str] = []
    if model:
        parts.append(f"对象：{model}")
    if raw:
        if raw.get("serial_number"):
            parts.append(f"序列号：{raw['serial_number']}")
        capacity = _num(raw.get("user_capacity"), "bytes")
        if capacity:
            parts.append(f"容量：{_fmt_bytes(capacity)}")
    parts.append(f"基于 {len(history)} 次 SMART 快照")
    if history:
        parts.append(f"本次检测时间：{_when(history[-1])}")
    if len(history) >= 2:
        span = _span_text(history)
        if span:
            parts.append(f"时间跨度 {span}")
    written = normalize.host_written_bytes(raw) if raw else None
    if written:
        parts.append(f"累计主机写入 {_fmt_bytes(written)}")
    parts.append("结论由本程序根据指标与趋势规则生成，未使用大模型")
    parts.append("报告反映所选快照中的 SMART 状态，不预测剩余年限；未检查文件内容，也不能替代独立备份和文件校验")
    return parts
