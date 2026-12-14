@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo   BrotherPrintShell - 清理旧版残留 / 卸载助手
echo ============================================
echo.
echo [1/3] 正在停止所有运行中的 BrotherPrintShell 进程...
taskkill /f /im BrotherPrintShell.exe >nul 2>nul
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and $_.CommandLine -match 'brother_print_shell\.py' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>nul
echo       已完成进程清理。

echo.
echo [2/3] 清理当前目录旧配置与桌面快捷方式（不删除扫描图片）...
if exist "%~dp0config.json" del /f /q "%~dp0config.json"
if exist "%~dp0history.json" del /f /q "%~dp0history.json"
if exist "%USERPROFILE%\Desktop\BrotherPrintShell.lnk" del /f /q "%USERPROFILE%\Desktop\BrotherPrintShell.lnk"
echo       已完成配置与快捷方式清理。

echo.
echo [3/3] 扫描桌面与下载目录中其他旧版 BrotherPrintShell 文件夹/EXE...
powershell -NoProfile -Command "$cur=(Get-Location).Path.TrimEnd('\'); $targets=@(); foreach($root in @("$env:USERPROFILE\Desktop","$env:USERPROFILE\Downloads")){ if(Test-Path $root){ Get-ChildItem -Path $root -Filter 'BrotherPrintShell*' -ErrorAction SilentlyContinue | Where-Object { $_.FullName.TrimEnd('\') -ne $cur } | ForEach-Object { $targets += $_ } } }; if($targets.Count -eq 0){ Write-Host '       未发现其他旧版残留文件。' } else { Write-Host '       发现以下旧版文件/目录：'; $targets | ForEach-Object { Write-Host ('         - ' + $_.FullName) }; $ans = Read-Host '       是否删除以上旧版文件？输入 Y 确认，其他键跳过'; if($ans -ieq 'Y'){ $targets | ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue }; Write-Host '       已清理选定旧版。' } else { Write-Host '       已跳过，未删除任何文件。' } }"
echo.
echo 清理完成！如需彻底卸载本程序，直接删除当前整个文件夹即可（绿色免安装，不写注册表）。
pause
