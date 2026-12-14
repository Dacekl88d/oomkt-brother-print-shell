# BrotherPrintShell (Windows & macOS)

面向 Brother DCP-L2548DW（兼容常见办公打印机）的轻量化桌面打印、发票 300DPI 两拼、免驱扫描与复印工具。纯 Python 3 标准库实现，零第三方依赖，零 SNMP 探测，仅在本地 `127.0.0.1` 运行。

## 快速开始

- **Windows**：双击 `run.bat` 立即使用；如需打包单文件 `.exe` 发给同事，双击 `build_exe.bat` 即可生成 `dist/BrotherPrintShell.exe`。
- **macOS**：双击 `run_mac.command`（或在终端运行 `python3 brother_print_shell.py`），自动走 macOS 原生 CUPS 打印队列，同时支持局域网 eSCL 免驱扫描与 IPP 直打。

## GitHub 协作与自动编 EXE

- `.gitignore` 已默认忽略 `config.json`、`history.json` 与 `scans/`，不会把公司内网 IP 或个人打印记录推到仓库。
- 推送到 GitHub `main` 分支后，`.github/workflows/build-exe.yml` 会自动在云端 Windows 环境编译出 `BrotherPrintShell.exe`（在仓库 Actions 页面直接下载）。
