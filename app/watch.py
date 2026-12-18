"""单盘自检（P3）：一块盘（或某个目录）与它自己的历史基线比对。

为什么需要它（docs/冷备对功能评估.md 的"第三票"）：
盘对校验要求 A、B 两块盘同时在线，而且 A、B 内容不同时无法判断坏的是哪一块。
单盘自检解决这两个问题——
- 只带一块盘回家插上就能复检，不需要另一块盘；
- 跟自己的过去比，能确定"是这块盘在退化"。

核心判定：**内容损坏（corrupt）**
文件大小和修改时间都没变，但 SHA-256 变了。文件系统完全不知道这件事发生过，
只有逐字节读出来重算才能发现——这就是你说的"照片下半部分变成纯色"。
这是本工具存在的理由，所以它单独成一类，用最高等级告警。

基线为什么不滚动更新：
每次复检的结果如果自动成为下次的基线，坏文件就只会被报一次，
从第二次起基线里已经存着坏哈希，"问题"被静默吞掉。
所以基线一旦建立就固定（watch_targets.baseline_run_id），
只有用户显式点【重建基线】才更新。

存储：与冷备对共用 data/fileindex/index.db（同一个文件，备份一次就够）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .pairing import PairError, PairStore
from .verify import Control, Paused
from .file_io import IOClient, IOInterrupted

ProgressFn = Callable[[dict[str, Any]], None]

# 复检结果类别
CAT_SAME = "same"
CAT_NEW = "new"
CAT_MISSING = "missing"
CAT_MODIFIED = "modified"
CAT_CORRUPT = "corrupt"
CAT_UNREADABLE = "unreadable"

CATEGORY_TEXT = {
    CAT_NEW: "新增",
    CAT_MISSING: "丢失",
    CAT_MODIFIED: "已修改",
    CAT_CORRUPT: "内容损坏",
    CAT_UNREADABLE: "无法读取",
}


def _read_errors(raw: str) -> list[str]:
    """兼容旧版截断过的错误 JSON，保留原文，避免历史异常拖垮页面。"""
    try:
        value = json.loads(raw or "[]")
    except ValueError:
        return [raw]
    return value if isinstance(value, list) else [str(value)]

# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #

@dataclass
class WatchTarget:
    id: int
    name: str
    path: str
    created: str
    baseline_run_id: int | None = None
    # 卷身份独立于基线保存，重建基线也不能把其他盘绑定到原目标。
    identity: dict[str, Any] = field(default_factory=dict)


@dataclass
class WatchResult:
    counts: dict[str, int] = field(default_factory=lambda: {
        CAT_SAME: 0, CAT_NEW: 0, CAT_MISSING: 0, CAT_MODIFIED: 0,
        CAT_CORRUPT: 0, CAT_UNREADABLE: 0,
    })
    rows: list[dict[str, Any]] = field(default_factory=list)   # 只含差异项
    baseline_created: bool = False   # 本次运行是否同时建立了基线
    files: int = 0
    bytes: int = 0
    hashed_files: int = 0
    reused_files: int = 0
    read_bytes: int = 0
    errors: list[str] = field(default_factory=list)
    seconds: float = 0.0
    # 检查范围与中途变动独立保存，异常结果不能成为新基线。
    scope: dict[str, Any] = field(default_factory=dict)

    @property
    def is_clean(self) -> bool:
        """没有丢失、没有内容损坏、没有读不出来的文件。新增/已修改属于正常使用痕迹。"""
        return (
            not self.errors
            and self.counts[CAT_MISSING] == 0
            and self.counts[CAT_CORRUPT] == 0
            and self.counts[CAT_UNREADABLE] == 0
        )

    @property
    def has_corruption(self) -> bool:
        return self.counts[CAT_CORRUPT] > 0


# --------------------------------------------------------------------------- #
# 表结构
# --------------------------------------------------------------------------- #

_SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_targets (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    path            TEXT NOT NULL,
    created         TEXT NOT NULL,
    baseline_run_id INTEGER,
    deleted_at      TEXT NOT NULL DEFAULT ''   -- 非空 = 已移入回收站（软删除）
);
CREATE TABLE IF NOT EXISTS watch_runs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id        INTEGER NOT NULL REFERENCES watch_targets(id),
    kind             TEXT NOT NULL DEFAULT 'check',   -- baseline / check
    status           TEXT NOT NULL DEFAULT 'running', -- running / paused / finished
    started          TEXT NOT NULL,
    finished         TEXT NOT NULL DEFAULT '',
    baseline_run_id  INTEGER NOT NULL DEFAULT 0,
    files            INTEGER NOT NULL DEFAULT 0,
    bytes            INTEGER NOT NULL DEFAULT 0,
    counts_json      TEXT NOT NULL DEFAULT '{}',
    reused_files     INTEGER NOT NULL DEFAULT 0,
    hashed_files     INTEGER NOT NULL DEFAULT 0,
    read_bytes       INTEGER NOT NULL DEFAULT 0,
    seconds          REAL NOT NULL DEFAULT 0,
    errors_json      TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_watch_runs_target ON watch_runs(target_id, id);
CREATE TABLE IF NOT EXISTS watch_files (
    run_id   INTEGER NOT NULL REFERENCES watch_runs(id),
    key      TEXT NOT NULL,
    display  TEXT NOT NULL,
    size     INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    sha256   TEXT NOT NULL DEFAULT '',
    error    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, key)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS watch_issues (
    run_id INTEGER NOT NULL REFERENCES watch_runs(id) ON DELETE CASCADE,
    key TEXT NOT NULL, path TEXT NOT NULL, category TEXT NOT NULL,
    PRIMARY KEY (run_id, key)
) WITHOUT ROWID;
"""


def ensure_schema(store: PairStore) -> None:
    with store.connect() as conn:
        conn.executescript(_SCHEMA)
    # 老库/新库统一补上软删除列（回收站功能依赖）
    store.ensure_soft_delete()
    with store.connect() as conn:
        store._ensure_column(conn, "watch_runs", "scope_json", "TEXT NOT NULL DEFAULT '{}'")
        store._ensure_column(conn, "watch_runs", "issues_saved", "INTEGER NOT NULL DEFAULT 0")
        # 旧版可能已缓存续跑前的过期问题，升级后首次查看时从该次清单重新生成。
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(watch_runs)")}
        if "issues_replace_version" not in columns:
            store._ensure_column(conn, "watch_runs", "issues_replace_version", "INTEGER NOT NULL DEFAULT 1")
            conn.execute("UPDATE watch_runs SET issues_saved=0")
        # 兼容旧版：有读取或扫描错误的已完成记录不能再充当有效基线。
        conn.execute("UPDATE watch_runs SET status='incomplete' WHERE status='finished'"
                     " AND errors_json NOT IN ('[]', '')")
        conn.execute("UPDATE watch_targets SET baseline_run_id=NULL WHERE baseline_run_id IN"
                     " (SELECT id FROM watch_runs WHERE status='incomplete')")
    # 旧表的全局路径唯一约束会阻止新建与回收站同路径的独立目标。
    # 重建目标表时保留 ID、基线和自增序号，历史表仍通过原 ID 关联。
    conn = store.connect()
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            indexes = conn.execute("PRAGMA index_list(watch_targets)").fetchall()
            if any(index["origin"] == "u" for index in indexes):
                sequence = conn.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name='watch_targets'"
                ).fetchone()
                conn.execute(
                    "CREATE TABLE watch_targets_new ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,"
                    "path TEXT NOT NULL, created TEXT NOT NULL, baseline_run_id INTEGER,"
                    "deleted_at TEXT NOT NULL DEFAULT '')"
                )
                conn.execute(
                    "INSERT INTO watch_targets_new"
                    " (id, name, path, created, baseline_run_id, deleted_at)"
                    " SELECT id, name, path, created, baseline_run_id, deleted_at"
                    " FROM watch_targets"
                )
                conn.execute("DROP TABLE watch_targets")
                conn.execute("ALTER TABLE watch_targets_new RENAME TO watch_targets")
                if sequence:
                    conn.execute(
                        "UPDATE sqlite_sequence SET seq=MAX(seq, ?) WHERE name='watch_targets'",
                        (sequence["seq"],),
                    )
            # 仅未删除目标限制路径重复，回收站可以保留同路径的多次删除记录。
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_watch_targets_active_path"
                " ON watch_targets(path COLLATE NOCASE) WHERE deleted_at=''"
            )
    finally:
        conn.close()

    # 放在旧目标表重建之后补列，避免旧库迁移时丢失新字段。
    with store.connect() as conn:
        store._ensure_column(conn, "watch_targets", "identity_json", "TEXT NOT NULL DEFAULT '{}'")


# --------------------------------------------------------------------------- #
# 目标（一块盘 / 一个目录）管理
# --------------------------------------------------------------------------- #

class WatchStore:
    """单盘自检目标的增删查。复用 PairStore 的连接与数据库文件。"""

    def __init__(self, store: PairStore) -> None:
        self.store = store
        ensure_schema(store)

    def connect(self) -> sqlite3.Connection:
        return self.store.connect()

    def targets(self) -> list[WatchTarget]:
        """未删除的自检目标（回收站里的不算）。"""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT wt.*, wr.scope_json AS baseline_scope FROM watch_targets wt"
                " LEFT JOIN watch_runs wr ON wr.id=wt.baseline_run_id"
                " WHERE wt.deleted_at='' ORDER BY wt.id"
            ).fetchall()
        return [
            self._target(r)
            for r in rows
        ]

    def deleted_targets(self) -> list[tuple[WatchTarget, str]]:
        """回收站里的自检目标：(目标, 删除时间)。"""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT wt.*, wr.scope_json AS baseline_scope FROM watch_targets wt"
                " LEFT JOIN watch_runs wr ON wr.id=wt.baseline_run_id"
                " WHERE wt.deleted_at<>'' ORDER BY wt.deleted_at DESC, wt.id DESC"
            ).fetchall()
        return [
            (
                self._target(r),
                r["deleted_at"],
            )
            for r in rows
        ]

    @staticmethod
    def _target(row: sqlite3.Row) -> WatchTarget:
        """旧目标优先从原基线恢复身份，不用当前盘符上的卷推断历史身份。"""
        identity = json.loads(row["identity_json"] or "{}")
        if not identity:
            identity = json.loads(row["baseline_scope"] or "{}").get("identity", {})
        return WatchTarget(row["id"], row["name"], row["path"], row["created"],
                           row["baseline_run_id"], identity)

    def bind(self, target: WatchTarget, resolved: Any) -> None:
        """首次或迁移盘符经用户确认后，仅更新原目标的路径和身份。"""
        path, identity = resolved
        # 已绑定的目标只允许迁移原卷路径，不允许重新绑定到其他卷。
        if target.identity and (target.identity["volume"], target.identity.get("serial")) != (
                identity["volume"], identity.get("serial")):
            raise PairError("解析结果不是原自检硬盘，不能更新目标身份。")
        try:
            with self.connect() as conn:
                updated = conn.execute(
                    "UPDATE watch_targets SET path=?, identity_json=? WHERE id=? AND deleted_at=''",
                    (path, json.dumps(identity, ensure_ascii=False), target.id),
                )
                if not updated.rowcount:
                    raise PairError("自检目标已被移除，请重新选择。")
        except sqlite3.IntegrityError as exc:
            raise PairError("原硬盘的新路径已属于其他自检目标，请先核实目标列表。") from exc
        target.path, target.identity = path, identity

    def add(self, name: str, path: str) -> WatchTarget:
        if not os.path.isdir(path):
            raise PairError(f"路径不存在或不是文件夹：{path}")
        absolute = os.path.abspath(path)
        with self.connect() as conn:
            exists = conn.execute(
                "SELECT id FROM watch_targets WHERE path=? COLLATE NOCASE AND deleted_at=''",
                (absolute,),
            ).fetchone()
            if exists:
                raise PairError(f"这个路径已经添加过了：{absolute}")
            # 新建始终分配独立 ID，不继承回收站中旧目标的基线和历史。
            count = conn.execute(
                "SELECT COUNT(*) c FROM watch_targets WHERE deleted_at=''"
            ).fetchone()["c"]
            display_name = name.strip() or f"自检目标 {count + 1}"
            cur = conn.execute(
                "INSERT INTO watch_targets(name, path, created) VALUES(?,?,?)",
                (display_name, absolute, time.strftime("%Y-%m-%d %H:%M:%S")),
            )
            target_id = int(cur.lastrowid or 0)
        return WatchTarget(target_id, display_name,
                           absolute, time.strftime("%Y-%m-%d %H:%M:%S"), None)

    def remove(self, target_id: int) -> None:
        """移入回收站（软删除）。基线与历次复检结果原样保留，可恢复。"""
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE watch_targets SET deleted_at=? WHERE id=? AND deleted_at=''",
                (stamp, int(target_id)),
            )
            if not cur.rowcount:
                raise PairError("没有找到这个自检目标（可能已被删除）")

    def restore(self, target_id: int) -> None:
        try:
            with self.connect() as conn:
                cur = conn.execute(
                    "UPDATE watch_targets SET deleted_at='' WHERE id=? AND deleted_at<>''",
                    (int(target_id),),
                )
                if not cur.rowcount:
                    raise PairError("没有找到这个可恢复的自检目标")
        except sqlite3.IntegrityError as exc:
            # 同路径的新目标与旧目标独立，手动恢复也不能覆盖或合并它们。
            raise PairError("当前已有相同路径的自检目标，请先将其移入回收站再恢复旧目标。") from exc

    def purge(self, target_id: int) -> None:
        """彻底删除目标及其全部自检记录（基线 + 历次复检）。"""
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM watch_files WHERE run_id IN"
                " (SELECT id FROM watch_runs WHERE target_id=?)", (int(target_id),)
            )
            conn.execute("DELETE FROM watch_runs WHERE target_id=?", (int(target_id),))
            cur = conn.execute("DELETE FROM watch_targets WHERE id=?", (int(target_id),))
            if not cur.rowcount:
                raise PairError("没有找到这个自检目标")

    def reset_baseline(self, target_id: int) -> None:
        """清掉基线，下次复检重新建立（用于"文件都换过一批"的场合）。"""
        with self.connect() as conn:
            # 旧目标可能仅在基线里保存过身份，清空基线前先保留原卷绑定。
            row = conn.execute(
                "SELECT wt.*, wr.scope_json AS baseline_scope FROM watch_targets wt"
                " LEFT JOIN watch_runs wr ON wr.id=wt.baseline_run_id WHERE wt.id=?", (int(target_id),),
            ).fetchone()
            if row is not None:
                target = self._target(row)
                conn.execute("UPDATE watch_targets SET identity_json=? WHERE id=?",
                             (json.dumps(target.identity, ensure_ascii=False), int(target_id)))
            conn.execute(
                "UPDATE watch_targets SET baseline_run_id=NULL WHERE id=?", (int(target_id),)
            )

    def last_run(self, target_id: int) -> dict[str, Any] | None:
        """最近一次完成的复检（含摘要），没有基线时返回 None。"""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM watch_runs WHERE target_id=?"
                " AND status IN ('finished','incomplete','interrupted','paused')"
                " ORDER BY id DESC LIMIT 1",
                (int(target_id),),
            ).fetchone()
        if row is None:
            return None
        try:
            counts = json.loads(row["counts_json"])
        except ValueError:
            counts = {}
        return {
            "run_id": row["id"],
            "kind": row["kind"],
            "timestamp": row["finished"],
            "counts": counts,
            "files": row["files"],
            "bytes": row["bytes"],
            "hashed_files": row["hashed_files"],
            "reused_files": row["reused_files"],
            "seconds": row["seconds"],
            "status": row["status"],
            "errors": _read_errors(row["errors_json"]),
            "scope": json.loads(row["scope_json"] or "{}"),
        }

    def recent_checks(self, target_id: int, limit: int = 2) -> list[dict[str, Any]]:
        """当前固定基线下最近几次完成的复检，避免跨基线把告警消失误判为修复。"""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, finished, started FROM watch_runs"
                " WHERE target_id=? AND status='finished' AND kind='check'"
                " AND baseline_run_id=(SELECT baseline_run_id FROM watch_targets WHERE id=?)"
                " ORDER BY id DESC LIMIT ?",
                (int(target_id), int(target_id), int(limit)),
            ).fetchall()
        return [
            {"run_id": r["id"], "timestamp": r["finished"] or r["started"]} for r in rows
        ]

    def pending_run(self, target_id: int) -> dict[str, Any] | None:
        """只查当前基线对应的最近一次未完成任务，供用户明确选择续跑。"""
        with self.connect() as conn:
            baseline = _baseline_run_id(conn, target_id)
            row = conn.execute(
                "SELECT wr.id, wr.started, wr.scope_json, COUNT(wf.key) AS saved_files FROM watch_runs wr"
                " LEFT JOIN watch_files wf ON wf.run_id=wr.id AND wf.sha256<>'' AND wf.error=''"
                " WHERE wr.target_id=? AND wr.baseline_run_id=?"
                " AND wr.status IN ('running','paused','interrupted','incomplete')"
                " GROUP BY wr.id ORDER BY wr.id DESC LIMIT 1",
                (target_id, baseline),
            ).fetchone()
        return dict(row) if row else None

    def history(self, target_id: int, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM watch_runs WHERE target_id=? ORDER BY id DESC LIMIT ?",
                (int(target_id), int(limit)),
            ).fetchall()
        out = []
        for row in rows:
            try:
                counts = json.loads(row["counts_json"])
            except ValueError:
                counts = {}
            out.append({
                "run_id": row["id"],
                "kind": row["kind"],
                "status": row["status"],
                "started": row["started"],
                "finished": row["finished"],
                "counts": counts,
                "files": row["files"],
                "bytes": row["bytes"],
                "hashed_files": row["hashed_files"],
                "reused_files": row["reused_files"],
                "seconds": row["seconds"],
            })
        return out


# --------------------------------------------------------------------------- #
# 复检主流程（UI 子线程调用）
# --------------------------------------------------------------------------- #

def verify_target(
    watch: WatchStore,
    target: WatchTarget,
    control: Control,
    progress: ProgressFn | None = None,
    *, resume: bool = False,
) -> WatchResult:
    """完整读取并与固定基线比较；只有用户选择继续才沿用最近一次有效断点。"""
    tell = progress or (lambda _info: None)
    started = time.perf_counter()
    result = WatchResult()
    conn = watch.connect()
    run_id = 0
    try:
        if not target.identity:
            raise PairError("尚未确认自检目标的原硬盘身份，请从页面确认连接后开始。")
        baseline = _baseline_run_id(conn, target.id)
        pending = watch.pending_run(target.id) if resume else None
        cached = _load_resume_hashes(conn, pending["id"]) if pending else {}
        if pending:
            # 续跑仍使用同一任务 ID；重新扫描中途退出也不会丢掉旧的有效断点。
            run_id = int(pending["id"])
            result.scope = json.loads(pending["scope_json"] or "{}")
            # 同一 ID 续跑时旧结论立即失效，不能与正在重建的文件清单混合展示。
            conn.execute("DELETE FROM watch_issues WHERE run_id=?", (run_id,))
            conn.execute("UPDATE watch_runs SET status='running', finished='', issues_saved=0, counts_json='{}' WHERE id=?", (run_id,))
        else:
            # 明确从头开始才放弃旧断点，历史清单继续保留。
            conn.execute(
                "UPDATE watch_runs SET status='abandoned' WHERE target_id=?"
                " AND status IN ('running','paused','interrupted','incomplete')", (target.id,),
            )
            cur = conn.execute(
                "INSERT INTO watch_runs(target_id, kind, started, baseline_run_id) VALUES(?,?,?,?)",
                (target.id, "check" if baseline else "baseline",
                 time.strftime("%Y-%m-%d %H:%M:%S"), baseline),
            )
            run_id = int(cur.lastrowid or 0)
        conn.commit()
        with IOClient(control, tell) as reader:
            # 本次卷必须与已绑定原卷一致；确认后再次换盘也不能进入扫描。
            identity = reader.call("identity", target.path, side="当前")
            if (identity["volume"], identity.get("serial")) != (
                    target.identity["volume"], target.identity.get("serial")):
                raise IOInterrupted("当前目录不是已绑定的原硬盘，请重新确认连接。")
            if pending:
                saved_identity = json.loads(pending["scope_json"] or "{}").get("identity", {})
                # 旧断点未保存身份或当前已换盘时，全部重读，避免把别的盘的指纹带入结果。
                if (saved_identity.get("volume"), saved_identity.get("serial")) != (identity["volume"], identity.get("serial")):
                    cached = {}
            tell({"phase": "scan"})
            entries, skipped, result.scope = reader.scan(target.path, "当前")
            result.scope["identity"] = identity
            result.errors.extend(skipped)
            _hash_into(conn, run_id, target.path, cached, result, control, tell,
                       entries, reader, identity)
            tell({"phase": "review"})
            current, skipped, _scope = reader.scan(target.path, "当前")
            result.errors.extend(f"结束复查：{message}" for message in skipped)
            before = {e[0]: e[2:] for e in entries}
            after = {e[0]: e[2:] for e in current}
            changed = sorted(key for key in before.keys() | after.keys()
                             if before.get(key) != after.get(key))
            if changed:
                result.scope["changed_paths"] = changed[:100]
                result.errors.append(f"检查期间有 {len(changed)} 个路径新增、删除或变化，需要复核。")
                conn.executemany(
                    "UPDATE watch_files SET sha256='', error='检查期间路径发生变化，需要复核'"
                    " WHERE run_id=? AND key=?", ((run_id, key) for key in changed),
                )
                conn.commit()
            actual = reader.call("identity", target.path, side="当前")
            if (actual["volume"], actual.get("serial")) != (identity["volume"], identity.get("serial")):
                raise IOInterrupted("检查期间硬盘身份发生变化，请重新连接原硬盘。")
        control.check()
        if baseline:
            _compare_with_baseline(conn, run_id, baseline, result, tell, control)
        elif not result.errors:
            result.baseline_created = True
            result.counts[CAT_SAME] = result.files
        result.seconds = time.perf_counter() - started
        _finish_run(conn, run_id, result, status="incomplete" if result.errors else "finished")
        if result.baseline_created:
            conn.execute("UPDATE watch_targets SET baseline_run_id=? WHERE id=?", (run_id, target.id))
            conn.commit()
    except BaseException as exc:
        if run_id:
            result.seconds = time.perf_counter() - started
            if not isinstance(exc, Paused):
                result.errors.append(str(exc) or type(exc).__name__)
            _finish_run(conn, run_id, result, status="paused" if isinstance(exc, Paused) else "interrupted")
        raise
    finally:
        conn.close()
    return result


def scope_text(scope: dict[str, Any]) -> str:
    """把主动排除项与检查期间的变动分开说明，兼容未保存统计的旧记录。"""
    parts = ["范围：普通文件；不单独比较空文件夹，不跟随符号链接或目录联接；跳过系统目录。"]
    if scope.get("exclude_rule") == "volume-root-system-v1":
        parts.append("仅排除卷根的已知系统目录，普通同名子目录参与检查。")
    if "system_dirs" not in scope:
        parts.append("该历史记录未保存排除项统计。")
    else:
        parts.append(f"排除系统目录 {scope.get('system_dirs', 0)} 个、链接 {scope.get('links', 0)} 个、空目录 {scope.get('empty_dirs', 0)} 个。")
    if scope.get("examples"):
        parts.append("排除示例：" + "、".join(scope["examples"]))
    if scope.get("changed_paths"):
        parts.append("检查期间变化的路径（最多 100 条）：\n" + "\n".join(scope["changed_paths"]))
    return "\n".join(parts)


def _baseline_run_id(conn: sqlite3.Connection, target_id: int) -> int:
    row = conn.execute(
        "SELECT baseline_run_id FROM watch_targets WHERE id=?", (int(target_id),)
    ).fetchone()
    if row is None or not row["baseline_run_id"]:
        return 0
    # 基线 run 必须真的存在且完整，否则退回"无基线"
    ok = conn.execute(
        "SELECT 1 FROM watch_runs WHERE id=? AND status='finished'",
        (int(row["baseline_run_id"]),),
    ).fetchone()
    return int(row["baseline_run_id"]) if ok else 0


def _load_resume_hashes(
    conn: sqlite3.Connection, run_id: int
) -> dict[str, tuple[str, int, int]]:
    """只使用用户选择的最近任务中已提交、无错误的指纹。"""
    rows = conn.execute(
        "SELECT key, sha256, size, mtime_ns FROM watch_files"
        " WHERE run_id=? AND sha256<>'' AND error=''", (run_id,),
    )
    return {r["key"]: (r["sha256"], r["size"], r["mtime_ns"]) for r in rows}


def _hash_into(
    conn: sqlite3.Connection, run_id: int, root: str,
    resume: dict[str, tuple[str, int, int]], result: WatchResult,
    control: Control, tell: ProgressFn, entries: list[tuple[str, str, int, int]],
    reader: IOClient, identity: dict[str, Any],
) -> None:
    """顺序读取冷备盘；每个完成文件立即提交，暂停与异常不等待阻塞线程。"""
    result.files = len(entries)
    result.bytes = sum(e[2] for e in entries)
    # 用同一事务替换扫描清单并回填断点，崩溃时整体回滚，不留下半份清单。
    conn.execute("DELETE FROM watch_files WHERE run_id=?", (run_id,))
    conn.executemany(
        "INSERT INTO watch_files(run_id, key, display, size, mtime_ns) VALUES(?,?,?,?,?)",
        ((run_id, *entry) for entry in entries),
    )
    # 先迁移有效断点再读取，重复暂停或崩溃仍可保留未处理到的旧进度。
    for key, _display, size, mtime in entries:
        cached = resume.get(key)
        if cached and cached[1:] == (size, mtime):
            conn.execute("UPDATE watch_files SET sha256=? WHERE run_id=? AND key=?",
                         (cached[0], run_id, key))
    conn.commit()
    # 速度与剩余时间仅按实际需要读取的字节计算，断点沿用不虚增读取速度。
    read_total = sum(size for key, _display, size, mtime in entries
                     if not resume.get(key) or resume[key][1:] != (size, mtime))
    done_bytes = read_done = read_processed = consecutive_errors = 0
    started = last_report = time.perf_counter()
    for index, (key, display, size, mtime) in enumerate(entries):
        control.check()
        cached = resume.get(key)
        error = ""
        if cached and cached[1:] == (size, mtime):
            result.reused_files += 1
        else:
            def report(info: dict[str, Any]) -> None:
                # 文件内部的真实读块进度也显示出来，大文件读取时仍能看到进展。
                if info.get("phase") == "io":
                    amount = info.get("read_bytes", 0)
                    elapsed = max(time.perf_counter() - started, 0.001)
                    rate = (read_done + amount) / elapsed
                    tell({"phase": "hash", "path": display, "bytes": done_bytes + amount,
                          "total_bytes": result.bytes, "rate": rate,
                          "eta": max(0, read_total - read_processed - amount) / max(rate, 1),
                          "files": result.hashed_files, "reused": result.reused_files})
                else:
                    tell(info)
            reader.tell = report
            try:
                sha, error, _code = reader.hash(os.path.join(root, display), size, mtime,
                                               "当前", root, identity)
                if error:
                    actual = reader.call("identity", root, side="当前")
                    if (actual["volume"], actual.get("serial")) != (identity["volume"], identity.get("serial")):
                        raise IOInterrupted("硬盘身份发生变化，已中断并保留进度。")
                    reader.call("available", root, side="当前")
            finally:
                reader.tell = tell
            conn.execute("UPDATE watch_files SET sha256=?, error=? WHERE run_id=? AND key=?",
                         (sha, error, run_id, key))
            conn.commit()
            result.hashed_files += 1
            read_processed += size
            if error:
                result.errors.append(f"{display}\t{error}")
            else:
                result.read_bytes += size
                read_done += size
        consecutive_errors = consecutive_errors + 1 if error else 0
        if consecutive_errors >= 5:
            raise IOInterrupted("连续 5 个文件读取失败，已中断并保存进度，请检查连接或硬盘状态。")
        done_bytes += size
        now = time.perf_counter()
        if now - last_report < 0.5 and index < len(entries) - 1:
            continue
        last_report = now
        rate = read_done / max(now - started, 0.001)
        tell({"phase": "hash", "path": display, "files": result.hashed_files,
              "reused": result.reused_files, "bytes": done_bytes, "total_bytes": result.bytes,
              "rate": rate, "eta": max(0, read_total - read_processed) / max(rate, 1)})


def _compare_with_baseline(
    conn: sqlite3.Connection,
    run_id: int,
    baseline: int,
    result: WatchResult,
    tell: ProgressFn,
    control: Control | None = None,
) -> None:
    """当前 run 与基线比对。两次 SQL：主比对（含新增/修改/损坏）+ 丢失。"""
    tell({"phase": "compare", "side": "", "files": result.hashed_files,
          "reused": result.reused_files, "bytes": 0, "total_bytes": 0,
          "rate": 0.0, "eta": 0.0})

    rows = conn.execute(
        "SELECT cur.key AS key, cur.display AS display, cur.size AS size,"
        " cur.mtime_ns AS mtime, cur.sha256 AS sha, cur.error AS err,"
        " b.sha256 AS base_sha, b.size AS base_size, b.mtime_ns AS base_mtime"
        " FROM watch_files cur"
        " LEFT JOIN watch_files b ON b.run_id=? AND b.key=cur.key"
        " WHERE cur.run_id=?",
        (baseline, run_id),
    )

    for r in rows:
        if control:
            control.check()
        if r["err"] or not r["sha"]:
            # 连读都读不出来：可能是坏道，也可能文件被其他程序独占。
            # 单独一类，不能和"内容变了"混在一起——处理方式完全不同。
            result.counts[CAT_UNREADABLE] += 1
            result.rows.append({
                "category": CAT_UNREADABLE, "path": r["display"], "size": r["size"],
                "mtime": r["mtime"], "sha": "", "base_sha": "",
                "note": f"读取失败：{r['err'] or '尚未取得有效内容指纹'}",
            })
            continue

        if r["base_size"] is None:
            result.counts[CAT_NEW] += 1
            result.rows.append({
                "category": CAT_NEW, "path": r["display"], "size": r["size"],
                "mtime": r["mtime"], "sha": r["sha"], "base_sha": "",
                "note": "基线里没有这个文件",
            })
            continue

        changed_meta = r["size"] != r["base_size"] or r["mtime"] != r["base_mtime"]
        if changed_meta:
            result.counts[CAT_MODIFIED] += 1
            result.rows.append({
                "category": CAT_MODIFIED, "path": r["display"], "size": r["size"],
                "mtime": r["mtime"], "sha": r["sha"], "base_sha": r["base_sha"],
                "note": "大小或修改时间变了",
            })
        elif r["sha"] and r["base_sha"] and r["sha"] != r["base_sha"]:
            result.counts[CAT_CORRUPT] += 1
            result.rows.append({
                "category": CAT_CORRUPT, "path": r["display"], "size": r["size"],
                "mtime": r["mtime"], "sha": r["sha"], "base_sha": r["base_sha"],
                "note": "大小和时间都没变，但内容变了",
            })
        else:
            result.counts[CAT_SAME] += 1

    missing = conn.execute(
        "SELECT b.display AS display, b.size AS size, b.mtime_ns AS mtime,"
        " b.sha256 AS base_sha FROM watch_files b"
        " WHERE b.run_id=? AND NOT EXISTS"
        " (SELECT 1 FROM watch_files c WHERE c.run_id=? AND c.key=b.key)",
        (baseline, run_id),
    )
    for r in missing:
        if control:
            control.check()
        result.counts[CAT_MISSING] += 1
        result.rows.append({
            "category": CAT_MISSING, "path": r["display"], "size": r["size"],
            "mtime": r["mtime"], "sha": "", "base_sha": r["base_sha"],
            "note": "基线里有，现在找不到了",
        })


def _finish_run(
    conn: sqlite3.Connection, run_id: int, result: WatchResult, status: str
) -> None:
    if status in ("finished", "incomplete"):
        # 基线也保存空清单标记，历史页可以直接确认没有差异明细。
        from .history_details import save_issues
        save_issues(conn, "watch", run_id, result.rows)
    conn.execute(
        "UPDATE watch_runs SET status=?, finished=?, files=?, bytes=?, counts_json=?,"
        " reused_files=?, hashed_files=?, read_bytes=?, seconds=?, errors_json=?, scope_json=?"
        " WHERE id=?",
        (
            status, time.strftime("%Y-%m-%d %H:%M:%S"), result.files, result.bytes,
            json.dumps(result.counts), result.reused_files, result.hashed_files,
            result.read_bytes, result.seconds,
            json.dumps(result.errors[:200], ensure_ascii=False),
            json.dumps(result.scope, ensure_ascii=False), run_id,
        ),
    )
    conn.commit()


def all_runs(store: PairStore, limit: int = 200) -> list[dict[str, Any]]:
    """全部单盘自检记录，按时间倒序（含各次统计）。"""
    ensure_schema(store)
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT wr.*, wt.name AS target_name, wt.path AS target_path FROM watch_runs wr"
            " JOIN watch_targets wt ON wt.id = wr.target_id"
            " WHERE wt.deleted_at='' ORDER BY wr.id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    out = []
    for row in rows:
        try:
            counts = json.loads(row["counts_json"])
        except ValueError:
            counts = {}
        out.append({
            "source": "watch",
            "run_id": row["id"],
            "title": row["target_name"],
            "target_id": row["target_id"],
            "target_path": row["target_path"],
            "status": row["status"],
            "kind": row["kind"],
            "started": row["started"],
            "finished": row["finished"],
            "counts": counts,
            "files": row["files"],
            "seconds": row["seconds"],
            "hashed_files": row["hashed_files"],
            "reused_files": row["reused_files"],
            "scope": json.loads(row["scope_json"] or "{}"),
            "errors": _read_errors(row["errors_json"]),
            "error_count": len(_read_errors(row["errors_json"])),
        })
    return out


def result_rows(watch: WatchStore, run_id: int, *, control: Control | None = None) -> list[dict[str, Any]]:
    """事后重算某次复检的差异明细（历史报告用）。

    明细不另存一份：run 与它的基线都在 watch_files 里，随时可重放。
    只读一次库，不碰磁盘。
    """
    conn = watch.connect()
    try:
        row = conn.execute(
            "SELECT baseline_run_id FROM watch_runs WHERE id=?", (int(run_id),)
        ).fetchone()
        if row is None or not row["baseline_run_id"]:
            return []
        temp = WatchResult()
        _compare_with_baseline(conn, int(run_id), int(row["baseline_run_id"]),
                               temp, lambda _i: None, control)
        return temp.rows
    finally:
        conn.close()
