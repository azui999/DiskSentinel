"""盘对校验专用的磁盘读取进程；数据库始终由主进程写入。

隔离可能阻塞的系统读取，暂停、超时和退出时可以终止读取进程，保留已入库断点。
"""
from __future__ import annotations

import ctypes
import hashlib
import multiprocessing
import os
import time
from typing import Any
from .runtime_log import get_logger


# 按“最后一次真实读取/扫描进展”计时，大文件持续有进展时不会触发超时。
STALL_NOTICE_SECONDS = 30
STALL_TIMEOUT_SECONDS = 120
READ_BLOCK = 4 << 20
EXCLUDED_DIRS = {
    "$recycle.bin", "system volume information", "$windows.~ws", "$windows.~bt",
    "$av_", "config.msi", "msocache", "recovery",
}
DEVICE_ERRORS = {15, 21, 55, 64, 1167}


def is_excluded_directory(path: str, stat: Any, mount: str) -> bool:
    """仅排除卷根的已知系统目录，普通子目录即使同名也参与检查。"""
    name = os.path.basename(os.path.normpath(path)).lower()
    at_volume_root = os.path.normcase(os.path.dirname(os.path.abspath(path))) == os.path.normcase(os.path.normpath(mount))
    # 特定 Windows 保留目录，或具有系统属性的已知根目录，才作为排除对象。
    return at_volume_root and name in EXCLUDED_DIRS and (
        name in ("$recycle.bin", "system volume information")
        or bool(getattr(stat, "st_file_attributes", 0) & 0x04)
    )


class IOInterrupted(OSError):
    """设备断联、无进展超时或读取进程退出，整个任务必须中断。"""


def volume_identity(path: str, *, include_disk: bool = False) -> dict[str, Any]:
    """保存卷 GUID 和卷内相对目录，盘符变化后仍能定位原目录。"""
    absolute = os.path.abspath(path)
    if os.name != "nt":
        return {"volume": str(os.stat(absolute).st_dev), "relative": absolute,
                "mount": os.path.sep, "label": "", "disk": ""}
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    mount = ctypes.create_unicode_buffer(32768)
    if not kernel.GetVolumePathNameW(absolute, mount, len(mount)):
        raise ctypes.WinError(ctypes.get_last_error())
    guid = ctypes.create_unicode_buffer(128)
    if not kernel.GetVolumeNameForVolumeMountPointW(mount.value, guid, len(guid)):
        raise ctypes.WinError(ctypes.get_last_error())
    label = ctypes.create_unicode_buffer(261)
    serial = ctypes.c_ulong()
    if not kernel.GetVolumeInformationW(mount.value, label, len(label), ctypes.byref(serial),
                                       None, None, None, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    # 设备编号只用于本次判断两卷是否在同一物理盘，不作为跨插拔的持久身份。
    disk = ""
    if include_disk:
        from ctypes import wintypes
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                      ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
                                          wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                          ctypes.c_void_p, ctypes.c_void_p]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.CreateFileW(guid.value.rstrip("\\"), 0, 3, None, 3, 0, None)
        if handle != ctypes.c_void_p(-1).value:
            try:
                numbers = (wintypes.DWORD * 3)()
                returned = wintypes.DWORD()
                if kernel.DeviceIoControl(handle, 0x2D1080, None, 0, ctypes.byref(numbers),
                                          ctypes.sizeof(numbers), ctypes.byref(returned), None):
                    disk = str(numbers[1])
            finally:
                kernel.CloseHandle(handle)
    return {"volume": guid.value.lower(), "serial": serial.value,
            "relative": os.path.relpath(absolute, mount.value), "mount": mount.value,
            "label": label.value, "disk": disk}


def _resolve(path: str, saved: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """有历史身份时只接受同一卷；绝不把占用旧盘符的新硬盘绑定为原盘。"""
    if not saved:
        if not os.path.isdir(path):
            raise OSError(f"目录无法访问：{path}")
        return path, volume_identity(path, include_disk=True)
    candidates = [path]
    if os.name == "nt":
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        candidates.extend(os.path.join(f"{chr(65 + i)}:\\", saved["relative"])
                          for i in range(26) if mask & (1 << i))
    for candidate in dict.fromkeys(candidates):
        try:
            identity = volume_identity(candidate)
            if (identity["volume"] == saved["volume"] and identity.get("serial") == saved.get("serial")
                    and os.path.isdir(candidate)):
                return candidate, volume_identity(candidate, include_disk=True)
        except OSError:
            continue
    raise OSError(f"找不到原硬盘或原目录：{path}。请连接原硬盘；旧盘符上的其他硬盘不会被采用。")


def _child(channel: Any) -> None:
    """子进程只做磁盘读取，通过短消息传递进展；不持有数据库连接。"""
    last_notice = 0.0

    def pulse(path: str, amount: int = 0) -> None:
        nonlocal last_notice
        now = time.monotonic()
        if now - last_notice >= 0.5:
            channel.send(("progress", {"path": path, "read_bytes": amount}))
            last_notice = now

    try:
        while True:
            command, args = channel.recv()
            try:
                if command == "resolve":
                    result = []
                    for path, saved in args:
                        pulse(path)
                        result.append(_resolve(path, saved))
                    channel.send(("result", result))
                elif command == "identity":
                    channel.send(("result", volume_identity(args)))
                elif command == "available":
                    if not os.path.isdir(args):
                        raise OSError(f"校验根目录已无法访问：{args}")
                    channel.send(("result", True))
                elif command == "scan":
                    root = os.path.abspath(args)
                    if not os.path.isdir(root):
                        raise OSError(f"目录无法访问：{root}")
                    mount = volume_identity(root)["mount"]
                    if is_excluded_directory(root, os.stat(root, follow_symlinks=False), mount):
                        raise OSError("所选根目录属于系统排除范围，请选择普通数据目录。")
                    stack, batch, skipped = [root], [], []
                    scope = {"links": 0, "system_dirs": 0, "empty_dirs": 0, "examples": [],
                             "exclude_rule": "volume-root-system-v1"}
                    while stack:
                        folder = stack.pop()
                        pulse(folder)
                        try:
                            with os.scandir(folder) as iterator:
                                empty = True
                                for entry in iterator:
                                    empty = False
                                    pulse(entry.path)
                                    try:
                                        # Junction 与符号链接均不跟随，避免越界及目录循环。
                                        stat = entry.stat(follow_symlinks=False)
                                        if entry.is_symlink() or getattr(stat, "st_reparse_tag", 0) in (0xA0000003, 0xA000000C):
                                            scope["links"] += 1
                                            continue
                                        if entry.is_dir(follow_symlinks=False):
                                            if is_excluded_directory(entry.path, stat, mount):
                                                scope["system_dirs"] += 1
                                                if len(scope["examples"]) < 20:
                                                    scope["examples"].append(os.path.relpath(entry.path, root))
                                            else:
                                                stack.append(entry.path)
                                            continue
                                        display = os.path.relpath(entry.path, root).replace("\\", "/")
                                        batch.append((display.lower(), display, stat.st_size, stat.st_mtime_ns))
                                        if len(batch) >= 256:
                                            channel.send(("entries", batch))
                                            batch = []
                                    except OSError as exc:
                                        if getattr(exc, "winerror", None) in DEVICE_ERRORS:
                                            raise
                                        skipped.append(f"{entry.path}\t{exc}")
                                if empty:
                                    scope["empty_dirs"] += 1
                        except OSError as exc:
                            if getattr(exc, "winerror", None) in DEVICE_ERRORS or not os.path.isdir(root):
                                raise
                            skipped.append(f"{folder}\t{exc}")
                    if batch:
                        channel.send(("entries", batch))
                    channel.send(("result", (skipped, scope)))
                elif command == "hash":
                    path, size, mtime, root, expected = args
                    def check_volume() -> None:
                        # 每个文件的读取前后都核实卷身份，错盘读取不能进入有效断点。
                        actual = volume_identity(root)
                        if (actual["volume"], actual.get("serial")) != (expected["volume"], expected.get("serial")):
                            raise OSError("读取期间硬盘身份发生变化，请重新连接原硬盘。")
                    check_volume()
                    digest = hashlib.sha256()
                    with open(path, "rb") as handle:
                        before = os.fstat(handle.fileno())
                        if (before.st_size, before.st_mtime_ns) != (size, mtime):
                            raise OSError("文件在扫描后发生变化，请重新校验。")
                        count = 0
                        while True:
                            chunk = handle.read(READ_BLOCK)
                            if not chunk:
                                break
                            digest.update(chunk)
                            count += len(chunk)
                            pulse(path, count)
                        after, current = os.fstat(handle.fileno()), os.stat(path)
                        if count != size or any((s.st_size, s.st_mtime_ns, s.st_ino) !=
                                               (before.st_size, before.st_mtime_ns, before.st_ino)
                                               for s in (after, current)):
                            raise OSError("文件在读取期间被替换或修改，请重新校验。")
                    check_volume()
                    channel.send(("result", (digest.hexdigest(), "", 0)))
            except OSError as exc:
                channel.send(("error", (str(exc), getattr(exc, "winerror", 0) or 0)))
    except (EOFError, BrokenPipeError, OSError):
        pass
    finally:
        channel.close()


class IOClient:
    """调用方定时检查暂停及读取心跳，避免 UI 线程或任务线程陷入系统 I/O。"""

    def __init__(self, control: Any = None, tell: Any = None) -> None:
        self.control = control
        self.tell = tell or (lambda _info: None)
        self.channel = None
        self.process = None

    def __enter__(self) -> "IOClient":
        context = multiprocessing.get_context("spawn")
        self.channel, child_channel = context.Pipe()
        self.process = context.Process(target=_child, args=(child_channel,), daemon=True)
        self.process.start()
        child_channel.close()
        return self

    def __exit__(self, *_args: Any) -> None:
        if self.channel is not None:
            self.channel.close()
        if self.process is not None:
            if self.process.is_alive():
                self.process.terminate()
            self.process.join(timeout=1)
            if self.process.is_alive():
                self.process.kill()
                self.process.join(timeout=1)
            if not self.process.is_alive():
                self.process.close()

    def call(self, command: str, args: Any, *, side: str = "") -> Any:
        if self.control:
            self.control.check()
        self.channel.send((command, args))
        last_progress, notice = time.monotonic(), 0.0
        entries = []
        path = args[0] if command == "hash" else str(args)
        while True:
            if self.control:
                self.control.check()
            try:
                ready = self.channel.poll(0.2)
                if ready:
                    kind, value = self.channel.recv()
                    last_progress = time.monotonic()
                    if kind == "progress":
                        path = value["path"]
                        self.tell({"phase": "io", "side": side, **value})
                    elif kind == "entries":
                        entries.extend(value)
                    elif kind == "error":
                        message, code = value
                        if command != "hash" or code in DEVICE_ERRORS:
                            raise IOInterrupted(f"{side.upper()} 侧设备或目录异常：{message}")
                        return "", message, code
                    elif kind == "result":
                        return (entries, *value) if command == "scan" else value
            except (EOFError, BrokenPipeError) as exc:
                raise IOInterrupted("磁盘读取进程意外结束，已保存的进度可继续。") from exc
            idle = time.monotonic() - last_progress
            if idle >= STALL_TIMEOUT_SECONDS:
                get_logger().error("磁盘读取超时 command=%s side=%s idle=%.0f path=%s", command, side, idle, path)
                raise IOInterrupted(f"{side.upper()} 侧持续 {int(idle)} 秒无读取进展，任务已中断：{path}")
            if idle >= STALL_NOTICE_SECONDS and time.monotonic() - notice >= 1:
                if notice == 0:
                    get_logger().warning("磁盘读取无进展 command=%s side=%s path=%s", command, side, path)
                notice = time.monotonic()
                self.tell({"phase": "stalled", "side": side, "path": path, "idle": int(idle)})

    def scan(self, root: str, side: str = "") -> Any:
        return self.call("scan", root, side=side)

    def hash(self, path: str, size: int, mtime: int, side: str, root: str, expected: dict[str, Any]) -> Any:
        return self.call("hash", (path, size, mtime, root, expected), side=side)

    def resolve(self, pair: Any) -> Any:
        return [self.call("resolve", [(getattr(pair, f"path_{side}"), getattr(pair, f"identity_{side}"))],
                          side=side)[0] for side in ("a", "b")]

    def check_identity(self, pair: Any) -> None:
        """任务各阶段重新核实身份；盘符更新必须先经页面确认保存。"""
        for side in ("a", "b"):
            saved = getattr(pair, f"identity_{side}")
            actual = self.call("identity", getattr(pair, f"path_{side}"), side=side)
            if (not saved or actual["volume"] != saved["volume"]
                    or actual.get("serial") != saved.get("serial")):
                raise IOInterrupted(f"{side.upper()} 侧硬盘身份不符，请重新确认连接。")
