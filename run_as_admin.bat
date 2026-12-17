@echo off
setlocal
cd /d "%~dp0"

rem 本脚本使用 GBK 编码和 CRLF 换行，兼容 Windows 中文命令行。

rem 以管理员身份启动：smartctl 需要管理员权限才能读取错误日志、自检日志与容量等识别信息。
rem 属性数据本身在普通权限下也能读，所以 run.bat 也可用，只是数据少一部分。
set "PYEXE=%~dp0.venv\Scripts\python.exe"

rem 关键：.venv 存在 != 依赖装好了，自检不过就别提权启动，否则 pythonw 会静默闪退
if not exist "%PYEXE%" goto :need_init
"%PYEXE%" -c "import PySide6, pyqtgraph" >nul 2>&1
if errorlevel 1 goto :need_init
goto :launch

:need_init
echo [DiskSentinel] 环境未就绪：请先双击 run.bat 运行一次，完成初始化后再使用本脚本。
pause
exit /b 1

:launch
rem 提权运行 pythonw（无控制台窗口），异常会写入 data\logs\error.log 并弹窗提示
set "GUIEXE=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%GUIEXE%" set "GUIEXE=%PYEXE%"

powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; try { Start-Process -FilePath '%GUIEXE%' -ArgumentList 'main.py' -Verb RunAs -WorkingDirectory '%~dp0' -ErrorAction Stop } catch { Write-Host $_.Exception.Message; exit 1 }"
if errorlevel 1 (
    echo.
    echo 提权启动失败：请在 UAC 提示中点击「是」，或改用 run.bat 以普通权限启动。
    pause
    exit /b 1
)
endlocal
exit /b 0
