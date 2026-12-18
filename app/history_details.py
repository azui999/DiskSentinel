"""历史明细只保存问题，正常文件按目录从原清单读取。"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any, Callable, Iterable, Iterator

from .difftree import DirNode, FileNode, build, _row


def save_issues(
    conn: sqlite3.Connection, kind: str, run_id: int, rows: Iterable[dict[str, Any]],
) -> None:
    """与任务状态在同一事务保存，空清单也标记为已生成。"""
    if not conn.in_transaction:
        conn.execute("BEGIN")
    # 保存点只保护清单替换，提交仍由调用方与任务状态一并完成。
    conn.execute("SAVEPOINT replace_issues")
    try:
        conn.execute(f"DELETE FROM {kind}_issues WHERE run_id=?", (run_id,))
        conn.executemany(
            f"INSERT INTO {kind}_issues(run_id, key, path, category) VALUES(?,?,?,?)",
            ((run_id, row["path"].lower(), row["path"], row["category"])
             for row in rows if row["category"] != "mtime_diff"),
        )
        conn.execute(f"UPDATE {kind}_runs SET issues_saved=1 WHERE id=?", (run_id,))
    except BaseException:
        conn.execute("ROLLBACK TO replace_issues")
        raise
    finally:
        conn.execute("RELEASE replace_issues")


def _issue_tree(
    conn: sqlite3.Connection, kind: str, run_id: int, replay: Callable[[], list[dict[str, Any]]],
) -> DirNode:
    """旧记录首次查看时只补存问题路径，结构比对直接复用原有差异表。"""
    if kind == "compare":
        rows = conn.execute("SELECT path, category FROM diffs WHERE run_id=? AND category<>'mtime_diff'", (run_id,))
    else:
        run = conn.execute(f"SELECT status, issues_saved FROM {kind}_runs WHERE id=?", (run_id,)).fetchone()
        if run is None:
            return DirNode("", "")
        if run["status"] not in ("finished", "incomplete"):
            return DirNode("", "")
        if not run["issues_saved"]:
            issues = replay()
            if run["status"] in ("finished", "incomplete"):
                with conn:
                    # 先抢占补存标记，避免并行查看重复写入，或给已删除记录写入问题。
                    updated = conn.execute(
                        f"UPDATE {kind}_runs SET issues_saved=1 WHERE id=? AND issues_saved=0 AND status=?",
                        (run_id, run["status"]),
                    )
                    if updated.rowcount:
                        save_issues(conn, kind, run_id, issues)
                    else:
                        raise OSError("任务记录已更新，请刷新后重新读取明细。")
            return build(FileNode(row["path"].rsplit("/", 1)[-1], row["path"], issue=row["category"])
                         for row in issues if row["category"] != "mtime_diff")
        rows = conn.execute(f"SELECT path, category FROM {kind}_issues WHERE run_id=?", (run_id,))
    return build(FileNode(row["path"].rsplit("/", 1)[-1], row["path"], issue=row["category"]) for row in rows)


class _Manifest:
    """按任务和盘侧使用原清单索引查询。"""

    def __init__(self, kind: str, run_id: int, side: str) -> None:
        columns = "key, display, size, mtime_ns, sha256"
        if kind == "verify":
            columns += ", history_state, previous_sha256"
            self.sql = f"SELECT {columns} FROM verify_files WHERE verify_run_id=? AND side=?"
        elif kind == "compare":
            self.sql = "SELECT key, display, size, mtime_ns, '' AS sha256 FROM manifests WHERE run_id=? AND side=?"
        else:
            self.sql = f"SELECT {columns} FROM watch_files WHERE run_id=?"
        self.args = (run_id,) if kind == "watch" else (run_id, side)

    def at(self, conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
        return conn.execute(self.sql + " AND key=?", (*self.args, key)).fetchone()

    def layer(self, conn: sqlite3.Connection, folder: str) -> Iterator[tuple[str, sqlite3.Row]]:
        # 主键是小写完整路径。遇到子目录就跳到其前缀之后，跳过其中所有文件。
        prefix = folder + "/" if folder else ""
        end = folder + "0" if folder else None
        start = prefix
        sql = self.sql + " AND key>=?" + (" AND key<?" if end is not None else "") + " ORDER BY key"
        while True:
            args = (*self.args, start, end) if end is not None else (*self.args, start)
            with closing(conn.execute(sql, args)) as rows:
                for row in rows:
                    name, sep, _rest = row["key"][len(prefix):].partition("/")
                    yield name if sep else "", row
                    if sep:
                        # '/' 的下一位是 '0'，二进制排序中此前缀下的后代全部排在它之前。
                        start = prefix + name + "0"
                        break
                else:
                    return


class HistoryDir(DirNode):
    def __init__(
        self, connect: Callable[[], sqlite3.Connection], manifests: tuple[_Manifest, _Manifest | None],
        path: str, issues: DirNode, category: str = "all", total: int | None = None,
    ) -> None:
        super().__init__(path.rsplit("/", 1)[-1], path)
        self._connect = connect
        self._manifests = manifests
        self._issues = issues
        self._category = category
        self._total = total
        self._loaded = False
        self._problem_view: HistoryDir | None = None
        self.total_problems = issues.total_problems
        self.direct_problems = issues.direct_problems
        self.worst_sev = issues.worst_sev

    @property
    def loads_on_demand(self) -> bool:
        return True

    @property
    def children_loaded(self) -> bool:
        return self._loaded

    @property
    def known_total_files(self) -> int | None:
        return self._total if self._category == "all" else self.total_problems

    @property
    def total_files(self) -> int:
        return self.known_total_files or 0

    def filtered(self, category: str) -> DirNode:
        if category == self._category:
            return self
        if category == "problems" and self._problem_view is not None:
            return self._problem_view
        issues = self._issues if category == "problems" else self._issues.filtered(category)
        view = HistoryDir(self._connect, self._manifests, self.path, issues, category, self._total)
        if category == "problems":
            self._problem_view = view
        return view

    def _file(self, rows: list[sqlite3.Row | None], issue: str) -> FileNode:
        a, b = rows
        # 调用方已略过两侧都没有清单的键。
        representative = a or b
        assert representative is not None
        display = representative["display"]
        size_a, mtime_a, sha_a = _row(a)
        size_b, mtime_b, sha_b = _row(b)
        file = FileNode(display.rsplit("/", 1)[-1], display, size_a, size_b,
                        mtime_a, mtime_b, sha_a, sha_b, issue)
        for row, side in ((a, "a"), (b, "b")):
            if row is not None and "history_state" in row.keys():
                setattr(file, f"history_{side}", row["history_state"])
                setattr(file, f"previous_sha_{side}", row["previous_sha256"])
        return file

    def load_children(self) -> None:
        if self._loaded:
            return
        folders = {key: node.path for key, node in self._issues.dirs.items()}
        pairs: dict[str, list[sqlite3.Row | None]] = {}
        depth = self.path.count("/") + 2 if self.path else 1
        if self._category != "all" and not self._issues.files:
            # 这一层只有问题目录时，目录结构来自问题路径，甚至无需打开原文件清单。
            self._set_layer(folders, pairs)
            return
        try:
            with closing(self._connect()) as conn:
                if self._category == "all":
                    # 仅在用户选择全部文件之后访问正常清单，并且只获取当前一层。
                    for side, manifest in enumerate(self._manifests):
                        if manifest is None:
                            continue
                        for directory, row in manifest.layer(conn, self.path.lower()):
                            if directory:
                                display = row["display"].split("/")
                                folders.setdefault(directory, "/".join(display[:depth]))
                            else:
                                pairs.setdefault(row["key"], [None, None])[side] = row
                else:
                    for item in self._issues.files.values():
                        key = item.path.lower()
                        pairs[key] = [manifest.at(conn, key) if manifest else None for manifest in self._manifests]
        except sqlite3.Error as exc:
            raise OSError(f"读取历史文件清单失败：{exc}") from exc
        self._set_layer(folders, pairs)

    def _set_layer(self, folders: dict[str, str], pairs: dict[str, list[sqlite3.Row | None]]) -> None:
        self.dirs = {
            key: HistoryDir(self._connect, self._manifests, path, self._issues.dirs.get(key) or DirNode("", ""),
                            self._category)
            for key, path in folders.items()
        }
        self.files = {}
        for key, rows in pairs.items():
            if rows[0] is None and rows[1] is None:
                continue
            issue = self._issues.files.get(key.rsplit("/", 1)[-1])
            self.files[key] = self._file(rows, issue.issue if issue else "")
        # 两侧清单都不再有的历史文件，目录结构和文件名只能从当次问题快照恢复。
        for issue in self._issues.files.values():
            if issue.issue == "history_missing":
                self.files.setdefault(issue.path.lower(), FileNode(issue.name, issue.path, issue=issue.issue))
        self._loaded = True


def open_history(
    connect: Callable[[], sqlite3.Connection], record: dict[str, Any],
    replay: Callable[[], list[dict[str, Any]]],
) -> HistoryDir:
    kind = "watch" if record["source"] == "watch" else "verify"
    if record["kind"] == "compare":
        kind = "compare"
    run_id = record["run_id"]
    counts = record.get("counts") or {}
    # 旧库已有完整的一致统计时，直接补存空问题清单，无需重放文件比对。
    same = counts.get("same", 0)
    recorded_files = same * 2 if kind == "verify" else same
    if (record["status"] == "finished" and not record.get("error_count")
            and same > 0 and recorded_files == record["files"] and sum(counts.values()) == same):
        replay = list
    with closing(connect()) as conn:
        issues = _issue_tree(conn, kind, run_id, replay)
        if kind == "watch":
            run = conn.execute("SELECT baseline_run_id FROM watch_runs WHERE id=?", (run_id,)).fetchone()
            other_run = run["baseline_run_id"] if run else 0
        else:
            other_run = run_id
    # 完成任务已有并集统计。未完成任务的文件数可能尚未写入，不为显示总数扫描清单。
    total = None
    if record["status"] == "finished":
        total = (record["files"] + counts.get("missing", 0)) if kind == "watch" else sum(counts.values())
    manifests = (_Manifest(kind, run_id, "a"), _Manifest(kind, other_run, "b") if other_run else None)
    return HistoryDir(connect, manifests, "", issues, total=total)


def result_tree(store: Any, kind: str, run_id: int, summary: dict[str, Any], control: Any) -> HistoryDir:
    """结果页复用历史页的按层清单读取，首次只准备根目录。"""
    from . import verify, watch

    def replay() -> list[dict[str, Any]]:
        return (watch.result_rows(store, run_id, control=control) if kind == "watch"
                else verify.run_rows(store, run_id, control=control))

    record = {"source": "watch" if kind == "watch" else "pair", "kind": kind,
              "run_id": run_id, "status": summary.get("status", "finished"),
              "counts": summary.get("counts", {}), "files": summary.get("files", 0),
              "error_count": summary.get("error_count", len(summary.get("errors", [])))}
    root = open_history(store.connect, record, replay)
    control.check()
    root.load_children()
    control.check()
    return root


def issue_changes(store: Any, kind: str, new_id: int, old_id: int, control: Any) -> list[Any]:
    """只读取两次的问题清单，兼容旧记录补算，不建立两棵完整文件树。"""
    from . import difftree, verify, watch

    roots = []
    for run_id in (old_id, new_id):
        control.check()
        with closing(store.connect()) as conn:
            def replay() -> list[dict[str, Any]]:
                return (watch.result_rows(store, run_id, control=control) if kind == "watch"
                        else verify.run_rows(store, run_id, control=control))
            roots.append(_issue_tree(conn, kind, run_id, replay))
    control.check()
    return difftree.diff_problems(roots[0], roots[1])
