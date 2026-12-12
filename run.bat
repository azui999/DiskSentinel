@echo off
setlocal
cd /d "%~dp0"

rem 记录并切换控制台代码页：本文件是 UTF-8 无 BOM，中文系统 cmd 默认 936(GBK) 会乱码
for /f "tokens=2 delims=:. " %%a in ('chcp') do set "_OLDCP=%%a"
chcp 65001 >nul

set "PYEXE=%~dp0.venv\Scripts\python.exe"
rem 国内镜像加速首次安装（实测华为云最快，清华 403、阿里限速严重）；
rem 如需换源或走代理，可设置环境变量 DISKSENTINEL_PIP_INDEX
set "PIPMIRROR=https://repo.huaweicloud.com/repository/pypi/simple/"
if defined DISKSENTINEL_PIP_INDEX set "PIPMIRROR=%DISKSENTINEL_PIP_INDEX%"

rem 关键：.venv 存在 != 依赖装好了（pip 被中断过会留下空壳），先自检再决定是否初始化
call :check_deps
if errorlevel 1 (
    echo [DiskSentinel] 首次运行或依赖不完整，正在初始化环境，请稍候...
    call :make_venv
    if errorlevel 1 (
        echo.
        echo 创建失败：本机没有可用的 Python 3.12 或更高版本。
        echo 请先安装 Python：https://www.python.org/downloads/
        echo 安装时勾选 "Add python.exe to PATH"，然后重新双击本文件。
        chcp %_OLDCP% >nul
        pause
        exit /b 1
    )
    echo [DiskSentinel] 正在安装依赖 PySide6 / pyqtgraph，首次需要几分钟...
    "%PYEXE%" -m pip install -r requirements.txt -i "%PIPMIRROR%" --disable-pip-version-check
    if errorlevel 1 (
        echo.
        echo 依赖安装失败，请检查网络后重新双击本文件。
        echo 如需更换源，先设置环境变量 DISKSENTINEL_PIP_INDEX 再重试。
        chcp %_OLDCP% >nul
        pause
        exit /b 1
    )
    call :check_deps
    if errorlevel 1 (
        echo.
        echo 依赖安装后仍无法导入，请把上方的 pip 输出反馈给开发者。
        chcp %_OLDCP% >nul
        pause
        exit /b 1
    )
    echo [DiskSentinel] 依赖就绪，正在启动...
)

rem 优先 pythonw（无控制台窗口）。异常都会写入 data\logs\error.log 并弹窗提示，
rem 所以不需要保留黑色控制台；cmd 框一闪而过是正常的。
set "GUIEXE=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%GUIEXE%" set "GUIEXE=%PYEXE%"
start "" "%GUIEXE%" main.py
chcp %_OLDCP% >nul
endlocal
exit /b 0

:check_deps
if not exist "%PYEXE%" exit /b 1
"%PYEXE%" -c "import PySide6, pyqtgraph" >nul 2>&1
exit /b %errorlevel%

:make_venv
rem 依次尝试：标准 py launcher(-3) → 不带版本的 py(uv 等自定义注册) → py -3.12 → PATH 里的 python
rem 每个候选先校验版本 >= 3.12，避免用低版本 Python 建出跑不动的虚拟环境。
rem 注意：python -3 -m venv 是错的，python.exe 没有 -3 选项。
for %%C in ("py -3" "py" "py -3.12" "python") do (
    %%~C -c "import sys;sys.exit(0 if sys.version_info>=(3,12) else 1)" >nul 2>&1
    if not errorlevel 1 (
        %%~C -m venv .venv >nul 2>&1
        if exist "%PYEXE%" exit /b 0
    )
)
exit /b 1
