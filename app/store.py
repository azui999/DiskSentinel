"""文件存储层：不依赖数据库，全部落在项目 data/ 目录。

目录结构：
    data/
    ├─ disks.json                        硬盘档案索引
    └─ snapshots/<硬盘目录>/
       ├─ attributes.csv                 追加写，画图/Excel 直接用
       └─ raw/<快照ID>.json              完整原始 JSON，永不修改

写入一律用"临时文件 + 原子替换"，避免断电留下半个文件。
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from . import normalize
from .collector import DiskDevice, Snapshot
from .paths import data_dir

INDEX_NAME = "disks.json"
CSV_NAME = "attributes.csv"
RAW_DIR = "raw"

_BASE_COLUMNS = ("timestamp", "snapshot_id", "severity", "exit_status")
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


class StoreIndexError(OSError):
    """索引存在但不可用时阻止继续写入，原文件留给用户检查或从备份恢复。"""


def _safe_name(text: str) -> str:
    cleaned = _UNSAFE.sub("_", text.strip()).strip(" ._")
    return cleaned[:64]


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class Store:
    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root else data_dir()
        self.root.mkdir(parents=True, exist_ok=True)
        self.index_path = self.root / INDEX_NAME
        index = self._load_index()
        if self._migrate_forks(index):
            self._save_index(index)

    # ------------------------------------------------------------------ #
    # 索引
    # ------------------------------------------------------------------ #
    def _load_index(self) -> dict[str, Any]:
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            # 仅真正不存在的索引视为首次使用，权限或解析错误不能退化为空档案。
            return {"version": 1, "disks": {}}
        except (ValueError, OSError) as exc:
            raise self._index_error(f"读取或解析失败：{exc}") from exc
        self._validate_index(data)
        data.setdefault("version", 1)
        return data

    def _index_error(self, reason: str) -> StoreIndexError:
        """错误包含可操作的路径和恢复说明，不自动覆盖或重建档案。"""
        return StoreIndexError(
            f"硬盘档案索引不可用：{self.index_path}\n{reason}\n"
            "已停止保存硬盘档案，请检查原文件或关闭软件后从备份恢复。原索引与快照不会被自动清空。"
        )

    def _validate_index(self, data: Any) -> None:
        """仅接受现有存储流程能处理的索引结构，避免合法 JSON 中的错误类型被写回。"""
        if not isinstance(data, dict) or not isinstance(data.get("disks"), dict):
            raise self._index_error("结构错误：根节点及 disks 必须是对象，且不能缺少 disks。")
        version = data.get("version", 1)
        if type(version) is not int or version != 1:
            raise self._index_error("索引版本无效或当前软件不支持该版本。")
        for key, entry in data["disks"].items():
            if not isinstance(key, str) or not key or key in (".", "..") or "/" in key or "\\" in key:
                raise self._index_error("结构错误：硬盘档案目录名无效。")
            if not isinstance(entry, dict):
                raise self._index_error(f"结构错误：档案 {key} 必须是对象。")
            # 允许旧档案缺少可选字段，但存在的字段必须保持原有类型。
            for name in ("key", "serial", "model", "protocol", "firmware", "first_seen", "last_seen", "last_device"):
                if name in entry and not isinstance(entry[name], str):
                    raise self._index_error(f"结构错误：档案 {key} 的 {name} 必须是字符串。")
            for name in ("capacity_bytes", "snapshots"):
                if name in entry and (type(entry[name]) is not int or entry[name] < 0):
                    raise self._index_error(f"结构错误：档案 {key} 的 {name} 必须是非负整数。")

    def _save_index(self, data: dict[str, Any]) -> None:
        self._validate_index(data)
        _atomic_write(self.index_path, json.dumps(data, ensure_ascii=False, indent=2))

    def disks(self) -> dict[str, dict[str, Any]]:
        return self._load_index()["disks"]

    def disk_dir(self, key: str) -> Path:
        return self.root / "snapshots" / key

    def find_key(self, device: DiskDevice, *, disks: dict[str, dict[str, Any]] | None = None) -> str | None:
        """查这个设备是否已有历史档案。

        序列号是唯一身份，只按序列号匹配；序列号缺失时才退回 型号+容量。
        容量不参与判断：WMI 与 smartctl IDENTIFY 对同一块盘报出的容量可能不同。
        """
        serial = device.serial.strip()
        # 列表重建和登记可复用同一份已校验索引，避免清空列表后再次读取坏索引。
        entries = self.disks() if disks is None else disks
        for key, entry in entries.items():
            if serial:
                if (
                    str(entry.get("serial") or "").strip().upper() == serial.upper()
                    and (not device.model or not entry.get("model") or entry["model"] == device.model)
                ):
                    return key
            elif (
                entry.get("model") == device.model
                and entry.get("capacity_bytes") == device.capacity_bytes
            ):
                return key
        return None

    @staticmethod
    def _is_conflict(entry: dict[str, Any], device: DiskDevice) -> bool:
        """是否真的是"另一块盘"。

        只有型号对不上才算冲突。容量不参与判断：同一块盘，
        WMI 报 1000202273280 而 IDENTIFY 报 1000204886016，相差数 GB 是正常的。
        """
        return (entry.get("model") or "") != (device.model or "")

    # ------------------------------------------------------------------ #
    # 历史脏数据合并
    # ------------------------------------------------------------------ #
    def _migrate_forks(self, index: dict[str, Any]) -> bool:
        """把历史上因容量误判产生的 `<序列号>__哈希` 分叉条目合并回主条目。"""
        disks = index["disks"]
        changed = False
        for key in [k for k in disks if "__" in k]:
            base = key.split("__", 1)[0]
            fork = disks[key]
            target = disks.get(base)

            if target is None:
                # 主条目反而缺失：直接改名为主条目
                if self.disk_dir(key).exists():
                    self.disk_dir(key).rename(self.disk_dir(base))
                disks[base] = disks.pop(key)
                changed = True
                continue

            if (
                target.get("serial") != fork.get("serial")
                or target.get("model") != fork.get("model")
            ):
                continue  # 真的是另一块盘，保留

            self._merge_snapshot_dir(base, key)
            target["snapshots"] = len(self.list_snapshots(base))
            del disks[key]
            changed = True
        return changed

    def _merge_snapshot_dir(self, base_key: str, fork_key: str) -> None:
        """把分叉目录的快照并入主目录。"""
        base_dir = self.disk_dir(base_key)
        fork_dir = self.disk_dir(fork_key)
        base_dir.mkdir(parents=True, exist_ok=True)

        existing_ids = set(self.list_snapshots(base_key))
        fork_raw = fork_dir / RAW_DIR
        if fork_raw.exists():
            (base_dir / RAW_DIR).mkdir(exist_ok=True)
            for src in sorted(fork_raw.glob("*.json")):
                if src.stem in existing_ids:
                    continue
                src.replace(base_dir / RAW_DIR / src.name)

        self._merge_csv(base_dir / CSV_NAME, fork_dir / CSV_NAME)
        shutil.rmtree(fork_dir, ignore_errors=True)

    def _merge_csv(self, base_csv: Path, fork_csv: Path) -> None:
        base_rows = self._read_rows(base_csv)
        fork_rows = self._read_rows(fork_csv)
        if not fork_rows:
            return

        merged: dict[str, dict[str, str]] = {}
        for row in base_rows + fork_rows:
            merged.setdefault(row.get("snapshot_id", ""), row)

        columns = list(_BASE_COLUMNS) + list(normalize.METRIC_KEYS)
        extra = sorted({c for row in merged.values() for c in row if c not in columns})
        columns += extra
        lines = [",".join(_csv_cell(c) for c in columns)]
        for row in sorted(merged.values(), key=lambda r: r.get("timestamp", "")):
            lines.append(",".join(_csv_cell(row.get(c, "")) for c in columns))
        _atomic_write(base_csv, "\n".join(lines) + "\n")


    def register(self, device: DiskDevice) -> str:
        """登记硬盘档案，返回目录名（即稳定身份）。

        序列号唯一优先；序列号缺失时退化为 型号+容量，并附加短哈希避免撞车。
        """
        index = self._load_index()
        disks = index["disks"]

        serial = _safe_name(device.serial)
        if serial:
            base = serial
        else:
            digest = hashlib.sha1(
                f"{device.model}|{device.capacity_bytes}".encode()
            ).hexdigest()[:6]
            base = f"{_safe_name(device.model) or 'UNKNOWN'}-{device.capacity_bytes // 1_000_000_000}G-{digest}"

        # 沿用已存在的身份匹配结果，换接口或序列号大小写变化不另建一份历史。
        key = self.find_key(device, disks=disks) or base
        existing = disks.get(key)
        if existing and self._is_conflict(existing, device):
            # 同一个序列号对应不同型号/容量：多是 USB 桥接器给出固定假序列号
            digest = hashlib.sha1(
                f"{device.model}|{device.capacity_bytes}".encode()
            ).hexdigest()[:6]
            key = f"{base}__{digest}"

        entry = disks.setdefault(
            key,
            {
                "key": key,
                "serial": device.serial.strip(),
                "model": device.model,
                "capacity_bytes": device.capacity_bytes,
                "protocol": device.protocol,
                "first_seen": datetime.now().isoformat(timespec="seconds"),
                "snapshots": 0,
            },
        )
        entry["model"] = device.model or entry.get("model", "")
        entry["capacity_bytes"] = device.capacity_bytes or entry.get("capacity_bytes", 0)
        entry["protocol"] = device.protocol or entry.get("protocol", "")
        entry["firmware"] = device.firmware or entry.get("firmware", "")
        entry["last_device"] = device.name
        entry["last_seen"] = datetime.now().isoformat(timespec="seconds")
        entry["snapshots"] = int(entry.get("snapshots", 0)) + 1
        self._save_index(index)
        return key

    # ------------------------------------------------------------------ #
    # 快照
    # ------------------------------------------------------------------ #
    def save_snapshot(self, snapshot: Snapshot, metrics: dict[str, Any]) -> tuple[str, Path]:
        key = self.register(snapshot.device)
        folder = self.disk_dir(key)
        raw_path = folder / RAW_DIR / f"{snapshot.snapshot_id}.json"

        _atomic_write(
            raw_path,
            json.dumps(snapshot.raw, ensure_ascii=False, indent=1),
        )
        self._append_row(folder / CSV_NAME, snapshot, metrics)
        return key, raw_path

    def _append_row(self, csv_path: Path, snapshot: Snapshot, metrics: dict[str, Any]) -> None:
        row: dict[str, Any] = {
            # 新记录保留微秒，已有秒级历史无需改写即可按时间混合排序。
            "timestamp": snapshot.collected_at.isoformat(timespec="microseconds"),
            "snapshot_id": snapshot.snapshot_id,
            "severity": snapshot.severity,
            "exit_status": snapshot.exit_status,
        }
        row.update(metrics)

        columns = list(_BASE_COLUMNS) + [k for k in normalize.METRIC_KEYS if k in metrics]

        if not csv_path.exists():
            lines = [columns, [str(row.get(c, "")) for c in columns]]
            _atomic_write(csv_path, "\n".join(",".join(_csv_cell(v) for v in line) for line in lines) + "\n")
            return

        header = self._header(csv_path)
        missing = [c for c in row if c not in header]
        if missing:
            # 出现了新指标：重写整表加列，老行留空
            new_header = header + missing
            old_rows = self._read_rows(csv_path)
            body = [",".join(_csv_cell(r.get(c, "")) for c in new_header) for r in old_rows]
            body.append(",".join(_csv_cell(row.get(c, "")) for c in new_header))
            _atomic_write(
                csv_path,
                "\n".join([",".join(_csv_cell(c) for c in new_header), *body]) + "\n",
            )
            return

        with csv_path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow([row.get(c, "") for c in header])
            handle.flush()

    def _header(self, csv_path: Path) -> list[str]:
        with csv_path.open("r", encoding="utf-8", newline="") as handle:
            first = handle.readline().strip()
        return first.split(",") if first else []

    def _read_rows(self, csv_path: Path) -> list[dict[str, str]]:
        if not csv_path.exists():
            return []
        with csv_path.open("r", encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle))

    # ------------------------------------------------------------------ #
    # 读取
    # ------------------------------------------------------------------ #
    def history(self, key: str) -> list[dict[str, Any]]:
        """按时间升序返回历史记录，数值列已转换为数字。"""
        rows = self._read_rows(self.disk_dir(key) / CSV_NAME)
        result: list[dict[str, Any]] = []
        for row in rows:
            parsed: dict[str, Any] = {"timestamp": row.get("timestamp", "")}
            for column, value in row.items():
                if column in ("timestamp", "snapshot_id", "severity"):
                    parsed[column] = value
                    continue
                if value in (None, ""):
                    continue
                try:
                    number = float(value)
                    parsed[column] = int(number) if number.is_integer() else number
                except (TypeError, ValueError):
                    parsed[column] = value
            result.append(parsed)
        result.sort(key=lambda item: item.get("timestamp", ""))
        return result

    def list_snapshots(self, key: str) -> list[str]:
        raw_dir = self.disk_dir(key) / RAW_DIR
        if not raw_dir.exists():
            return []
        return sorted((p.stem for p in raw_dir.glob("*.json")), reverse=True)

    def load_raw(self, key: str, snapshot_id: str) -> dict[str, Any] | None:
        path = self.disk_dir(key) / RAW_DIR / f"{snapshot_id}.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None

    def known_keys(self) -> Iterable[str]:
        return self.disks().keys()


def _csv_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    if any(ch in text for ch in (",", '"', "\n")):
        return '"' + text.replace('"', '""') + '"'
    return text
