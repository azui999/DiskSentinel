"""DiskSentinel 入口。

用法：
    python main.py        （或直接双击 run.bat）

需要管理员权限才能读取 SMART 错误日志与自检日志；
若用普通权限启动，属性数据仍可正常读取，程序会在界面中提示。
"""
from __future__ import annotations

import sys
import traceback
import threading
from datetime import datetime
from pathlib import Path

def _error_log_path() -> Path:
    """只用标准库定位日志，保证 PySide6 / app 导入失败时也能落盘。"""
    return Path(__file__).resolve().parent / "data" / "logs" / "error.log"


def _install_excepthook() -> None:
    """双击 bat 启动时看不到控制台，未捕获异常必须落盘并弹窗，否则就是"闪退"。

    必须在所有第三方 / 项目导入之前安装，否则顶层 import 失败时钩子还没生效。
    弹窗走 Windows 原生 MessageBox，不依赖 Qt（Qt 可能正是导入失败的那个）。
    """

    def hook(exc_type, exc, tb) -> None:  # noqa: ANN001
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        try:
            from app.runtime_log import get_logger
            get_logger().error("未捕获的程序异常", exc_info=(exc_type, exc, tb))
        except Exception:
            # 项目模块导入失败时，继续使用下面的标准库日志兜底。
            pass
        log = _error_log_path()
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a", encoding="utf-8") as handle:
                handle.write(f"\n[{datetime.now().isoformat(timespec='seconds')}]\n{text}\n")
        except OSError:
            pass
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                0,
                f"{text[-1500:]}\n\n详细信息已写入：\n{log}",
                "DiskSentinel 程序异常",
                0x10,  # MB_ICONERROR
            )
        except Exception:  # noqa: BLE001
            pass

    sys.excepthook = hook

    def thread_hook(args) -> None:
        """普通 Python 后台线程的未捕获异常也保留堆栈。"""
        from app.runtime_log import get_logger
        get_logger().error("线程异常：%s", args.thread.name if args.thread else "未知线程",
                           exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    threading.excepthook = thread_hook


_install_excepthook()


def main() -> int:
    from app.runtime_log import get_logger
    get_logger().info("程序启动")
    # 磁盘读取子进程只需标准库，避免启动子进程时加载整套界面与图形资源。
    from PySide6.QtGui import QFont, QIcon
    from PySide6.QtWidgets import QApplication, QMessageBox
    from app.store import StoreIndexError
    from app.ui import theme
    from app.ui.main_window import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("DiskSentinel")
    app.setApplicationDisplayName("磁盘哨兵")
    # 应用图标统一用于主窗口及其弹窗，路径相对入口文件定位。
    icon_path = Path(__file__).resolve().parent / "app" / "assets" / "disksentinel.png"
    app.setWindowIcon(QIcon(str(icon_path)))
    app.setStyle("Fusion")

    font = QFont("Microsoft YaHei UI", 9)
    font.setStyleHint(QFont.SansSerif)
    app.setFont(font)
    app.setStyleSheet(theme.QSS)

    try:
        window = MainWindow()
    except StoreIndexError as exc:
        # 初始化期间发现损坏索引时直接解释恢复方式，不启动会覆盖旧档案的空白界面。
        get_logger().error("启动时硬盘档案索引不可用：%s", exc)
        QMessageBox.critical(None, "硬盘档案索引不可用", str(exc))
        return 1
    window.show()
    result = app.exec()
    get_logger().info("程序退出 code=%s", result)
    return result


if __name__ == "__main__":
    # Windows 子进程执行磁盘读取；打包后也必须先识别子进程入口。
    from multiprocessing import freeze_support
    freeze_support()
    sys.exit(main())
