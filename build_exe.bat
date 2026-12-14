@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo   Brother DCP-L2548DW 打印助手 - 一键打包 EXE
echo ============================================
where python >nul 2>nul || (echo [错误] 未检测到 Python 3.9+ & pause & exit /b 1)

echo [1/3] 正在关闭旧版后台进程并清理旧构建...
taskkill /f /im BrotherPrintShell.exe >nul 2>nul
if exist build rmdir /s /q build
if exist dist\BrotherPrintShell.exe del /f /q dist\BrotherPrintShell.exe

set ADDDATA=
set HASDRV=0
dir /s /b driver\*.inf >nul 2>nul && set HASDRV=1
if %HASDRV%==1 (echo [信息] 检测到驱动，将一并打包进 EXE) else (echo [提示] driver 文件夹无 .inf，将打包轻量单文件版)
if %HASDRV%==1 set ADDDATA=--add-data "driver;driver"

echo [2/3] 检查 PyInstaller...
python -m pip install -U pyinstaller -i https://pypi.tuna.tsinghua.edu.cn/simple || python -m pip install -U pyinstaller

echo [3/3] 正在打包单文件 EXE...
python -m PyInstaller --onefile --noconsole --name "BrotherPrintShell" %ADDDATA% brother_print_shell.py
if %errorlevel% equ 0 (
  echo.
  echo [成功] 已生成单文件：dist\BrotherPrintShell.exe
  echo [提示] 启动新版会自动关闭旧版后台进程；发给同事只需复制这 1 个 EXE 文件即可（无需 Python）。
) else (
  echo [错误] 打包失败
)
pause
