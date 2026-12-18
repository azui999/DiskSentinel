"""内容校验（P2）：逐文件读取内容计算 SHA-256，检测静默损坏。

能力（docs/冷备对功能评估.md 的慢通道）：
- 独立进程顺序读取，支持读取无进展超时与可靠中断，避免机械盘并发寻道；
- 断点续跑：中断/暂停的校验下次继续时，已完成文件自动沿用，不重读；
- 增量模式：重新扫描两侧，重读新增、变动和历史问题文件，其余沿用最近完成记录；
- 暂停：协作式检查点，随时中断、进度已入库；
- 比对：两侧清单按 key 流式归并，sha256 不同 → "内容不同"（你的照片案例就是它）。

关于"要不要沿用历史哈希"——这是本模块最容易写错的地方：
静默损坏**不改变文件大小和修改时间**（磁盘位翻转发生在底层，文件系统不知道），
所以只要跨已完成的校验沿用旧哈希，就等于跳过了这个文件的校验，
把"没检查"伪装成"检查通过"。默认因此只沿用未完成校验（真正的断点续跑），
需要提速时由用户显式选择增量模式，并在界面标注"本次未逐字节读取"。

注意：结构比对发现的差异（缺文件/大小不同）在内容校验里同样会报告，
两类差异一次看全。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from .runtime_log import get_logger
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from .pairing import (
    CAT_MTIME,
    CAT_ONLY_A,
    CAT_ONLY_B,
    CAT_SIZE,
    Pair,
    PairError,
    PairStore,
)
from .file_io import IOClient, IOInterrupted, is_excluded_directory, volume_identity

ProgressFn = Callable[[dict[str, Any]], None]

CAT_CONTENT = "content_diff"
CAT_UNREADABLE = "unreadable"
CAT_HISTORY_MISSING = "history_missing"
CATEGORY_EXTRA = {CAT_CONTENT: "内容不同", CAT_UNREADABLE: "无法读取", "history_changed": "历史内容变化",
                  CAT_HISTORY_MISSING: "历史文件两侧缺失"}

_READ_BLOCK = 4 << 20      # 4 MB 读块


class Paused(Exception):
    """用户中断（暂停/退出）。进度已入库，下次校验自动沿用。"""


class Control:
    """协作式暂停控制。"""

    def __init__(self) -> None:
        self._pause = threading.Event()

    def pause(self) -> None:
        self._pause.set()

    @property
    def paused(self) -> bool:
        return self._pause.is_set()

    def check(self) -> None:
        if self._pause.is_set():
            raise Paused()


@dataclass
class VerifyResult:
    counts: dict[str, int] = field(default_factory=lambda: {
        "same": 0, CAT_ONLY_A: 0, CAT_ONLY_B: 0,
        CAT_SIZE: 0, CAT_MTIME: 0, CAT_CONTENT: 0, CAT_UNREADABLE: 0,
    })
    rows: list[dict[str, Any]] = field(default_factory=list)  # 差异行
    reused_files: int = 0        # 沿用历史哈希、未重读的文件数
    hashed_files: int = 0        # 本次实际读取计算的文件数
    read_bytes: int = 0          # 本次实际读取的字节数
    incremental: bool = False    # True = 增量模式（部分文件未逐字节读取）
    base_run_id: int = 0         # 增量所依据的最近完成记录；完整校验不继承完成记录
    resumed_files: int = 0       # 从同模式未完成任务续跑的两侧文件数
    removed_files: int = 0       # 原问题路径已从两侧同时移除的数量，不计作内容修复
    errors: list[str] = field(default_factory=list)
    seconds: float = 0.0
    history_run_id: int = 0      # 同侧历史比较独立于增量继承参照
    scope: dict[str, Any] = field(default_factory=dict)

    @property
    def is_clean(self) -> bool:
        keys = ("only_a", "only_b", "size_diff", "mtime_diff", "content_diff", "unreadable", "history_changed", CAT_HISTORY_MISSING)
        return not self.errors and all(self.counts.get(k, 0) == 0 for k in keys)


@dataclass
class _ReusePlan:
    """本轮可沿用的指纹，并区分历史继承和同一任务的断点续跑。"""

    hashes: dict[tuple[str, str], tuple[str, int, int]] = field(default_factory=dict)
    resumed: set[tuple[str, str]] = field(default_factory=set)
    removed_files: int = 0


# --------------------------------------------------------------------------- #
# 表结构（挂在 PairStore 的 index.db 上，兼容旧库自动升级）
# --------------------------------------------------------------------------- #

_VERIFY_SCHEMA = """
CREATE TABLE IF NOT EXISTS verify_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    pair_id       INTEGER NOT NULL REFERENCES pairs(id),
    algorithm     TEXT NOT NULL DEFAULT 'sha256',
    status        TEXT NOT NULL DEFAULT 'running',   -- running/paused/finished/incomplete/interrupted/abandoned
    started       TEXT NOT NULL,
    finished      TEXT NOT NULL DEFAULT '',
    counts_json   TEXT NOT NULL DEFAULT '{}',
    reused_files  INTEGER NOT NULL DEFAULT 0,
    hashed_files  INTEGER NOT NULL DEFAULT 0,
    read_bytes    INTEGER NOT NULL DEFAULT 0,
    incremental   INTEGER NOT NULL DEFAULT 0,
    seconds       REAL NOT NULL DEFAULT 0,
    errors_json   TEXT NOT NULL DEFAULT '[]',
    base_run_id   INTEGER NOT NULL DEFAULT 0,
    resumed_files INTEGER NOT NULL DEFAULT 0,
    removed_files INTEGER NOT NULL DEFAULT 0,
    error_count   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS verify_files (
    verify_run_id INTEGER NOT NULL REFERENCES verify_runs(id),
    side          TEXT NOT NULL,                     -- 'a' / 'b'
    key           TEXT NOT NULL,
    display       TEXT NOT NULL,
    size          INTEGER NOT NULL,
    mtime_ns      INTEGER NOT NULL,
    sha256        TEXT NOT NULL DEFAULT '',          -- 空 = 还没算完
    error         TEXT NOT NULL DEFAULT '',
    read_in_task  INTEGER NOT NULL DEFAULT 0,         -- 1 = 本任务实际读过或从同任务续跑
    PRIMARY KEY (verify_run_id, side, key)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS verify_issues (
    run_id INTEGER NOT NULL REFERENCES verify_runs(id) ON DELETE CASCADE,
    key TEXT NOT NULL, path TEXT NOT NULL, category TEXT NOT NULL,
    PRIMARY KEY (run_id, key)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS verify_references (
    pair_id INTEGER NOT NULL REFERENCES pairs(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    accepted_run_id INTEGER NOT NULL,
    PRIMARY KEY (pair_id, key)
) WITHOUT ROWID;
"""


def ensure_schema(store: PairStore) -> None:
    """建表 + 旧库补列（可重复执行）。"""
    with store.connect() as conn:
        conn.executescript(_VERIFY_SCHEMA)
        # 历史确认参照独立保存，增量模式仍使用最近完成任务作为复用参照。
        store._ensure_column(conn, "pairs", "history_reference_ready", "INTEGER NOT NULL DEFAULT 0")
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(verify_runs)")}
        if "incremental" not in columns:
            conn.execute(
                "ALTER TABLE verify_runs ADD COLUMN incremental INTEGER NOT NULL DEFAULT 0"
            )
        for name in ("base_run_id", "resumed_files", "removed_files", "error_count", "issues_saved"):
            if name not in columns:
                conn.execute(f"ALTER TABLE verify_runs ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
        if "history_run_id" not in columns:
            conn.execute("ALTER TABLE verify_runs ADD COLUMN history_run_id INTEGER NOT NULL DEFAULT 0")
        if "scope_json" not in columns:
            conn.execute("ALTER TABLE verify_runs ADD COLUMN scope_json TEXT NOT NULL DEFAULT '{}'")
        file_columns = {row["name"] for row in conn.execute("PRAGMA table_info(verify_files)")}
        if "read_in_task" not in file_columns:
            # 旧记录未区分继承和实读，不能冒充本次任务已经实际读取过的文件。
            conn.execute("ALTER TABLE verify_files ADD COLUMN read_in_task INTEGER NOT NULL DEFAULT 0")
        for name in ("previous_sha256", "history_state"):
            if name not in file_columns:
                conn.execute(f"ALTER TABLE verify_files ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
        # 兼容旧版把“读取有异常但流程结束”也存成 finished 的记录。
        for row in conn.execute("SELECT id, errors_json FROM verify_runs WHERE status='finished' AND error_count=0 AND errors_json<>'[]'").fetchall():
            try:
                count = len(json.loads(row["errors_json"]))
            except (ValueError, TypeError):
                count = 1
            if count:
                conn.execute("UPDATE verify_runs SET status='incomplete', error_count=? WHERE id=?", (count, row["id"]))
    store.ensure_soft_delete()


def _ensure_references(conn: sqlite3.Connection, pair_id: int) -> None:
    """旧盘对一次性采用每个路径最早的两侧一致指纹，不改写已有运行记录。"""
    ready = conn.execute("SELECT history_reference_ready FROM pairs WHERE id=?", (pair_id,)).fetchone()
    if ready is None:
        raise PairError("冷备对已不存在。")
    if ready["history_reference_ready"]:
        return
    # 按任务先后插入，主键冲突时保留首次一致版本；修复后首次一致的路径也能纳入。
    conn.execute(
        "INSERT OR IGNORE INTO verify_references(pair_id, key, sha256, accepted_run_id)"
        " SELECT vr.pair_id, a.key, a.sha256, vr.id FROM verify_runs vr"
        " JOIN verify_files a ON a.verify_run_id=vr.id AND a.side='a'"
        " JOIN verify_files b ON b.verify_run_id=vr.id AND b.side='b' AND b.key=a.key"
        " WHERE vr.pair_id=? AND vr.status='finished' AND vr.error_count=0"
        " AND a.error='' AND b.error='' AND length(a.sha256)=64 AND a.sha256=b.sha256 AND a.size=b.size"
        " ORDER BY vr.id", (pair_id,),
    )
    conn.execute("UPDATE pairs SET history_reference_ready=1 WHERE id=?", (pair_id,))


def pending_history_changes(store: PairStore, pair_id: int, run_id: int) -> list[dict[str, Any]]:
    """仅提供所选完整结果里仍未确认、且两侧一致的历史变化文件。"""
    ensure_schema(store)
    with store.connect() as conn:
        _ensure_references(conn, pair_id)
        rows = conn.execute(
            "SELECT a.key, a.display, a.sha256 FROM verify_runs vr"
            " JOIN verify_files a ON a.verify_run_id=vr.id AND a.side='a'"
            " JOIN verify_files b ON b.verify_run_id=vr.id AND b.side='b' AND b.key=a.key"
            " JOIN verify_references ref ON ref.pair_id=vr.pair_id AND ref.key=a.key"
            " WHERE vr.id=? AND vr.pair_id=? AND vr.status='finished' AND vr.error_count=0"
            " AND a.error='' AND b.error='' AND length(a.sha256)=64 AND a.sha256=b.sha256"
            " AND a.size=b.size AND ref.sha256<>a.sha256"
            " AND (a.history_state='changed' OR b.history_state='changed') ORDER BY a.key",
            (run_id, pair_id),
        ).fetchall()
    return [dict(row) for row in rows]


def accept_history_changes(store: PairStore, pair_id: int, run_id: int, keys: list[str]) -> int:
    """只确认用户逐项勾选的已保存版本；原结果及历史问题清单保持原样。"""
    ensure_schema(store)
    selected = set(keys)
    if not selected:
        raise PairError("请先勾选已经核实的文件。")
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        latest = conn.execute(
            "SELECT id FROM verify_runs WHERE pair_id=? AND status='finished' AND error_count=0"
            " ORDER BY finished DESC, id DESC LIMIT 1", (pair_id,),
        ).fetchone()
        if latest is None or latest["id"] != run_id:
            raise PairError("内容校验记录已更新，请刷新后确认最新结果。")
        # 在同一事务重新核对可确认集合，不能接受已失效或两侧不同的文件。
        rows = conn.execute(
            "SELECT a.key, a.sha256 FROM verify_files a"
            " JOIN verify_files b ON b.verify_run_id=a.verify_run_id AND b.side='b' AND b.key=a.key"
            " JOIN verify_references ref ON ref.pair_id=? AND ref.key=a.key"
            " WHERE a.verify_run_id=? AND a.side='a' AND a.error='' AND b.error=''"
            " AND length(a.sha256)=64 AND a.sha256=b.sha256 AND a.size=b.size"
            " AND ref.sha256<>a.sha256 AND (a.history_state='changed' OR b.history_state='changed')",
            (pair_id, run_id),
        )
        available = {row["key"]: row["sha256"] for row in rows if row["key"] in selected}
        if selected != available.keys():
            raise PairError("所选文件的确认状态已变化，请重新打开确认窗口。")
        conn.executemany(
            "UPDATE verify_references SET sha256=?, accepted_run_id=? WHERE pair_id=? AND key=?",
            ((sha, run_id, pair_id, key) for key, sha in available.items()),
        )
    return len(available)


# --------------------------------------------------------------------------- #
# 哈希
# --------------------------------------------------------------------------- #

def _hash_file(
    path: str, expected_size: int | None = None, expected_mtime: int | None = None,
    control: Control | None = None,
) -> tuple[str, str]:
    """返回 (sha256, error)。error 非空表示读取失败。"""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            before = os.fstat(f.fileno())
            if expected_size is not None and (before.st_size != expected_size or before.st_mtime_ns != expected_mtime):
                return "", "文件在扫描后发生变化，请重新校验。"
            while True:
                # 大文件也按读块响应暂停；未完成的文件不写入有效指纹，续跑时重读。
                if control:
                    control.check()
                chunk = f.read(_READ_BLOCK)
                if not chunk:
                    break
                h.update(chunk)
            after = os.fstat(f.fileno())
            current = os.stat(path)
            if (after.st_size, after.st_mtime_ns, current.st_ino) != (before.st_size, before.st_mtime_ns, before.st_ino):
                return "", "文件在读取期间发生变化，请重新校验。"
            if (current.st_size, current.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                return "", "文件在读取期间被替换或修改，请重新校验。"
        return h.hexdigest(), ""
    except OSError as exc:
        return "", exc.strerror or str(exc)


def _walk(root: str, control: Control | None = None) -> tuple[list[tuple[str, str, int, int]], list[str]]:
    """扫描目录文件（只读元数据）。返回 [(key, display, size, mtime_ns)], skipped。"""
    root_path = os.path.abspath(root)
    if not os.path.isdir(root_path):
        raise PairError(f"无法访问：{root_path}")
    mount = volume_identity(root_path)["mount"]
    if is_excluded_directory(root_path, os.stat(root_path, follow_symlinks=False), mount):
        raise PairError("所选根目录属于系统排除范围，请选择普通数据目录。")
    entries: list[tuple[str, str, int, int]] = []
    skipped: list[str] = []
    stack = [root_path]
    while stack:
        if control:
            control.check()
        folder = stack.pop()
        try:
            it = os.scandir(folder)
        except OSError as exc:
            skipped.append(f"{folder}\t{exc.strerror or exc}")
            continue
        with it:
            try:
                for entry in it:
                    if control:
                        control.check()
                    try:
                        stat = entry.stat(follow_symlinks=False)
                        if entry.is_symlink() or getattr(stat, "st_reparse_tag", 0) in (0xA0000003, 0xA000000C):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if is_excluded_directory(entry.path, stat, mount):
                                continue
                            stack.append(entry.path)
                            continue
                    except OSError as exc:
                        skipped.append(f"{entry.path}\t{exc.strerror or exc}")
                        continue
                    rel = os.path.relpath(entry.path, root_path).replace("\\", "/")
                    entries.append((rel.lower(), rel, stat.st_size, stat.st_mtime_ns))
            except OSError as exc:
                skipped.append(f"{folder}\t{exc.strerror or exc}")
    return entries, skipped


# --------------------------------------------------------------------------- #
# 校验主流程（UI 子线程调用）
# --------------------------------------------------------------------------- #

def verify_pair(
    store: PairStore, pair: Pair, control: Control,
    progress: ProgressFn | None = None, incremental: bool = False,
    *, resume: bool = True,
) -> VerifyResult:
    """两侧扫描、读取、历史比对和结束复查；异常任务不成为成功参照。"""
    ensure_schema(store)
    send_progress = progress or (lambda _info: None)
    last_phase, last_log = "", 0.0

    def tell(info: dict[str, Any]) -> None:
        """阶段变化及每分钟记录一次进展，定位停在读盘还是数据库处理。"""
        nonlocal last_phase, last_log
        phase = info.get("phase", "")
        now = time.monotonic()
        if phase != last_phase or now - last_log >= 60:
            get_logger().info("校验进展 pair=%s %s", pair.id, info)
            last_phase, last_log = phase, now
        send_progress(info)
    started = time.perf_counter()
    result = VerifyResult(incremental=incremental)
    conn = store.connect()
    run_id = 0
    stats: dict[str, dict[str, Any]] = {}
    try:
        _ensure_references(conn, pair.id)
        latest = conn.execute(
            "SELECT id FROM verify_runs WHERE pair_id=? AND status='finished' AND error_count=0"
            " ORDER BY finished DESC, id DESC LIMIT 1", (pair.id,),
        ).fetchone()
        latest_id = int(latest["id"]) if latest else 0
        if incremental and not latest_id:
            raise PairError("还没有完整完成的内容记录，请先运行完整内容校验。")
        result.base_run_id = latest_id if incremental else 0
        result.history_run_id = latest_id
        result.scope["history_reference"] = "confirmed"
        if not resume:
            # 明确选择从头校验后，旧断点保留在历史里，但不再自动复用。
            conn.execute("UPDATE verify_runs SET status='abandoned' WHERE pair_id=?"
                         " AND incremental=? AND status IN ('running','paused','interrupted','incomplete')",
                         (pair.id, int(incremental)))
        cur = conn.execute(
            "INSERT INTO verify_runs(pair_id, started, incremental, base_run_id, history_run_id) VALUES(?,?,?,?,?)",
            (pair.id, time.strftime("%Y-%m-%d %H:%M:%S"), int(incremental), result.base_run_id, latest_id),
        )
        run_id = int(cur.lastrowid or 0)
        conn.commit()
        get_logger().info("内容校验开始 pair=%s run=%s incremental=%s resume=%s A=%s B=%s",
                          pair.id, run_id, incremental, resume, pair.path_a, pair.path_b)
        with IOClient(control, tell) as reader:
            reader.check_identity(pair)
            scanned = {}
            for side, root in (("a", pair.path_a), ("b", pair.path_b)):
                tell({"phase": "scan", "side": side})
                entries, skipped, scope = reader.scan(root, side)
                scanned[side] = entries
                stats[side] = {"files": len(entries), "bytes": sum(e[2] for e in entries), "skipped": skipped}
                result.scope[side] = scope
                result.errors.extend(f"{side.upper()}：{message}" for message in skipped)
            tell({"phase": "cache"})
            reuse = _load_reusable_hashes(conn, pair.id, incremental, result.base_run_id, latest_id, run_id, scanned)
            tell({"phase": "save"})
            # 开始读取前即保存两侧清单及有效断点，崩溃不会丢失尚未处理的另一侧旧进度。
            for side, entries in scanned.items():
                conn.executemany(
                    "INSERT INTO verify_files(verify_run_id, side, key, display, size, mtime_ns) VALUES(?,?,?,?,?,?)",
                    ((run_id, side, *entry) for entry in entries),
                )
                for key, _display, size, mtime in entries:
                    cached = reuse.hashes.get((side, key))
                    if (side, key) in reuse.resumed and cached and cached[1:] == (size, mtime):
                        conn.execute("UPDATE verify_files SET sha256=?, read_in_task=1"
                                     " WHERE verify_run_id=? AND side=? AND key=?",
                                     (cached[0], run_id, side, key))
            conn.commit()
            result.removed_files = reuse.removed_files if not result.errors else 0
            for side, root in (("a", pair.path_a), ("b", pair.path_b)):
                reader.check_identity(pair)
                _verify_side(conn, run_id, side, root, reuse, result, control, tell, scanned[side], reader, pair)
            # 长任务各文件读取时间不同，结束时复扫元数据，避免中途新增/改动被算作已确认。
            for side, root in (("a", pair.path_a), ("b", pair.path_b)):
                tell({"phase": "review", "side": side})
                current, skipped, scope = reader.scan(root, side)
                before = {e[0]: e[2:] for e in scanned[side]}
                after = {e[0]: e[2:] for e in current}
                changed = [key for key in before.keys() | after.keys() if before.get(key) != after.get(key)]
                if changed:
                    result.errors.append(f"{side.upper()} 侧校验期间有 {len(changed)} 个路径新增、删除或变化，需要复核。")
                    result.scope.setdefault("changed_paths", {})[side] = changed[:100]
                    # 已读取后又变化的指纹立即失效，下一次续跑必须重新读取。
                    conn.executemany("UPDATE verify_files SET sha256='', error='校验期间路径发生变化，需要复核'"
                                     " WHERE verify_run_id=? AND side=? AND key=?",
                                     ((run_id, side, key) for key in changed))
                    conn.commit()
                result.errors.extend(f"{side.upper()} 侧结束复查：{message}" for message in skipped)
            reader.check_identity(pair)
        control.check()
        tell({"phase": "history", "files": 0})
        _record_history(conn, run_id, result, control, tell)
        _record_missing(conn, run_id, result, control)
        _compare(conn, run_id, result, tell, control)
        result.seconds = time.perf_counter() - started
        _finish_run(conn, run_id, result, stats, status="incomplete" if result.errors else "finished")
        get_logger().info("内容校验结束 run=%s status=%s seconds=%.1f counts=%s errors=%s read=%s reused=%s",
                          run_id, "incomplete" if result.errors else "finished", result.seconds,
                          result.counts, len(result.errors), result.hashed_files, result.reused_files)
    except BaseException as exc:
        get_logger().log(20 if isinstance(exc, Paused) else 40,
                         "内容校验中断 pair=%s run=%s reason=%s", pair.id, run_id,
                         "用户暂停" if isinstance(exc, Paused) else str(exc),
                         exc_info=not isinstance(exc, Paused))
        if run_id:
            # 先保存已提交结果；正在读取或尚未入库的文件下次重读。
            result.seconds = time.perf_counter() - started
            if not isinstance(exc, Paused):
                result.errors.append(str(exc) or type(exc).__name__)
            _finish_run(conn, run_id, result, stats, status="paused" if isinstance(exc, Paused) else "interrupted")
        raise
    finally:
        conn.close()
    return result


def _load_reusable_hashes(
    conn: sqlite3.Connection, pair_id: int, incremental: bool, base_run_id: int,
    latest_id: int, run_id: int, scanned: dict[str, list[tuple[str, str, int, int]]],
) -> _ReusePlan:
    """只采用单一最近参照和同模式断点，禁止从任意旧记录捡回已经过期的哈希。"""
    plan = _ReusePlan()
    present = {(side, entry[0]) for side, entries in scanned.items() for entry in entries}
    if incremental:
        baseline = {
            (row["side"], row["key"]): row for row in conn.execute(
                "SELECT side, key, sha256, size, mtime_ns, error, history_state FROM verify_files WHERE verify_run_id=?",
                (base_run_id,),
            )
        }
        forced: set[str] = set()
        problems: set[str] = set()
        for (side, key), row in baseline.items():
            other = baseline.get(("b" if side == "a" else "a", key))
            if (other is None or row["error"] or other["error"] or len(row["sha256"]) != 64
                    or len(other["sha256"]) != 64 or row["size"] != other["size"]
                    or row["sha256"] != other["sha256"] or row["history_state"] == "changed"
                    or other["history_state"] == "changed"):
                problems.add(key)
            if (side, key) not in present:
                forced.add(key)
        forced.update(problems)
        for side, entries in scanned.items():
            for key, _display, size, mtime in entries:
                old = baseline.get((side, key))
                if old is None or old["size"] != size or old["mtime_ns"] != mtime:
                    forced.add(key)
        # 任一侧变化、新增或历史异常都禁用两侧的历史继承，即使复制保留了时间也会复查。
        for identity, row in baseline.items():
            if identity[1] not in forced and identity in present:
                plan.hashes[identity] = (row["sha256"], row["size"], row["mtime_ns"])
        plan.removed_files = sum(("a", key) not in present and ("b", key) not in present for key in problems)

    # 只恢复最近完成任务之后、同模式且同参照的未完成任务，完整校验不能继承增量任务。
    pending = conn.execute(
        "SELECT id FROM verify_runs WHERE pair_id=? AND status IN ('running','paused','interrupted','incomplete')"
        " AND incremental=? AND base_run_id=? AND id>? AND id<?"
        " AND EXISTS (SELECT 1 FROM verify_files vf WHERE vf.verify_run_id=verify_runs.id"
        " AND vf.read_in_task=1 AND vf.error='' AND length(vf.sha256)=64)"
        " ORDER BY id DESC LIMIT 1",
        (pair_id, int(incremental), base_run_id, latest_id, run_id),
    ).fetchone()
    if pending:
        for row in conn.execute(
            "SELECT side, key, sha256, size, mtime_ns FROM verify_files"
            " WHERE verify_run_id=? AND error='' AND length(sha256)=64 AND read_in_task=1", (pending["id"],),
        ):
            identity = (row["side"], row["key"])
            if identity in present:
                plan.hashes[identity] = (row["sha256"], row["size"], row["mtime_ns"])
                plan.resumed.add(identity)
    return plan


def _verify_side(
    conn: sqlite3.Connection, run_id: int, side: str, root: str,
    reuse: _ReusePlan, result: VerifyResult, control: Control,
    tell: ProgressFn, entries: list[tuple[str, str, int, int]], reader: IOClient, pair: Pair,
) -> None:
    """同侧顺序读取适合机械冷备盘；每个文件提交，异常时保留精确断点。"""
    total = sum(entry[2] for entry in entries)
    done = read_done = 0
    consecutive_errors = 0
    started = time.perf_counter()
    last_report = started
    read_total = sum(size for key, _display, size, mtime in entries
                     if not (reuse.hashes.get((side, key)) and reuse.hashes[(side, key)][1:] == (size, mtime)))
    read_processed = 0
    for index, (key, display, size, mtime) in enumerate(entries):
        control.check()
        cached = reuse.hashes.get((side, key))
        if cached and cached[1:] == (size, mtime):
            sha, error = cached[0], ""
            real_read = int((side, key) in reuse.resumed)
            result.reused_files += 1
            result.resumed_files += real_read
        else:
            # 长文件按读块发送进展，界面不必等整个文件读完才更新。
            def report(info: dict[str, Any]) -> None:
                nonlocal last_report
                if info.get("phase") == "io":
                    amount = info.get("read_bytes", 0)
                    elapsed = max(time.perf_counter() - started, 0.001)
                    rate = (read_done + amount) / elapsed
                    tell({"phase": "hash", "side": side, "path": display,
                          "bytes": done + amount, "total_bytes": total,
                          "rate": rate, "eta": max(0, read_total - read_processed - amount) / max(rate, 1),
                          "reused": result.reused_files})
                    last_report = time.perf_counter()
                else:
                    tell(info)
            previous_tell = reader.tell
            reader.tell = report
            try:
                sha, error, _code = reader.hash(os.path.join(root, display), size, mtime, side,
                                               root, getattr(pair, f"identity_{side}"))
                if error:
                    # 文件级错误允许继续；检查根目录与卷身份，把整盘异常提升为任务中断。
                    reader.check_identity(pair)
                    reader.call("available", root, side=side)
            finally:
                reader.tell = previous_tell
            real_read = 1
            result.hashed_files += 1
            if error:
                result.errors.append(f"{side.upper()}：{display}\t{error}")
                get_logger().warning("文件读取失败 run=%s side=%s path=%s error=%s", run_id, side, display, error)
            else:
                result.read_bytes += size
                read_done += size
            read_processed += size
        conn.execute("UPDATE verify_files SET sha256=?, error=?, read_in_task=?"
                     " WHERE verify_run_id=? AND side=? AND key=?",
                     (sha, error, real_read, run_id, side, key))
        conn.commit()
        consecutive_errors = consecutive_errors + 1 if error else 0
        if consecutive_errors >= 5:
            raise IOInterrupted(f"{side.upper()} 侧连续 5 个文件读取失败，已中断任务并保存进度。请检查连接或硬盘状态后再继续。")
        done += size
        now = time.perf_counter()
        if now - last_report < 0.5 and index < len(entries) - 1:
            continue
        last_report = now
        elapsed = max(time.perf_counter() - started, 0.001)
        rate = read_done / elapsed
        tell({"phase": "hash", "side": side, "path": display, "bytes": done,
              "total_bytes": total, "rate": rate,
              "eta": max(0, read_total - read_processed) / max(rate, 1), "reused": result.reused_files})


def _record_history(conn: sqlite3.Connection, run_id: int, result: VerifyResult, control: Control,
                    tell: ProgressFn | None = None) -> None:
    """比较同一侧的历史 SHA；只描述变化，不推断哪一份是正确版本。"""
    rows = conn.execute(
        "SELECT now.side, now.key, now.sha256, now.error, now.read_in_task,"
        " CASE WHEN old.error='' THEN old.sha256 ELSE '' END AS old_sha,"
        " CASE WHEN other.error='' THEN other.sha256 ELSE '' END AS other_sha, ref.sha256 AS reference_sha"
        " FROM verify_files now LEFT JOIN verify_files old"
        " ON old.verify_run_id=? AND old.side=now.side AND old.key=now.key"
        " LEFT JOIN verify_files other ON other.verify_run_id=old.verify_run_id"
        # 明确另一侧等值条件，命中 (run, side, key) 主键，避免每个文件都遍历整侧清单。
        " AND other.key=old.key AND other.side=CASE old.side WHEN 'a' THEN 'b' ELSE 'a' END"
        " LEFT JOIN verify_references ref ON ref.key=now.key"
        " AND ref.pair_id=(SELECT pair_id FROM verify_runs WHERE id=?)"
        " WHERE now.verify_run_id=?", (result.history_run_id, run_id, run_id),
    )
    last_report = time.monotonic()
    for index, row in enumerate(rows, 1):
        control.check()
        previous = row["reference_sha"] or row["old_sha"] or ""
        if row["error"] or not row["sha256"]:
            state = "unreadable"
        elif row["reference_sha"] and previous != row["sha256"]:
            # 不以最近一次结果覆盖已确认指纹；增量继承也不能消除尚未确认的变化。
            state = "changed"
        elif not row["read_in_task"]:
            state = "not_read"
        elif not previous:
            state = "new"
        elif previous == row["sha256"]:
            state = "unchanged"
        else:
            # 修复上次两侧不一致的文件仍展示历史变化，但不因此新增“待确认”问题。
            state = "changed" if previous == row["other_sha"] else "changed_after_difference"
        conn.execute("UPDATE verify_files SET previous_sha256=?, history_state=?"
                     " WHERE verify_run_id=? AND side=? AND key=?",
                     (previous, state, run_id, row["side"], row["key"]))
        if tell and time.monotonic() - last_report >= 0.5:
            tell({"phase": "history", "files": index})
            last_report = time.monotonic()
    conn.commit()


def _record_missing(conn: sqlite3.Connection, run_id: int, result: VerifyResult, control: Control) -> None:
    """保存本次共同缺失的历史路径；历史重放只读该快照，不使用未来的参照。"""
    result.scope["history_missing_checked"] = not bool(result.errors)
    if result.errors:
        # 权限、掉线或结束复查异常可能造成清单不全，不能据此认定文件已删除。
        return
    rows = conn.execute(
        "WITH known AS ("
        " SELECT ref.key, COALESCE(a.display, ref.key) AS path FROM verify_references ref"
        " LEFT JOIN verify_files a ON a.verify_run_id=ref.accepted_run_id AND a.side='a' AND a.key=ref.key"
        " WHERE ref.pair_id=(SELECT pair_id FROM verify_runs WHERE id=?)"
        " UNION ALL SELECT key, display FROM verify_files WHERE verify_run_id=?"
        " UNION ALL SELECT key, path FROM verify_issues WHERE run_id=? AND category='history_missing'"
        ") SELECT known.key, MIN(known.path) AS path FROM known"
        " WHERE NOT EXISTS (SELECT 1 FROM verify_files cur WHERE cur.verify_run_id=? AND cur.side='a' AND cur.key=known.key)"
        " AND NOT EXISTS (SELECT 1 FROM verify_files cur WHERE cur.verify_run_id=? AND cur.side='b' AND cur.key=known.key)"
        " GROUP BY known.key",
        (run_id, result.history_run_id, result.history_run_id, run_id, run_id),
    )
    for row in rows:
        control.check()
        # 上次只有一侧存在或两侧不同的路径同样保留，移除不等于内容修复。
        conn.execute("INSERT INTO verify_issues(run_id, key, path, category) VALUES(?,?,?,?)",
                     (run_id, row["key"], row["path"], CAT_HISTORY_MISSING))
    conn.commit()


def _compare(
    conn: sqlite3.Connection,
    run_id: int,
    result: VerifyResult,
    tell: ProgressFn,
    control: Control | None = None,
) -> None:
    """两侧 verify_files 按 key 流式归并比对，差异写 diffs 型结果。"""
    tell({"phase": "compare", "side": "", "files": 0, "reused": result.reused_files,
          "bytes": 0, "total_bytes": 0, "rate": 0.0, "eta": 0.0})
    ca = conn.execute(
        "SELECT key, display, size, mtime_ns, sha256, error, history_state FROM verify_files"
        " WHERE verify_run_id=? AND side='a' ORDER BY key",
        (run_id,),
    )
    cb = conn.execute(
        "SELECT key, display, size, mtime_ns, sha256, error, history_state FROM verify_files"
        " WHERE verify_run_id=? AND side='b' ORDER BY key",
        (run_id,),
    )
    fa = ca.fetchone()
    fb = cb.fetchone()
    while fa is not None or fb is not None:
        if control:
            control.check()
        if fa is None:
            choice = 1
        elif fb is None:
            choice = -1
        else:
            choice = (fa["key"] > fb["key"]) - (fa["key"] < fb["key"])
        if choice < 0:
            result.counts[CAT_ONLY_A] += 1
            result.rows.append({
                "category": CAT_ONLY_A, "path": fa["display"],
                "size_a": fa["size"], "size_b": -1,
                "sha_a": fa["sha256"][:12], "sha_b": "",
            })
            fa = ca.fetchone()
        elif choice > 0:
            result.counts[CAT_ONLY_B] += 1
            result.rows.append({
                "category": CAT_ONLY_B, "path": fb["display"],
                "size_a": -1, "size_b": fb["size"],
                "sha_a": "", "sha_b": fb["sha256"][:12],
            })
            fb = cb.fetchone()
        else:
            # 修改时间不参与判断（拷贝时间本来就会不同），文件是否同一份看大小 + 哈希
            if fa["error"] or fb["error"] or not fa["sha256"] or not fb["sha256"]:
                # 两侧都存在但没有有效指纹时，不能把空指纹误判为内容一致。
                result.counts[CAT_UNREADABLE] += 1
                result.rows.append({
                    "category": CAT_UNREADABLE, "path": fa["display"],
                    "size_a": fa["size"], "size_b": fb["size"],
                    "sha_a": fa["sha256"][:12], "sha_b": fb["sha256"][:12],
                })
            elif fa["size"] != fb["size"]:
                result.counts[CAT_SIZE] += 1
                result.rows.append({
                    "category": CAT_SIZE, "path": fa["display"],
                    "size_a": fa["size"], "size_b": fb["size"],
                    "sha_a": "", "sha_b": "",
                })
            elif fa["sha256"] and fb["sha256"] and fa["sha256"] != fb["sha256"]:
                result.counts[CAT_CONTENT] += 1
                result.rows.append({
                    "category": CAT_CONTENT, "path": fa["display"],
                    "size_a": fa["size"], "size_b": fb["size"],
                    "sha_a": fa["sha256"][:12], "sha_b": fb["sha256"][:12],
                })
            elif "changed" in (fa["history_state"], fb["history_state"]):
                # 两侧现在相同，但与历史不同仍需用户确认，不能被“当前一致”掩盖。
                result.counts["history_changed"] = result.counts.get("history_changed", 0) + 1
                result.rows.append({"category": "history_changed", "path": fa["display"],
                                    "size_a": fa["size"], "size_b": fb["size"]})
            else:
                result.counts["same"] += 1
            fa = ca.fetchone()
            fb = cb.fetchone()

    # 这些路径不在当前任一侧清单中，需从本次已保存的问题快照单独补入。
    for row in conn.execute("SELECT path FROM verify_issues WHERE run_id=? AND category=?",
                            (run_id, CAT_HISTORY_MISSING)):
        if control:
            control.check()
        result.counts[CAT_HISTORY_MISSING] = result.counts.get(CAT_HISTORY_MISSING, 0) + 1
        result.rows.append({"category": CAT_HISTORY_MISSING, "path": row["path"],
                            "size_a": -1, "size_b": -1, "sha_a": "", "sha_b": ""})


def _finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    result: VerifyResult,
    stats: dict[str, dict[str, Any]],
    status: str,
) -> None:
    if status in ("finished", "incomplete"):
        # 比对已得出问题清单，随运行结果一起提交，历史页可直接读取。
        from .history_details import save_issues
        save_issues(conn, "verify", run_id, result.rows)
    if status == "finished":
        # 新路径首次两侧一致时建立参照；已有参照只能由用户明确确认后更新。
        conn.execute(
            "INSERT OR IGNORE INTO verify_references(pair_id, key, sha256, accepted_run_id)"
            " SELECT vr.pair_id, a.key, a.sha256, vr.id FROM verify_runs vr"
            " JOIN verify_files a ON a.verify_run_id=vr.id AND a.side='a'"
            " JOIN verify_files b ON b.verify_run_id=vr.id AND b.side='b' AND b.key=a.key"
            " WHERE vr.id=? AND a.error='' AND b.error='' AND length(a.sha256)=64"
            " AND a.sha256=b.sha256 AND a.size=b.size", (run_id,),
        )
    for message in result.errors:
        get_logger().warning("校验异常详情 run=%s status=%s %s", run_id, status, message)
    conn.execute(
        "UPDATE verify_runs SET status=?, finished=?, counts_json=?,"
        " reused_files=?, hashed_files=?, read_bytes=?, incremental=?, seconds=?, errors_json=?,"
        " base_run_id=?, resumed_files=?, removed_files=?, error_count=?, history_run_id=?, scope_json=?"
        " WHERE id=?",
        (
            status,
            # 使用实际完成时间和微秒精度，与结构比对统一判断哪一次结果更新。
            datetime.now().isoformat(sep=" ", timespec="microseconds"),
            json.dumps(result.counts),
            result.reused_files, result.hashed_files, result.read_bytes,
            1 if result.incremental else 0,
            result.seconds,
            # 截断每条详情而非截断 JSON 文本，确保历史记录始终能解析。
            json.dumps([message[:1000] for message in result.errors[:100]], ensure_ascii=False),
            result.base_run_id, result.resumed_files, result.removed_files, len(result.errors),
            result.history_run_id, json.dumps(result.scope, ensure_ascii=False), run_id,
        ),
    )
    conn.commit()


def last_verify(store: PairStore, pair_id: int, *, successful_only: bool = False) -> dict[str, Any] | None:
    ensure_schema(store)   # 旧库可能还没有 incremental 列
    with store.connect() as conn:
        condition = "status='finished' AND error_count=0" if successful_only else "status IN ('finished','incomplete')"
        row = conn.execute(
            "SELECT * FROM verify_runs WHERE pair_id=? AND " + condition +
            " ORDER BY finished DESC, id DESC LIMIT 1",
            (int(pair_id),),
        ).fetchone()
        full = conn.execute(
            "SELECT finished FROM verify_runs WHERE pair_id=? AND status='finished' AND error_count=0 AND incremental=0"
            " ORDER BY finished DESC, id DESC LIMIT 1", (int(pair_id),),
        ).fetchone()
        reference = conn.execute(
            "SELECT finished FROM verify_runs WHERE id=?", (row["base_run_id"],),
        ).fetchone() if row and row["base_run_id"] else None
        history = conn.execute("SELECT finished FROM verify_runs WHERE id=?", (row["history_run_id"],)).fetchone() if row else None
    if row is None:
        return None
    try:
        counts = json.loads(row["counts_json"])
    except ValueError:
        counts = {}
    try:
        errors = json.loads(row["errors_json"])
    except ValueError:
        errors = ["旧记录的错误详情不完整，请重新核实。"]
    return {
        "verify_run_id": row["id"],
        "timestamp": row["finished"],
        "counts": counts,
        "reused_files": row["reused_files"],
        "hashed_files": row["hashed_files"],
        "read_bytes": row["read_bytes"],
        "incremental": bool(row["incremental"]),
        "base_run_id": row["base_run_id"],
        "resumed_files": row["resumed_files"],
        "removed_files": row["removed_files"],
        "error_count": row["error_count"] or len(errors),
        "status": row["status"],
        "scope": json.loads(row["scope_json"]),
        "history_run_id": row["history_run_id"],
        "history_timestamp": history["finished"] if history else "",
        "errors": errors,
        "reference_timestamp": reference["finished"] if reference else "",
        "last_full_timestamp": full["finished"] if full else "",
        "seconds": row["seconds"],
    }


def recent_runs(store: PairStore, pair_id: int, limit: int = 2) -> list[dict[str, Any]]:
    """最近几次完成的内容校验（新→旧），用于"与上次对比"。"""
    ensure_schema(store)
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT id, started, finished FROM verify_runs"
            " WHERE pair_id=? AND status='finished' ORDER BY finished DESC, id DESC LIMIT ?",
            (int(pair_id), int(limit)),
        ).fetchall()
    return [
        {"run_id": r["id"], "timestamp": r["finished"] or r["started"]} for r in rows
    ]


def pending_run(store: PairStore, pair_id: int, incremental: bool) -> dict[str, Any] | None:
    """提供可恢复任务及实际保存文件数，崩溃遗留 running 也属于未完成任务。"""
    ensure_schema(store)
    with store.connect() as conn:
        row = conn.execute(
            "SELECT vr.*, (SELECT COUNT(*) FROM verify_files vf WHERE vf.verify_run_id=vr.id"
            " AND vf.read_in_task=1 AND vf.error='' AND length(vf.sha256)=64) AS saved_files"
            " FROM verify_runs vr WHERE pair_id=? AND incremental=?"
            " AND status IN ('running','paused','interrupted','incomplete')"
            " AND id>COALESCE((SELECT MAX(id) FROM verify_runs WHERE pair_id=? AND status='finished'),0)"
            " ORDER BY id DESC LIMIT 1", (pair_id, int(incremental), pair_id),
        ).fetchone()
    return dict(row) if row else None


def scope_text(scope: dict[str, Any]) -> str:
    """主动排除与异常分开说明；空目录不参与文件校验。"""
    parts = ["范围：普通文件；不单独比较空文件夹，不跟随符号链接或目录联接；跳过系统目录。"]
    if scope.get("history_reference") == "confirmed":
        parts.append("历史内容变化与已确认指纹比较，未经逐项确认不会因再次校验自动消失；增量复用仍参照最近完成记录。")
    if scope.get("history_missing_checked") is False:
        parts.append("本次存在异常，未判定历史文件是否从两侧共同丢失；请排除异常后重新校验。")
    elif scope.get("history_missing_checked"):
        parts.append("历史文件两侧缺失会持续保留提示，恢复文件后重新校验；移除或改名不等于内容修复。")
    for side in ("a", "b"):
        if side not in scope:
            parts.append(f"{side.upper()}：该历史记录未保存排除项统计。")
            continue
        info = scope.get(side, {})
        if info.get("exclude_rule") == "volume-root-system-v1":
            parts.append(f"{side.upper()}：仅排除卷根的已知系统目录，普通同名子目录参与检查。")
        parts.append(f"{side.upper()}：排除系统目录 {info.get('system_dirs', 0)} 个、链接 {info.get('links', 0)} 个、空目录 {info.get('empty_dirs', 0)} 个")
        if info.get("examples"):
            parts.append("排除示例：" + "、".join(info["examples"]))
        changed = scope.get("changed_paths", {}).get(side, [])
        if changed:
            parts.append("校验期间变化的路径（最多展示 100 条）：\n" + "\n".join(changed))
    return "\n".join(parts)


def run_rows(store: PairStore, run_id: int, *, control: Control | None = None) -> list[dict[str, Any]]:
    """事后重算某次内容校验的差异明细（历史报告用）。只读数据库，不碰磁盘。"""
    result = VerifyResult()
    with store.connect() as conn:
        _compare(conn, int(run_id), result, lambda _info: None, control)
    return result.rows


def all_runs(store: PairStore, limit: int = 200) -> list[dict[str, Any]]:
    """全部盘对内容校验记录，按时间倒序（含各次统计）。"""
    ensure_schema(store)
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT vr.*, p.name AS pair_name, base.finished AS reference_timestamp,"
            # 已有最终统计时直接使用，未完成或缺少统计的旧记录从明细补算。
            " CASE WHEN vr.status='finished' AND vr.hashed_files + vr.reused_files > 0 THEN 0 ELSE"
            " (SELECT COUNT(*) FROM verify_files vf WHERE vf.verify_run_id=vr.id"
            " AND vf.read_in_task=1 AND vf.error='' AND length(vf.sha256)=64) END AS saved_files FROM verify_runs vr"
            " JOIN pairs p ON p.id = vr.pair_id"
            " LEFT JOIN verify_runs base ON base.id = vr.base_run_id"
            " WHERE p.deleted_at='' ORDER BY vr.id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    out = []
    for row in rows:
        try:
            counts = json.loads(row["counts_json"])
        except ValueError:
            counts = {}
        try:
            error_count = row["error_count"] or len(json.loads(row["errors_json"]))
        except ValueError:
            error_count = max(row["error_count"], 1)
        out.append({
            "source": "pair",
            "run_id": row["id"],
            "pair_id": row["pair_id"],
            "title": row["pair_name"],
            "status": row["status"],
            "kind": "incremental" if row["incremental"] else "full",
            "started": row["started"],
            "finished": row["finished"],
            "counts": counts,
            "files": max(row["hashed_files"] + row["reused_files"], row["saved_files"]),
            "seconds": row["seconds"],
            "base_run_id": row["base_run_id"],
            "reused_files": row["reused_files"],
            "hashed_files": row["hashed_files"],
            "resumed_files": row["resumed_files"],
            "removed_files": row["removed_files"],
            "error_count": error_count,
            "scope": json.loads(row["scope_json"]),
            "errors": json.loads(row["errors_json"]),
            "reference_timestamp": row["reference_timestamp"] or "",
        })
    return out
