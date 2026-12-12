@echo off
setlocal
cd /d "%~dp0"

rem 记录并切换控制台代码页：本文件是 UTF-8 无 BOM，中文系统 cmd 默认 936(GBK) 会乱码
for /f "tokens=2 delims=:. " %%a in ('chcp') do set "_OLDCP=%%a"
chcp 65001 >nul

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
chcp %_OLDCP% >nul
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
    chcp %_OLDCP% >nul
    pause
    exit /b 1
)
chcp %_OLDCP% >nul
endlocal
exit /b 0
