#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BrotherPrintShell v4.0 - Apple Flagship Print Studio for Brother DCP-L2548DW (Windows)
纯 Python 标准库实现，零第三方运行依赖：
- 原生 Win32 GDI + DEVMODEW 硬件打印引擎（winspool.drv + gdi32.dll StretchDIBits）
  * 彻底告别 Edge PrintTo / mspaint / notepad 失效问题，点击即刻进入硬件打印队列
  * 真正写入硬件 DEVMODE（份数、长/短边自动双面、纸张尺寸、纵横向、逐份、质量）
  * 支持一键唤起 Brother 官方驱动高级属性窗口（DocumentPropertiesW）
- 自由可视化排版引擎（所见即所得 Canvas 渲染 + PDF.js 多页解析 + Windows WinRT 离线兜底）
  * 鼠标拖拽定位、20%-300% 自由缩放、四边独立/同步页边距、任意旋转与镜像
  * 黑白激光画质精调（一键去灰底漂白、亮度、对比度、高对比文档 / 照片网点抖动）
  * 1/2/4/6/9 合 1 拼版、页码筛选（全部/奇数/偶数/自定义范围/单页勾选）、倒序出纸
  * 自定义文字水印（平铺/居中/角度/透明度）与自动页脚
- 原生 Win32 EnumPrintersW 毫秒级识别本机打印机 + 多网卡 IPP 局域网扫描 + WIA 扫描
"""

import ctypes
import gzip
import http.client
import http.server
import ipaddress
import json
import mimetypes
import os
import platform
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

APP_NAME = "BrotherPrintShell"
APP_VERSION = "4.0.0"
DEFAULT_PRINTER_NAME = "Brother DCP-L2548DW"
DEFAULT_IPP_PATH = "/ipp/print"
DEFAULT_PORT = 18548

IS_WINDOWS = platform.system().lower() == "windows"
IS_MAC = platform.system().lower() == "darwin"
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get_app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


APP_DIR = get_app_dir()
CONFIG_FILE = APP_DIR / "config.json"
HISTORY_FILE = APP_DIR / "history.json"
DEFAULT_SCAN_DIR = APP_DIR / "scans"
DEFAULT_SCAN_DIR.mkdir(parents=True, exist_ok=True)


def load_config() -> dict:
    default = {
        "mode": "windows",
        "printer_ip": "",
        "ipp_port": 631,
        "ipp_path": DEFAULT_IPP_PATH,
        "windows_printer": DEFAULT_PRINTER_NAME,
        "scan_dir": str(DEFAULT_SCAN_DIR),
        "theme": "light",
        "initialized": False,
    }
    if CONFIG_FILE.exists():
        try:
            default.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    return default


def save_config(cfg: dict) -> None:
    try:
        CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def load_history() -> list:
    if HISTORY_FILE.exists():
        try:
            data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []


def append_history(entry: dict) -> None:
    hist = load_history()
    hist.insert(0, entry)
    hist = hist[:100]
    try:
        HISTORY_FILE.write_text(json.dumps(hist, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


# =============================================================================
# 1. 原生 Win32 winspool.drv & gdi32.dll 硬件打印引擎
# =============================================================================

WIN32_STATUS_MAP = {
    0x00000000: "就绪",
    0x00000001: "已暂停",
    0x00000002: "错误",
    0x00000010: "卡纸",
    0x00000020: "缺纸",
    0x00000080: "离线",
    0x00000400: "正在打印",
    0x00020000: "碳粉偏低",
    0x00040000: "无碳粉",
    0x00400000: "机盖未关",
}

DM_OUT_BUFFER = 2
DM_IN_PROMPT = 4
DM_IN_BUFFER = 8

DM_ORIENTATION = 0x00000001
DM_PAPERSIZE = 0x00000002
DM_COPIES = 0x00000100
DM_PRINTQUALITY = 0x00000400
DM_COLOR = 0x00000800
DM_DUPLEX = 0x00001000
DM_COLLATE = 0x00008000

PAPER_SIZE_MAP = {
    "iso_a4_210x297mm": 9,       # DMPAPER_A4
    "iso_a5_148x210mm": 11,      # DMPAPER_A5
    "jis_b5_182x257mm": 13,      # DMPAPER_B5
    "na_letter_8.5x11in": 1,     # DMPAPER_LETTER
    "na_legal_8.5x14in": 5,      # DMPAPER_LEGAL
}


class DEVMODEW_HEAD(ctypes.Structure):
    """Windows Unicode DEVMODEW 前 102 字节固定头（32/64 位通用，使用 uint16 保证 UTF-16 宽度）。"""
    _fields_ = [
        ("dmDeviceName", ctypes.c_uint16 * 32),
        ("dmSpecVersion", ctypes.c_uint16),
        ("dmDriverVersion", ctypes.c_uint16),
        ("dmSize", ctypes.c_uint16),
        ("dmDriverExtra", ctypes.c_uint16),
        ("dmFields", ctypes.c_uint32),
        ("dmOrientation", ctypes.c_int16),
        ("dmPaperSize", ctypes.c_int16),
        ("dmPaperLength", ctypes.c_int16),
        ("dmPaperWidth", ctypes.c_int16),
        ("dmScale", ctypes.c_int16),
        ("dmCopies", ctypes.c_int16),
        ("dmDefaultSource", ctypes.c_int16),
        ("dmPrintQuality", ctypes.c_int16),
        ("dmColor", ctypes.c_int16),
        ("dmDuplex", ctypes.c_int16),
        ("dmYResolution", ctypes.c_int16),
        ("dmTTOption", ctypes.c_int16),
        ("dmCollate", ctypes.c_int16),
    ]


def _describe_win_port(port: str) -> str:
    p = (port or "").upper()
    if p.startswith("USB"):
        return "USB 本地直连"
    if p.startswith("WSD"):
        return "Windows WSD"
    if re.search(r"\d+\.\d+\.\d+\.\d+", p) or p.startswith("IP_"):
        return "TCP/IP 端口"
    if "PORTPROMPT" in p or "FILE:" in p or "SHRFAX" in p or "NUL" in p:
        return "虚拟端口"
    return f"本地端口 ({port})" if port else "本地端口"


def _decode_win32_status(status_bits: int) -> str:
    if status_bits == 0:
        return "就绪"
    labels = [text for bit, text in WIN32_STATUS_MAP.items() if bit and (status_bits & bit)]
    return " / ".join(labels) if labels else f"状态 0x{status_bits:x}"


def win32_enum_printers() -> list:
    if not IS_WINDOWS:
        return cups_list_printers()
    try:
        from ctypes import wintypes

        class PRINTER_INFO_2W(ctypes.Structure):
            _fields_ = [
                ("pServerName", wintypes.LPWSTR),
                ("pPrinterName", wintypes.LPWSTR),
                ("pShareName", wintypes.LPWSTR),
                ("pPortName", wintypes.LPWSTR),
                ("pDriverName", wintypes.LPWSTR),
                ("pComment", wintypes.LPWSTR),
                ("pLocation", wintypes.LPWSTR),
                ("pDevMode", ctypes.c_void_p),
                ("pSepFile", wintypes.LPWSTR),
                ("pPrintProcessor", wintypes.LPWSTR),
                ("pDatatype", wintypes.LPWSTR),
                ("pParameters", wintypes.LPWSTR),
                ("pSecurityDescriptor", ctypes.c_void_p),
                ("Attributes", wintypes.DWORD),
                ("Priority", wintypes.DWORD),
                ("DefaultPriority", wintypes.DWORD),
                ("StartTime", wintypes.DWORD),
                ("UntilTime", wintypes.DWORD),
                ("Status", wintypes.DWORD),
                ("cJobs", wintypes.DWORD),
                ("AveragePPM", wintypes.DWORD),
            ]

        winspool = ctypes.WinDLL("winspool.drv", use_last_error=True)
        EnumPrintersW = winspool.EnumPrintersW
        EnumPrintersW.argtypes = [
            wintypes.DWORD, wintypes.LPWSTR, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        ]
        EnumPrintersW.restype = wintypes.BOOL

        flags = 0x00000002 | 0x00000004
        needed = wintypes.DWORD(0)
        returned = wintypes.DWORD(0)
        EnumPrintersW(flags, None, 2, None, 0, ctypes.byref(needed), ctypes.byref(returned))
        if needed.value == 0:
            return []

        buf = ctypes.create_string_buffer(needed.value)
        if not EnumPrintersW(flags, None, 2, buf, needed.value, ctypes.byref(needed), ctypes.byref(returned)):
            return []

        arr = ctypes.cast(buf, ctypes.POINTER(PRINTER_INFO_2W))
        result = []
        for i in range(returned.value):
            p = arr[i]
            name = p.pPrinterName or ""
            port = p.pPortName or ""
            driver = p.pDriverName or ""
            is_offline = bool(p.Attributes & 0x00000400)
            result.append({
                "Name": name,
                "PortName": port,
                "PortType": _describe_win_port(port),
                "DriverName": driver,
                "PrinterStatus": "脱机" if is_offline else _decode_win32_status(p.Status),
                "Jobs": int(p.cJobs),
                "Offline": is_offline,
            })

        result.sort(key=lambda x: (0 if ("brother" in x["Name"].lower() or "2548" in x["Name"].lower()) else 1, x["Name"]))
        return result
    except Exception:
        return []


def _bind_win32_print_apis():
    from ctypes import wintypes
    winspool = ctypes.WinDLL("winspool.drv", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32.dll", use_last_error=True)

    winspool.OpenPrinterW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    winspool.OpenPrinterW.restype = wintypes.BOOL
    winspool.ClosePrinter.argtypes = [ctypes.c_void_p]
    winspool.ClosePrinter.restype = wintypes.BOOL
    winspool.DocumentPropertiesW.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, wintypes.LPWSTR,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
    ]
    winspool.DocumentPropertiesW.restype = ctypes.c_long

    gdi32.CreateDCW.argtypes = [wintypes.LPWSTR, wintypes.LPWSTR, wintypes.LPWSTR, ctypes.c_void_p]
    gdi32.CreateDCW.restype = ctypes.c_void_p
    gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.GetDeviceCaps.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdi32.GetDeviceCaps.restype = ctypes.c_int
    gdi32.SetStretchBltMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    gdi32.SetStretchBltMode.restype = ctypes.c_int
    gdi32.StartDocW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.StartDocW.restype = ctypes.c_int
    gdi32.EndDoc.argtypes = [ctypes.c_void_p]
    gdi32.EndDoc.restype = ctypes.c_int
    gdi32.AbortDoc.argtypes = [ctypes.c_void_p]
    gdi32.AbortDoc.restype = ctypes.c_int
    gdi32.StartPage.argtypes = [ctypes.c_void_p]
    gdi32.StartPage.restype = ctypes.c_int
    gdi32.EndPage.argtypes = [ctypes.c_void_p]
    gdi32.EndPage.restype = ctypes.c_int
    gdi32.StretchDIBits.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint32,
    ]
    gdi32.StretchDIBits.restype = ctypes.c_int
    return winspool, gdi32


def win32_open_driver_properties(printer_name: str) -> tuple:
    """唤起 Brother 原生驱动属性窗口（省墨模式、静音模式、纸盒设置等）。"""
    if not IS_WINDOWS:
        return (False, "仅支持 Windows 系统")
    if not printer_name:
        return (False, "请先选择打印机")
    try:
        subprocess.Popen(["rundll32.exe", "printui.dll,PrintUIEntry", "/e", "/n", printer_name])
        return (True, f"已打开 {printer_name} 驱动首选项窗口")
    except Exception as e:
        return (False, f"打开驱动属性失败: {e}")


def win32_print_bmp_pages(
    printer_name: str,
    bmp_pages: list,
    doc_name: str = "BrotherPrintShell",
    copies: int = 1,
    sides: str = "one-sided",
    orientation: int = 3,
    media: str = "iso_a4_210x297mm",
    quality: int = 4,
    collate: bool = True,
) -> tuple:
    """
    核心硬件直打引擎：通过 Win32 DocumentPropertiesW 写入真实 DEVMODEW 参数，
    再通过 GDI StartDocW / StartPage / StretchDIBits 将 24-bit BMP 页面直接送入打印机。
    """
    if not IS_WINDOWS:
        return (False, "Win32 GDI 打印仅支持 Windows 系统")
    if not printer_name:
        return (False, "未指定打印机名称")
    if not bmp_pages:
        return (False, "没有可打印的页面数据")

    from ctypes import wintypes

    class DOCINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_int),
            ("lpszDocName", wintypes.LPWSTR),
            ("lpszOutput", wintypes.LPWSTR),
            ("lpszDatatype", wintypes.LPWSTR),
            ("fwType", wintypes.DWORD),
        ]

    winspool, gdi32 = _bind_win32_print_apis()
    hPrinter = ctypes.c_void_p()
    if not winspool.OpenPrinterW(printer_name, ctypes.byref(hPrinter), None):
        err = ctypes.get_last_error()
        return (False, f"无法打开打印机「{printer_name}」(Win32 错误 {err})，请检查驱动名称")

    hdc = None
    doc_started = False
    try:
        needed = winspool.DocumentPropertiesW(None, hPrinter, printer_name, None, None, 0)
        devmode_buf = None
        if needed > 0:
            devmode_buf = ctypes.create_string_buffer(needed)
            if winspool.DocumentPropertiesW(None, hPrinter, printer_name, devmode_buf, None, DM_OUT_BUFFER) >= 0:
                dm = ctypes.cast(devmode_buf, ctypes.POINTER(DEVMODEW_HEAD)).contents
                dm.dmFields |= (DM_ORIENTATION | DM_PAPERSIZE | DM_COPIES | DM_DUPLEX | DM_COLLATE | DM_COLOR)
                dm.dmOrientation = 2 if int(orientation) == 4 else 1
                dm.dmPaperSize = PAPER_SIZE_MAP.get(media, 9)
                dm.dmCopies = max(1, min(99, int(copies)))
                dm.dmCollate = 1 if collate else 0
                dm.dmColor = 1  # DMCOLOR_MONOCHROME
                if sides == "two-sided-long-edge":
                    dm.dmDuplex = 2  # DMDUP_VERTICAL
                elif sides == "two-sided-short-edge":
                    dm.dmDuplex = 3  # DMDUP_HORIZONTAL
                else:
                    dm.dmDuplex = 1  # DMDUP_SIMPLEX
                if quality in (3, 4, 5):
                    dm.dmFields |= DM_PRINTQUALITY
                    dm.dmPrintQuality = -1 if quality == 3 else (-4 if quality == 5 else -3)
                winspool.DocumentPropertiesW(None, hPrinter, printer_name, devmode_buf, devmode_buf, DM_IN_BUFFER | DM_OUT_BUFFER)
            else:
                devmode_buf = None

        hdc = gdi32.CreateDCW("WINSPOOL", printer_name, None, devmode_buf)
        if not hdc:
            err = ctypes.get_last_error()
            return (False, f"CreateDCW 失败 (Win32 错误 {err})，打印机可能未安装或脱机")

        phys_w = gdi32.GetDeviceCaps(hdc, 8)   # HORZRES
        phys_h = gdi32.GetDeviceCaps(hdc, 10)  # VERTRES
        if phys_w <= 0 or phys_h <= 0:
            return (False, "无法获取打印机物理分辨率")

        di = DOCINFOW()
        di.cbSize = ctypes.sizeof(DOCINFOW)
        di.lpszDocName = doc_name[:120]
        di.lpszOutput = None
        di.lpszDatatype = None
        di.fwType = 0

        job_id = gdi32.StartDocW(hdc, ctypes.byref(di))
        if job_id <= 0:
            err = ctypes.get_last_error()
            return (False, f"StartDocW 启动任务失败 (Win32 错误 {err})")
        doc_started = True

        gdi32.SetStretchBltMode(hdc, 4)  # HALFTONE
        printed_pages = 0
        for bmp in bmp_pages:
            if len(bmp) < 54 or bmp[:2] != b"BM":
                continue
            bf_off_bits = struct.unpack_from("<I", bmp, 10)[0]
            bi_w, bi_h = struct.unpack_from("<ii", bmp, 18)
            if bi_w <= 0 or bi_h == 0 or bf_off_bits >= len(bmp):
                continue
            bmi_buf = ctypes.create_string_buffer(bmp[14:bf_off_bits])
            pix_buf = ctypes.create_string_buffer(bmp[bf_off_bits:])

            if gdi32.StartPage(hdc) <= 0:
                err = ctypes.get_last_error()
                return (False, f"StartPage 第 {printed_pages + 1} 页失败 (Win32 错误 {err})")

            src_h = abs(bi_h)
            res = gdi32.StretchDIBits(
                hdc, 0, 0, phys_w, phys_h,
                0, 0, bi_w, src_h,
                pix_buf, bmi_buf, 0, 0x00CC0020,
            )
            if res <= 0:
                err = ctypes.get_last_error()
                gdi32.EndPage(hdc)
                return (False, f"StretchDIBits 写入图像失败 (Win32 错误 {err})")

            gdi32.EndPage(hdc)
            printed_pages += 1

        gdi32.EndDoc(hdc)
        doc_started = False
        return (True, f"已直发硬件队列（任务 #{job_id}，共 {printed_pages} 页 × {copies} 份）")
    except Exception as e:
        if doc_started and hdc:
            try:
                gdi32.AbortDoc(hdc)
            except Exception:
                pass
        return (False, f"Win32 打印异常: {e}")
    finally:
        if hdc:
            try:
                gdi32.DeleteDC(hdc)
            except Exception:
                pass
        try:
            winspool.ClosePrinter(hPrinter)
        except Exception:
            pass


def generate_test_page_bmp(width: int = 1240, height: int = 1754) -> bytes:
    """纯 Python 生成 150 DPI A4 24-bit 激光测试页 BMP（带边框、十字准星与灰度色阶）。"""
    row_stride = (width * 3 + 3) & ~3
    img_size = row_stride * height
    buf = bytearray(b"\xff" * img_size)

    def fill_rect(x0, y0, x1, y1, gray):
        x0, x1 = max(0, x0), min(width, x1)
        y0, y1 = max(0, y0), min(height, y1)
        if x0 >= x1 or y0 >= y1:
            return
        row_bytes = bytes([gray, gray, gray]) * (x1 - x0)
        for y in range(y0, y1):
            # bottom-up DIB
            by = height - 1 - y
            off = by * row_stride + x0 * 3
            buf[off:off + len(row_bytes)] = row_bytes

    # Outer precision frame
    fill_rect(80, 80, width - 80, 92, 20)
    fill_rect(80, height - 92, width - 80, height - 80, 20)
    fill_rect(80, 80, 92, height - 80, 20)
    fill_rect(width - 92, 80, width - 80, height - 80, 20)

    # Top dark header band
    fill_rect(120, 140, width - 120, 260, 25)
    fill_rect(150, 185, 520, 215, 245)

    # Calibration grayscale ramp (10 steps)
    step_w = (width - 280) // 10
    for i in range(10):
        g = int(i * 255 / 9)
        fill_rect(140 + i * step_w, 340, 140 + (i + 1) * step_w - 8, 480, g)

    # Resolution & sharpness bars
    for i in range(0, 400, 16):
        fill_rect(140, 560 + i, width - 140, 560 + i + 6, 30)

    # Center alignment crosshair
    cx, cy = width // 2, 1220
    fill_rect(cx - 220, cy - 3, cx + 220, cy + 3, 20)
    fill_rect(cx - 3, cy - 220, cx + 3, cy + 220, 20)
    fill_rect(cx - 120, cy - 120, cx + 120, cy - 114, 40)
    fill_rect(cx - 120, cy + 114, cx + 120, cy + 120, 40)
    fill_rect(cx - 120, cy - 120, cx - 114, cy + 120, 40)
    fill_rect(cx + 114, cy - 120, cx + 120, cy + 120, 40)

    # Footer bar
    fill_rect(140, height - 180, width - 140, height - 174, 80)

    file_size = 54 + img_size
    bfh = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    bih = struct.pack("<IIIHHIIIIII", 40, width, height, 1, 24, 0, img_size, 5906, 5906, 0, 0)
    return bfh + bih + bytes(buf)


def win_rasterize_pdf_to_bmps(pdf_path: Path, out_dir: Path, dpi_width: int = 1654) -> list:
    """离线兜底：调用 Windows 10/11 系统内置 WinRT Windows.Data.Pdf 将 PDF 渲染为 24-bit BMP。"""
    if not IS_WINDOWS:
        return []
    safe_pdf = str(pdf_path).replace("'", "''")
    safe_out = str(out_dir).replace("'", "''")
    ps = f"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
Add-Type -AssemblyName System.Drawing
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' }})[0]
Function Await($WinRtTask, $ResultType) {{
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}}
$asTaskAction = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction' }})[0]
Function AwaitAction($WinRtTask) {{
    $netTask = $asTaskAction.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
}}
[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime] | Out-Null
[Windows.Data.Pdf.PdfDocument,Windows.Data.Pdf,ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime] | Out-Null
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync('{safe_pdf}')) ([Windows.Storage.StorageFile])
$pdf = Await ([Windows.Data.Pdf.PdfDocument]::LoadFromFileAsync($file)) ([Windows.Data.Pdf.PdfDocument])
for ($i = 0; $i -lt $pdf.PageCount; $i++) {{
    $page = $pdf.GetPage($i)
    $stream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
    $opts = New-Object Windows.Data.Pdf.PdfPageRenderOptions
    $opts.DestinationWidth = {int(dpi_width)}
    AwaitAction ($page.RenderToStreamAsync($stream, $opts))
    $netStream = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($stream)
    $img = [System.Drawing.Image]::FromStream($netStream)
    $bmp = New-Object System.Drawing.Bitmap($img.Width, $img.Height, [System.Drawing.Imaging.PixelFormat]::Format24bppRgb)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.Clear([System.Drawing.Color]::White)
    $g.DrawImage($img, 0, 0, $img.Width, $img.Height)
    $g.Dispose()
    $outPath = Join-Path '{safe_out}' ("page_{{0:D4}}.bmp" -f ($i + 1))
    $bmp.Save($outPath, [System.Drawing.Imaging.ImageFormat]::Bmp)
    $bmp.Dispose(); $img.Dispose(); $stream.Dispose(); $page.Dispose()
}}
Write-Output "OK:$($pdf.PageCount)"
"""
    code, out, _ = _run_ps(ps, timeout=60)
    if code == 0 and "OK:" in out:
        return [p.read_bytes() for p in sorted(out_dir.glob("page_*.bmp"))]
    return []


# =============================================================================
# 2. RFC 8011 IPP 协议核心
# =============================================================================

TAG_OPERATION_ATTRS = 0x01
TAG_JOB_ATTRS = 0x02
TAG_END_OF_ATTRS = 0x03
TAG_PRINTER_ATTRS = 0x04

TAG_INTEGER = 0x21
TAG_BOOLEAN = 0x22
TAG_ENUM = 0x23
TAG_OCTET_STRING = 0x30
TAG_RANGE_OF_INT = 0x33
TAG_TEXT_WITH_LANG = 0x35
TAG_NAME_WITH_LANG = 0x36
TAG_TEXT_WITHOUT_LANG = 0x41
TAG_NAME_WITHOUT_LANG = 0x42
TAG_KEYWORD = 0x44
TAG_URI = 0x45
TAG_URI_SCHEME = 0x46
TAG_CHARSET = 0x47
TAG_NATURAL_LANG = 0x48
TAG_MIME_MEDIA_TYPE = 0x49

OP_PRINT_JOB = 0x0002
OP_CANCEL_JOB = 0x0008
OP_GET_JOBS = 0x000A
OP_GET_PRINTER_ATTRS = 0x000B

PRINTER_STATE_MAP = {3: ("idle", "就绪"), 4: ("processing", "打印中"), 5: ("stopped", "已停止")}
JOB_STATE_MAP = {
    3: "排队中", 4: "暂停中", 5: "正在打印", 6: "已停止", 7: "已取消", 8: "已中止", 9: "已完成",
}


def _ipp_attr(tag: int, name: str, value_bytes: bytes) -> bytes:
    nb = name.encode("utf-8")
    return struct.pack(">BH", tag, len(nb)) + nb + struct.pack(">H", len(value_bytes)) + value_bytes


def _ipp_str(tag: int, name: str, value: str) -> bytes:
    return _ipp_attr(tag, name, value.encode("utf-8"))


def _ipp_int(tag: int, name: str, value: int) -> bytes:
    return _ipp_attr(tag, name, struct.pack(">i", int(value)))


def _ipp_range(name: str, lower: int, upper: int) -> bytes:
    return _ipp_attr(TAG_RANGE_OF_INT, name, struct.pack(">ii", int(lower), int(upper)))


def parse_page_ranges(expr: str) -> list:
    expr = (expr or "").strip()
    if not expr:
        return []
    ranges = []
    for part in expr.replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a_str, b_str = part.split("-", 1)
            a, b = int(a_str.strip()), int(b_str.strip())
            if a <= 0 or b <= 0 or a > b:
                raise ValueError(f"无效页码范围: {part}")
            ranges.append((a, b))
        else:
            p = int(part)
            if p <= 0:
                raise ValueError(f"无效页码: {part}")
            ranges.append((p, p))
    return ranges


def build_ipp_uri(ip: str, port: int = 631, path: str = DEFAULT_IPP_PATH) -> str:
    return f"ipp://{ip}:{port}{path}"


def build_http_url(ip: str, port: int = 631, path: str = DEFAULT_IPP_PATH) -> str:
    return f"http://{ip}:{port}{path}"


def build_get_printer_attributes(printer_uri: str, request_id: int = 1) -> bytes:
    body = bytearray()
    body += struct.pack(">BBHI", 2, 0, OP_GET_PRINTER_ATTRS, request_id)
    body += bytes([TAG_OPERATION_ATTRS])
    body += _ipp_str(TAG_CHARSET, "attributes-charset", "utf-8")
    body += _ipp_str(TAG_NATURAL_LANG, "attributes-natural-language", "zh-cn")
    body += _ipp_str(TAG_URI, "printer-uri", printer_uri)
    for i, attr in enumerate([
        "printer-name", "printer-make-and-model", "printer-state", "printer-state-reasons",
        "marker-names", "marker-levels", "marker-types", "queued-job-count", "sides-supported",
    ]):
        body += _ipp_str(TAG_KEYWORD, "requested-attributes" if i == 0 else "", attr)
    body += bytes([TAG_END_OF_ATTRS])
    return bytes(body)


def build_get_jobs(printer_uri: str, request_id: int = 2) -> bytes:
    body = bytearray()
    body += struct.pack(">BBHI", 2, 0, OP_GET_JOBS, request_id)
    body += bytes([TAG_OPERATION_ATTRS])
    body += _ipp_str(TAG_CHARSET, "attributes-charset", "utf-8")
    body += _ipp_str(TAG_NATURAL_LANG, "attributes-natural-language", "zh-cn")
    body += _ipp_str(TAG_URI, "printer-uri", printer_uri)
    body += _ipp_str(TAG_KEYWORD, "which-jobs", "not-completed")
    for i, attr in enumerate(["job-id", "job-name", "job-state", "job-originating-user-name"]):
        body += _ipp_str(TAG_KEYWORD, "requested-attributes" if i == 0 else "", attr)
    body += bytes([TAG_END_OF_ATTRS])
    return bytes(body)


def build_cancel_job(printer_uri: str, job_id: int, request_id: int = 3) -> bytes:
    body = bytearray()
    body += struct.pack(">BBHI", 2, 0, OP_CANCEL_JOB, request_id)
    body += bytes([TAG_OPERATION_ATTRS])
    body += _ipp_str(TAG_CHARSET, "attributes-charset", "utf-8")
    body += _ipp_str(TAG_NATURAL_LANG, "attributes-natural-language", "zh-cn")
    body += _ipp_str(TAG_URI, "printer-uri", printer_uri)
    body += _ipp_int(TAG_INTEGER, "job-id", job_id)
    body += bytes([TAG_END_OF_ATTRS])
    return bytes(body)


def build_print_job(
    printer_uri: str,
    file_bytes: bytes,
    job_name: str = "Document",
    mime_type: str = "application/pdf",
    copies: int = 1,
    sides: str = "one-sided",
    media: str = "iso_a4_210x297mm",
    quality: int = 4,
    orientation: int = 3,
    number_up: int = 1,
    collate: bool = True,
    page_ranges: list = None,
    request_id: int = 4,
) -> bytes:
    body = bytearray()
    body += struct.pack(">BBHI", 2, 0, OP_PRINT_JOB, request_id)
    body += bytes([TAG_OPERATION_ATTRS])
    body += _ipp_str(TAG_CHARSET, "attributes-charset", "utf-8")
    body += _ipp_str(TAG_NATURAL_LANG, "attributes-natural-language", "zh-cn")
    body += _ipp_str(TAG_URI, "printer-uri", printer_uri)
    body += _ipp_str(TAG_NAME_WITHOUT_LANG, "requesting-user-name", os.environ.get("USERNAME", "User"))
    body += _ipp_str(TAG_NAME_WITHOUT_LANG, "job-name", job_name[:120])
    body += _ipp_str(TAG_MIME_MEDIA_TYPE, "document-format", mime_type)

    body += bytes([TAG_JOB_ATTRS])
    body += _ipp_int(TAG_INTEGER, "copies", max(1, min(99, int(copies))))
    body += _ipp_str(TAG_KEYWORD, "sides", sides)
    body += _ipp_str(TAG_KEYWORD, "media", media)
    body += _ipp_int(TAG_ENUM, "print-quality", int(quality))
    body += _ipp_int(TAG_ENUM, "orientation-requested", int(orientation))
    if int(number_up) in (1, 2, 4, 6, 9):
        body += _ipp_int(TAG_INTEGER, "number-up", int(number_up))
    body += _ipp_str(TAG_KEYWORD, "sheet-collate", "collated" if collate else "uncollated")
    if page_ranges:
        for idx, (lo, hi) in enumerate(page_ranges):
            body += _ipp_range("page-ranges" if idx == 0 else "", lo, hi)
    body += bytes([TAG_END_OF_ATTRS])
    body += file_bytes
    return bytes(body)


def parse_ipp_response(raw: bytes) -> dict:
    if len(raw) < 8:
        raise ValueError("IPP 响应过短")
    major, minor, status_code, request_id = struct.unpack(">BBHI", raw[:8])
    pos, groups, current_group, last_name = 8, [], None, None
    while pos < len(raw):
        tag = raw[pos]; pos += 1
        if tag == TAG_END_OF_ATTRS:
            break
        if tag < 0x10:
            current_group = {"tag": tag, "attrs": {}}
            groups.append(current_group)
            last_name = None
            continue
        if pos + 2 > len(raw):
            break
        name_len = struct.unpack(">H", raw[pos:pos + 2])[0]; pos += 2
        name = raw[pos:pos + name_len].decode("utf-8", errors="replace"); pos += name_len
        if pos + 2 > len(raw):
            break
        val_len = struct.unpack(">H", raw[pos:pos + 2])[0]; pos += 2
        val_bytes = raw[pos:pos + val_len]; pos += val_len
        if name:
            last_name = name
        else:
            name = last_name or ""
        if tag in (TAG_INTEGER, TAG_ENUM) and len(val_bytes) == 4:
            val = struct.unpack(">i", val_bytes)[0]
        elif tag == TAG_BOOLEAN and len(val_bytes) == 1:
            val = bool(val_bytes[0])
        elif tag in (TAG_TEXT_WITH_LANG, TAG_NAME_WITH_LANG) and len(val_bytes) >= 4:
            ll = struct.unpack(">H", val_bytes[:2])[0]
            tl = struct.unpack(">H", val_bytes[2 + ll:4 + ll])[0]
            val = val_bytes[4 + ll:4 + ll + tl].decode("utf-8", errors="replace")
        elif tag in (TAG_TEXT_WITHOUT_LANG, TAG_NAME_WITHOUT_LANG, TAG_KEYWORD, TAG_URI, TAG_URI_SCHEME, TAG_CHARSET, TAG_NATURAL_LANG, TAG_MIME_MEDIA_TYPE, TAG_OCTET_STRING):
            val = val_bytes.decode("utf-8", errors="replace")
        else:
            val = val_bytes.hex()
        if current_group is not None and name:
            attrs = current_group["attrs"]
            if name in attrs:
                if not isinstance(attrs[name], list):
                    attrs[name] = [attrs[name]]
                attrs[name].append(val)
            else:
                attrs[name] = val
    return {"version": f"{major}.{minor}", "status_code": status_code, "ok": status_code < 0x0400, "request_id": request_id, "groups": groups}


def send_ipp_request(ip: str, port: int, path: str, payload: bytes, timeout: float = 8.0) -> dict:
    req = urllib.request.Request(
        build_http_url(ip, port, path), data=payload,
        headers={"Content-Type": "application/ipp", "Accept": "application/ipp"}, method="POST",
    )
    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
        return parse_ipp_response(resp.read())


def _as_list(v):
    return [] if v is None else (v if isinstance(v, list) else [v])


def ipp_get_status(ip: str, port: int = 631, path: str = DEFAULT_IPP_PATH) -> dict:
    uri = build_ipp_uri(ip, port, path)
    res = send_ipp_request(ip, port, path, build_get_printer_attributes(uri), timeout=5.0)
    attrs = {}
    for g in res["groups"]:
        if g["tag"] == TAG_PRINTER_ATTRS:
            attrs.update(g["attrs"])
    state_code, state_text = PRINTER_STATE_MAP.get(attrs.get("printer-state", 3), ("idle", "就绪"))
    m_names, m_levels = _as_list(attrs.get("marker-names")), _as_list(attrs.get("marker-levels"))
    markers = [{"name": str(m_names[i]), "level": int(m_levels[i]) if i < len(m_levels) and isinstance(m_levels[i], int) else -1} for i in range(len(m_names))]
    return {
        "online": True, "ip": ip, "web_url": f"http://{ip}",
        "name": str(attrs.get("printer-name", DEFAULT_PRINTER_NAME)),
        "model": str(attrs.get("printer-make-and-model", DEFAULT_PRINTER_NAME)),
        "state_code": state_code, "state_text": state_text,
        "reasons": [str(x) for x in _as_list(attrs.get("printer-state-reasons", "none"))],
        "queued_jobs": int(attrs.get("queued-job-count", 0) or 0),
        "markers": markers,
    }


def ipp_get_jobs(ip: str, port: int = 631, path: str = DEFAULT_IPP_PATH) -> list:
    uri = build_ipp_uri(ip, port, path)
    res = send_ipp_request(ip, port, path, build_get_jobs(uri), timeout=5.0)
    jobs = []
    for g in res["groups"]:
        if g["tag"] == TAG_JOB_ATTRS:
            a = g["attrs"]
            jobs.append({"id": a.get("job-id"), "name": str(a.get("job-name", "未命名任务")), "state": JOB_STATE_MAP.get(a.get("job-state", 3), "处理中"), "user": str(a.get("job-originating-user-name", "-"))})
    return jobs


def get_real_lan_ipv4s() -> list:
    ips = []
    if IS_WINDOWS:
        try:
            cf = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            out = subprocess.check_output(["ipconfig"], creationflags=cf).decode("gbk", errors="replace")
            for m in re.findall(r"(?:IPv4[^:\n]*|IP Address[^:\n]*):\s*(\d{1,3}(?:\.\d{1,3}){3})", out):
                ip_obj = ipaddress.IPv4Address(m)
                if ip_obj.is_private and not ip_obj.is_loopback and not m.startswith(("169.254.", "198.18.")):
                    if m not in ips:
                        ips.append(m)
        except Exception:
            pass
    if False:  # 已移除：不再连接外网探测本机 IP
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            if not ip.startswith(("127.", "169.254.", "198.18.")):
                ips.append(ip)
        except Exception:
            pass
    return ips


def get_driver_dir() -> Path:
    base = Path(getattr(sys, "_MEIPASS", APP_DIR))
    for d in (base / "driver", APP_DIR / "driver"):
        if d.exists() and any(d.rglob("*.inf")):
            return d
    return None


def bundled_driver_model() -> str:
    d = get_driver_dir()
    if not d:
        return ""
    names = []
    for inf in d.rglob("*.inf"):
        try:
            raw = inf.read_bytes()
            txt = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("latin-1")
        except Exception:
            continue
        names += re.findall(r'"(Brother [^"]*?DCP-L25[^"]*)"', txt)
    names.sort(key=lambda n: ("2548" not in n and "2540" not in n, len(n)))
    return names[0] if names else ""


def install_bundled_driver(ip: str = "") -> tuple:
    """离线安装包内置的 Brother 驱动，并创建 USB 或指定 IP 的打印队列（会弹 UAC）。"""
    if not IS_WINDOWS:
        return False, "仅支持 Windows"
    d = get_driver_dir()
    if not d:
        return False, "安装包里没有驱动（driver 文件夹为空）"
    model = bundled_driver_model()
    if not model:
        return False, "驱动 INF 中未找到 DCP-L25xx 型号"
    ip = (ip or "").strip()
    if ip:
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            return False, "IP 格式不对"
    log = Path(tempfile.gettempdir()) / "bps_driver_install.log"
    q = lambda s: s.replace("'", "''")
    ps = f"""
$ErrorActionPreference = 'Continue'
Start-Transcript -Path '{q(str(log))}' -Force | Out-Null
Get-ChildItem -Path '{q(str(d))}' -Filter *.inf -Recurse | ForEach-Object {{ pnputil /add-driver $_.FullName /install }}
Add-PrinterDriver -Name '{q(model)}'
$name = '{q(DEFAULT_PRINTER_NAME)}'
$ip = '{ip}'
if ($ip) {{
  $port = "IP_$ip"
  if (-not (Get-PrinterPort -Name $port -ErrorAction SilentlyContinue)) {{ Add-PrinterPort -Name $port -PrinterHostAddress $ip }}
  if (Get-Printer -Name $name -ErrorAction SilentlyContinue) {{ Set-Printer -Name $name -PortName $port -DriverName '{q(model)}' }}
  else {{ Add-Printer -Name $name -DriverName '{q(model)}' -PortName $port }}
}} else {{
  $usb = Get-PrinterPort | Where-Object {{ $_.Name -like 'USB*' }} | Select-Object -First 1
  if ($usb -and -not (Get-Printer -Name $name -ErrorAction SilentlyContinue)) {{ Add-Printer -Name $name -DriverName '{q(model)}' -PortName $usb.Name }}
}}
Stop-Transcript | Out-Null
"""
    script = Path(tempfile.gettempdir()) / "bps_driver_install.ps1"
    script.write_text(ps, encoding="utf-8-sig")
    outer = (f"Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden "
             f"-ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','\"{q(str(script))}\"'")
    code, out, err = _run_ps(outer, timeout=300)
    if code != 0:
        return False, "已取消或安装失败：" + (err or out or "")[:200]
    if any(p.get("name", "") == DEFAULT_PRINTER_NAME or "brother" in str(p).lower() for p in win_list_printers()):
        return True, f"驱动已安装：{model}"
    return True, f"驱动已导入（{model}）。如用 USB，请插上打印机等待系统自动创建队列"


def _arp_neighbor_ips() -> list:
    """读取本机 ARP 缓存中的局域网活跃设备 IP（不盲扫网段）。"""
    ips = []
    if not IS_WINDOWS:
        return ips
    try:
        cf = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.check_output(["arp", "-a"], creationflags=cf, timeout=4).decode("gbk", errors="replace")
        for m in re.findall(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", out):
            try:
                obj = ipaddress.IPv4Address(m)
                if obj.is_private and not obj.is_loopback and not obj.is_multicast and not m.endswith((".0", ".255")) and not m.startswith(("169.254.", "198.18.")):
                    if m not in ips:
                        ips.append(m)
            except Exception:
                pass
    except Exception:
        pass
    return ips


def discover_lan_printers() -> list:
    lan_ips = get_real_lan_ipv4s()
    hosts = []
    # 1. 从本机已安装打印机的端口中直接提取 IP
    port_ip = win_detect_brother_ip()
    if port_ip and port_ip not in hosts:
        hosts.append(port_ip)

    # 2. mDNS 组播询问（启用 QU 单播回复位 0x8001，让 Brother 直接回复到本机端口）
    query = struct.pack(">HHHHHH", 0, 0, 1, 0, 0, 0)
    for label in ("_ipp", "_tcp", "local"):
        query += bytes([len(label)]) + label.encode()
    query += b"\x00" + struct.pack(">HH", 12, 0x8001)  # PTR, IN + QU bit
    for local_ip in lan_ips[:2]:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(local_ip))
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
            s.bind((local_ip, 0))
            s.settimeout(0.25)
            s.sendto(query, ("224.0.0.251", 5353))
            end = time.time() + 1.2
            while time.time() < end:
                try:
                    data, addr = s.recvfrom(9000)
                except socket.timeout:
                    continue
                if addr[0] not in hosts and addr[0] not in lan_ips:
                    hosts.append(addr[0])
            s.close()
        except Exception:
            pass

    # 3. 结合本机 ARP 邻居缓存（仅探测已通信的活跃设备，极速且不打扰他人）
    for ip in _arp_neighbor_ips():
        if ip not in hosts and ip not in lan_ips:
            hosts.append(ip)

    if not hosts:
        return []

    def probe(ip: str):
        try:
            with socket.create_connection((ip, 631), timeout=0.35):
                pass
        except Exception:
            return None
        try:
            st = ipp_get_status(ip, 631, DEFAULT_IPP_PATH)
            return {"ip": ip, "model": st["model"], "state": st["state_text"], "source": "IPP 局域网"}
        except Exception:
            return {"ip": ip, "model": f"网络打印机 ({ip})", "state": "端口 631 开放", "source": "IPP 局域网"}

    found = []
    with ThreadPoolExecutor(max_workers=32) as ex:
        for fut in as_completed([ex.submit(probe, h) for h in hosts]):
            r = fut.result()
            if r:
                found.append(r)
    found.sort(key=lambda x: (0 if "brother" in x["model"].lower() else 1, x["ip"]))
    return found


def generate_test_page_pdf(printer_label: str) -> bytes:
    lines = [
        "BrotherPrintShell v4.0 - Test Page",
        f"Printer : {printer_label}",
        f"Time    : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "Protocol: RFC 8011 IPP / Native Win32 GDI",
        "Status  : Connection OK!",
    ]
    stream = ["BT", "/F1 18 Tf", "72 740 Td", f"({lines[0]}) Tj", "/F1 12 Tf", "0 -30 Td"]
    for ln in lines[1:]:
        safe = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream.append(f"({safe}) Tj")
        stream.append("0 -22 Td")
    stream.append("ET")
    sb = "\n".join(stream).encode("latin-1", errors="replace")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n",
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        f"5 0 obj << /Length {len(sb)} >> stream\n".encode("ascii") + sb + b"\nendstream endobj\n",
    ]
    out, offs = bytearray(b"%PDF-1.4\n"), []
    for o in objs:
        offs.append(len(out)); out += o
    xref = len(out)
    out += f"xref\n0 {len(objs)+1}\n0000000000 65535 f \n".encode("ascii")
    for off in offs:
        out += f"{off:010d} 00000 n \n".encode("ascii")
    out += f"trailer << /Size {len(objs)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    return bytes(out)


# =============================================================================
# 3. Windows 队列管理与 WIA 扫描
# =============================================================================

def _run_ps(script: str, timeout: int = 20) -> tuple:
    if not IS_WINDOWS:
        return (1, "", "当前非 Windows 系统")
    try:
        cf = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, creationflags=cf,
        )
        return (proc.returncode, (proc.stdout or "").lstrip("\ufeff").strip(), (proc.stderr or "").strip())
    except Exception as e:
        return (1, "", str(e))



def bmps_to_pdf_bytes(bmp_list: list, media: str = "iso_a4_210x297mm", orientation: int = 3) -> bytes:
    """纯 Python 标准库将 24-bit BMP 列表无损封装为标准多页 PDF（供 macOS CUPS 与 IPP 300DPI 直打使用）。"""
    media_pt = {
        "iso_a4_210x297mm": (595.28, 841.89),
        "iso_a5_148x210mm": (419.53, 595.28),
        "jis_b5_182x257mm": (515.91, 728.50),
        "na_letter_8.5x11in": (612.0, 792.0),
        "na_legal_8.5x14in": (612.0, 1008.0),
    }
    pw, ph = media_pt.get(media, (595.28, 841.89))
    if int(orientation) == 4:
        pw, ph = ph, pw

    objects = []
    def add_obj(data: bytes) -> int:
        objects.append(data)
        return len(objects)

    catalog_id = add_obj(b"")
    pages_id = add_obj(b"")
    page_ids = []

    for bmp in bmp_list:
        if len(bmp) < 54 or bmp[:2] != b"BM":
            continue
        pix_off = struct.unpack_from("<I", bmp, 10)[0]
        w = struct.unpack_from("<i", bmp, 18)[0]
        h_raw = struct.unpack_from("<i", bmp, 22)[0]
        bpp = struct.unpack_from("<H", bmp, 28)[0]
        h = abs(h_raw)
        if w <= 0 or h <= 0 or bpp != 24:
            continue
        top_down = h_raw < 0
        row_stride = (w * 3 + 3) & ~3
        rgb = bytearray(w * h * 3)
        for y in range(h):
            src_y = y if top_down else (h - 1 - y)
            s_off = pix_off + src_y * row_stride
            row = bmp[s_off:s_off + w * 3]
            d_off = y * w * 3
            rgb[d_off:d_off + w * 3:3] = row[2::3]
            rgb[d_off + 1:d_off + w * 3:3] = row[1::3]
            rgb[d_off + 2:d_off + w * 3:3] = row[0::3]
        comp = zlib.compress(bytes(rgb), level=6)
        img_id = add_obj(
            f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode /Length {len(comp)} >>\nstream\n".encode("ascii")
            + comp
            + b"\nendstream"
        )
        content = f"q {pw:.2f} 0 0 {ph:.2f} 0 0 cm /Im0 Do Q\n".encode("ascii")
        cnt_id = add_obj(
            f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"endstream"
        )
        pg_id = add_obj(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {pw:.2f} {ph:.2f}] /Resources << /XObject << /Im0 {img_id} 0 R >> >> /Contents {cnt_id} 0 R >>".encode("ascii")
        )
        page_ids.append(pg_id)

    if not page_ids:
        return b""
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for idx, body in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def cups_list_printers() -> list:
    """macOS / Linux 原生 CUPS 打印机枚举（lpstat）。"""
    try:
        out_p = subprocess.check_output(["lpstat", "-p"], stderr=subprocess.DEVNULL, timeout=5).decode("utf-8", errors="ignore")
    except Exception:
        return []
    uri_map = {}
    try:
        out_v = subprocess.check_output(["lpstat", "-v"], stderr=subprocess.DEVNULL, timeout=5).decode("utf-8", errors="ignore")
        for ln in out_v.splitlines():
            m = re.match(r"^(?:device for|设备)\s+([^:：]+)[:：]\s*(.+)$", ln.strip())
            if m:
                uri_map[m.group(1).strip()] = m.group(2).strip()
    except Exception:
        pass
    items = []
    for ln in out_p.splitlines():
        m = re.match(r"^(?:printer|打印机)\s+(\S+)\s+(.*)$", ln.strip())
        if not m:
            continue
        name, rest = m.group(1), m.group(2)
        uri = uri_map.get(name, "")
        offline = any(k in rest.lower() for k in ("disabled", "stopped", "停用", "离线"))
        port_type = "macOS CUPS (USB)" if uri.startswith("usb://") else ("macOS CUPS (AirPrint/IPP)" if "ipp" in uri or "dnssd" in uri else "macOS CUPS")
        items.append({
            "Name": name, "PortName": uri or "CUPS", "PortType": port_type,
            "DriverName": "CUPS", "PrinterStatus": "离线" if offline else "就绪",
            "Jobs": 0, "Offline": offline,
        })
    items.sort(key=lambda x: (0 if ("brother" in x["Name"].lower() or "2548" in x["Name"].lower()) else 1, x["Name"]))
    return items


def cups_detect_brother_ip(printers: list = None) -> str:
    ip_re = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3})")
    for p in (printers or cups_list_printers()):
        if "brother" in p.get("Name", "").lower() or "2548" in p.get("Name", "").lower():
            m = ip_re.search(str(p.get("PortName", "")))
            if m:
                return m.group(1)
    return ""


def cups_get_jobs(printer_name: str) -> list:
    if not printer_name:
        return []
    try:
        out = subprocess.check_output(["lpstat", "-o", printer_name], stderr=subprocess.DEVNULL, timeout=5).decode("utf-8", errors="ignore")
        jobs = []
        for ln in out.splitlines():
            parts = ln.strip().split()
            if parts:
                jobs.append({"id": parts[0], "name": parts[0], "state": "排队中", "user": parts[1] if len(parts) > 1 else "-"})
        return jobs
    except Exception:
        return []


def cups_clear_all_jobs(printer_name: str) -> tuple:
    try:
        subprocess.run(["cancel", "-a", printer_name], check=False, timeout=5)
        return (True, "已清空 macOS 打印队列")
    except Exception as e:
        return (False, str(e))


def cups_print_bmp_pages(printer_name: str, bmp_pages: list, doc_name: str = "Document", copies: int = 1,
                         sides: str = "one-sided", orientation: int = 3, media: str = "iso_a4_210x297mm",
                         quality: int = 4, collate: bool = True) -> tuple:
    pdf_bytes = bmps_to_pdf_bytes(bmp_pages, media=media, orientation=orientation)
    if not pdf_bytes:
        return (False, "PDF 封装失败")
    media_cups = {
        "iso_a4_210x297mm": "A4", "iso_a5_148x210mm": "A5",
        "jis_b5_182x257mm": "B5", "na_letter_8.5x11in": "Letter", "na_legal_8.5x14in": "Legal",
    }.get(media, "A4")
    with tempfile.NamedTemporaryFile(prefix="bps_mac_", suffix=".pdf", delete=False) as tf:
        tf.write(pdf_bytes)
        tmp_path = tf.name
    try:
        cmd = ["lp", "-d", printer_name, "-n", str(max(1, int(copies))), "-t", doc_name or "Document",
               "-o", f"media={media_cups}", "-o", f"sides={sides}", "-o", "fit-to-page"]
        if collate:
            cmd += ["-o", "Collate=True"]
        cmd.append(tmp_path)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        if proc.returncode == 0:
            return (True, f"已通过 macOS CUPS 直发 {len(bmp_pages)} 页")
        return (False, (proc.stderr or proc.stdout or "lp 发送失败").strip())
    except Exception as e:
        return (False, str(e))
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


def win_list_printers() -> list:
    items = win32_enum_printers()
    if items:
        return items
    if not IS_WINDOWS:
        return []
    # Fallback 1: PowerShell Get-Printer / Win32_Printer
    ps = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "$p = Get-Printer -ErrorAction SilentlyContinue | Select-Object Name,PrinterStatus,PortName,DriverName; "
        "if (-not $p) { $p = Get-CimInstance Win32_Printer -ErrorAction SilentlyContinue | "
        "Select-Object Name,@{N='PrinterStatus';E={if($_.WorkOffline){'脱机'}else{'就绪'}}},PortName,DriverName }; "
        "if ($p) { $p | ConvertTo-Json -Compress }"
    )
    code, out, _ = _run_ps(ps, timeout=10)
    if code == 0 and out:
        try:
            data = json.loads(out)
            items = [data] if isinstance(data, dict) else data
            for item in items:
                item["PortType"] = _describe_win_port(str(item.get("PortName", "")))
                item.setdefault("Jobs", 0)
                item.setdefault("Offline", str(item.get("PrinterStatus", "")) in ("脱机", "Offline", "7"))
            items.sort(key=lambda x: (0 if ("brother" in str(x.get("Name", "")).lower() or "2548" in str(x.get("Name", "")).lower()) else 1, str(x.get("Name", ""))))
            return items
        except Exception:
            pass
    # Fallback 2: wmic (无视 PowerShell 模块限制)
    try:
        cf = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        raw = subprocess.check_output(["wmic", "printer", "get", "Name,PortName,DriverName,WorkOffline", "/format:csv"], creationflags=cf, timeout=6)
        text = raw.decode("gbk", errors="replace")
        res = []
        for line in text.splitlines():
            parts = [x.strip() for x in line.split(",")]
            if len(parts) >= 5 and parts[2] and parts[2].lower() != "name":
                driver, name, port, offline = parts[1], parts[2], parts[3], parts[4].lower() == "true"
                res.append({
                    "Name": name, "PortName": port, "PortType": _describe_win_port(port),
                    "DriverName": driver, "PrinterStatus": "脱机" if offline else "就绪",
                    "Jobs": 0, "Offline": offline,
                })
        if res:
            res.sort(key=lambda x: (0 if ("brother" in x["Name"].lower() or "2548" in x["Name"].lower()) else 1, x["Name"]))
            return res
    except Exception:
        pass
    return []


def win_detect_brother_ip(printers: list = None) -> str:
    if not IS_WINDOWS:
        return cups_detect_brother_ip(printers)
    if printers is None:
        printers = win_list_printers()
    ip_re = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
    for p in printers:
        if "brother" in str(p.get("Name", "")).lower() or "2548" in str(p.get("Name", "")).lower():
            m = ip_re.search(str(p.get("PortName", "")))
            if m:
                return m.group(1)
            safe_port = str(p.get("PortName", "")).replace("'", "''")
            code, out, _ = _run_ps(f"(Get-PrinterPort -Name '{safe_port}' -ErrorAction SilentlyContinue).PrinterHostAddress", timeout=6)
            if code == 0 and out:
                m2 = ip_re.search(out)
                if m2:
                    return m2.group(1)
    return ""


def win_pick_folder_dialog() -> str:
    if not IS_WINDOWS:
        return ""
    ps = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; Add-Type -AssemblyName System.Windows.Forms; $d=New-Object System.Windows.Forms.FolderBrowserDialog; $d.Description='选择扫描文件目录'; if($d.ShowDialog() -eq 'OK'){Write-Output $d.SelectedPath}"
    code, out, _ = _run_ps(ps, timeout=60)
    return out if code == 0 and out else ""


def win_get_jobs(printer_name: str) -> list:
    if not printer_name:
        return []
    if not IS_WINDOWS:
        return cups_get_jobs(printer_name)
    sn = printer_name.replace("'", "''")
    code, out, _ = _run_ps(f"[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; Get-PrintJob -PrinterName '{sn}' -ErrorAction SilentlyContinue | Select-Object ID,DocumentName,JobStatus,UserName | ConvertTo-Json -Compress", timeout=8)
    if code != 0 or not out:
        return []
    try:
        data = json.loads(out)
        data = [data] if isinstance(data, dict) else data
        return [{"id": i.get("ID"), "name": i.get("DocumentName", "未命名"), "state": str(i.get("JobStatus", "排队中")), "user": i.get("UserName", "-")} for i in data]
    except Exception:
        return []


def win_cancel_job(printer_name: str, job_id: int) -> tuple:
    sn = printer_name.replace("'", "''")
    code, _, err = _run_ps(f"Remove-PrintJob -PrinterName '{sn}' -ID {int(job_id)}")
    return (code == 0, err or "已取消任务")


def win_clear_all_jobs(printer_name: str) -> tuple:
    if not IS_WINDOWS:
        return cups_clear_all_jobs(printer_name)
    sn = printer_name.replace("'", "''")
    code, _, err = _run_ps(f"Get-PrintJob -PrinterName '{sn}' -ErrorAction SilentlyContinue | Remove-PrintJob")
    return (code == 0, err or "已清空 Windows 打印队列")


def win_pause_resume(printer_name: str, pause: bool) -> tuple:
    sn = printer_name.replace("'", "''")
    code, _, err = _run_ps(f"{'Suspend-Printer' if pause else 'Resume-Printer'} -Name '{sn}'")
    return (code == 0, err or ("已暂停打印机" if pause else "已恢复打印机"))


def _escl_request(scheme: str, host: str, port: int, method: str, path: str, body: bytes = None, headers: dict = None, timeout: float = 8.0):
    conn = None
    try:
        if scheme == "https":
            ctx = ssl._create_unverified_context()
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        hdrs = {"User-Agent": f"{APP_NAME}/{APP_VERSION}"}
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_hdrs, data
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


def _extract_escl_job_path(location: str) -> str:
    if not location:
        return ""
    loc = location.strip()
    m = re.search(r"(/eSCL/ScanJobs/[^\s]+)", loc, re.I)
    if m:
        return m.group(1).rstrip("/")
    parsed = urllib.parse.urlparse(loc)
    if parsed.path:
        return parsed.path.rstrip("/")
    return loc.rstrip("/")


def escl_scan_to_file(scan_dir: Path, ip: str) -> tuple:
    """通过标准 eSCL (AirScan / Mopria Scan) 协议局域网免驱直扫，无需安装 Brother 扫描驱动。"""
    ip = (ip or "").strip()
    if not ip:
        return (False, "", "未提供打印机 IP")
    scan_dir.mkdir(parents=True, exist_ok=True)
    endpoints = [("http", ip, 80), ("https", ip, 443), ("http", ip, 8080)]
    active_ep = None
    for scheme, host, port in endpoints:
        try:
            st, _, data = _escl_request(scheme, host, port, "GET", "/eSCL/ScannerCapabilities", timeout=3.5)
            if st == 200 and b"ScannerCapabilities" in data:
                active_ep = (scheme, host, port)
                break
        except Exception:
            continue
    if not active_ep:
        return (False, "", f"局域网 {ip} 未响应 eSCL 免驱扫描服务")

    scheme, host, port = active_ep
    xml_candidates = [
        """<?xml version="1.0" encoding="UTF-8"?>
<scan:ScanSettings xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm" xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03">
  <pwg:Version>2.0</pwg:Version>
  <pwg:ScanRegions>
    <pwg:ScanRegion>
      <pwg:ContentRegionUnits>escl:ThreeHundredthsOfInches</pwg:ContentRegionUnits>
      <pwg:XOffset>0</pwg:XOffset>
      <pwg:YOffset>0</pwg:YOffset>
      <pwg:Width>2480</pwg:Width>
      <pwg:Height>3508</pwg:Height>
    </pwg:ScanRegion>
  </pwg:ScanRegions>
  <scan:InputSource>Platen</scan:InputSource>
  <scan:ColorMode>RGB24</scan:ColorMode>
  <pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>
  <scan:XResolution>200</scan:XResolution>
  <scan:YResolution>200</scan:YResolution>
</scan:ScanSettings>""",
        """<?xml version="1.0" encoding="UTF-8"?>
<scan:ScanSettings xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm" xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03">
  <pwg:Version>2.0</pwg:Version>
  <scan:InputSource>Platen</scan:InputSource>
  <scan:ColorMode>Grayscale8</scan:ColorMode>
  <pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>
  <scan:XResolution>300</scan:XResolution>
  <scan:YResolution>300</scan:YResolution>
</scan:ScanSettings>""",
        """<?xml version="1.0" encoding="UTF-8"?>
<scan:ScanSettings xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm" xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03">
  <pwg:Version>2.0</pwg:Version>
  <scan:InputSource>Platen</scan:InputSource>
  <pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>
</scan:ScanSettings>""",
    ]

    job_path = ""
    last_status = 0
    for xml_body in xml_candidates:
        try:
            st, hdrs, _ = _escl_request(
                scheme, host, port, "POST", "/eSCL/ScanJobs",
                body=xml_body.encode("utf-8"),
                headers={"Content-Type": "text/xml; charset=utf-8"},
                timeout=10.0,
            )
            last_status = st
            if st in (200, 201) and hdrs.get("location"):
                job_path = _extract_escl_job_path(hdrs["location"])
                break
        except Exception:
            continue

    if not job_path:
        return (False, "", f"打印机 {ip} 拒绝了 eSCL 扫描任务（HTTP {last_status}），请确认扫描盖板就绪且设备空闲")

    deadline = time.time() + 25.0
    doc_bytes = b""
    content_type = "image/jpeg"
    while time.time() < deadline:
        try:
            st, hdrs, data = _escl_request(scheme, host, port, "GET", f"{job_path}/NextDocument", timeout=15.0)
            if st == 200 and data:
                doc_bytes = data
                content_type = hdrs.get("content-type", "image/jpeg").lower()
                break
            if st in (202, 503):
                time.sleep(0.8)
                continue
            if st == 404:
                break
        except Exception:
            time.sleep(0.8)

    try:
        _escl_request(scheme, host, port, "DELETE", job_path, timeout=3.0)
    except Exception:
        pass

    if not doc_bytes:
        return (False, "", f"打印机 {ip} 扫描超时或未返回图像，请确认原稿已放在扫描玻璃板上")

    ext = ".png" if "png" in content_type else (".pdf" if "pdf" in content_type else ".jpg")
    fname = f"Scan_{datetime.now().strftime('%Y%m%d_%H%M%S')}{ext}"
    (scan_dir / fname).write_bytes(doc_bytes)
    return (True, fname, f"eSCL 局域网免驱直扫 ({ip})")


def win_trigger_wia_silent(scan_dir: Path) -> tuple:
    """Windows 无弹窗静默 WIA 直扫（跳过卡死在后台的 CommonDialog 弹窗）。"""
    if not IS_WINDOWS:
        return (False, "", "非 Windows 环境")
    scan_dir.mkdir(parents=True, exist_ok=True)
    fname = f"Scan_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
    target = scan_dir / fname
    st = str(target).replace("'", "''")
    ps = (
        "$ErrorActionPreference='Stop';"
        "$dm=New-Object -ComObject WIA.DeviceManager;"
        "$picked=$null;"
        "foreach($d in $dm.DeviceInfos){if($d.Type -eq 1){$n='';try{$n=$d.Properties['Name'].Value}catch{};if($n -match 'Brother|2548'){$picked=$d;break};if(-not $picked){$picked=$d}}};"
        "if(-not $picked){Write-Output 'NO_WIA'; exit 0};"
        "$dev=$picked.Connect();"
        "$item=$dev.Items.Item(1);"
        "try{$item.Properties['6147'].Value=200;$item.Properties['6148'].Value=200}catch{};"
        "$img=$item.Transfer('{B96B3CAE-0728-11D3-9D7B-0000F81EF32E}');"
        "if($img -ne $null){$img.SaveFile('" + st + "'); Write-Output 'OK'}else{Write-Output 'EMPTY'}"
    )
    code, out, err = _run_ps(ps, timeout=25)
    if code == 0 and "OK" in out and target.exists():
        return (True, fname, "WIA 本机静默直扫")
    if "NO_WIA" in out:
        return (False, "", "未检测到本机 WIA 扫描仪")
    return (False, "", (err or out or "WIA 静默直扫失败").strip()[:160])


def win_trigger_wia_scan(scan_dir: Path) -> tuple:
    """Windows WIA 弹窗兜底扫描（显示可见窗口，不再被隐藏）。"""
    if not IS_WINDOWS:
        return (False, "WIA 扫描仅支持 Windows 系统")
    scan_dir.mkdir(parents=True, exist_ok=True)
    fname = f"Scan_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
    target = scan_dir / fname
    st = str(target).replace("'", "''")
    ps = f"$wia=New-Object -ComObject WIA.CommonDialog; $img=$wia.ShowAcquireImage(1,0,65536,'{{B96B3CAF-0728-11D3-9D7B-0000F81EF32E}}',$false,$true,$false); if($img -ne $null){{$img.SaveFile('{st}'); Write-Output 'OK'}}else{{Write-Output 'CANCELLED'}}"
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-STA", "-Command", ps],
            capture_output=True, text=True, timeout=90,
        )
        out, err = proc.stdout or "", proc.stderr or ""
        if proc.returncode == 0 and "OK" in out and target.exists():
            return (True, fname)
        if "CANCELLED" in out:
            return (False, "已取消扫描")
        return (False, err.strip() or "未检测到 WIA 扫描仪")
    except Exception as e:
        return (False, str(e))



def fetch_brother_http_info(ip: str, timeout: float = 2.5) -> dict:
    """只读访问 Brother 内置网页状态页（与浏览器打开打印机 IP 完全一致，零 SNMP）。"""
    info = {"lcd_text": "", "toner_pct": None, "drum_pct": None, "page_count": None}
    ip = (ip or "").strip()
    if not ip:
        return info
    for path in ("/general/status.html", "/general/information.html"):
        try:
            st, _, raw = _escl_request("http", ip, 80, "GET", path, timeout=timeout)
            if st != 200 or not raw:
                continue
            html = raw.decode("utf-8", errors="ignore")
            if path.endswith("status.html"):
                m_lcd = re.search(r'id=["\']moni_data["\'][^>]*>\s*<span[^>]*>([^<]+)</span>', html, re.I)
                if not m_lcd:
                    m_lcd = re.search(r'class=["\']moni[^"\']*["\'][^>]*>([^<]+)<', html, re.I)
                if m_lcd:
                    info["lcd_text"] = re.sub(r"\s+", " ", m_lcd.group(1)).strip()
                m_th = re.search(r'class=["\']tonerremain["\'][^>]*height=["\']?(\d+)', html, re.I)
                if m_th:
                    h = int(m_th.group(1))
                    info["toner_pct"] = max(0, min(100, round(h * 100 / 56)))
            else:
                m_pg = re.search(r'(?:Page\s*Counter|页数计数器|总页数|打印总计)[^\d]{0,40}(\d{1,7})', html, re.I)
                if m_pg:
                    info["page_count"] = int(m_pg.group(1))
                m_dr = re.search(r'(?:Drum\s*Unit|硒鼓单元|硒鼓寿命)[^\d]{0,60}(\d{1,3})\s*%', html, re.I)
                if m_dr:
                    info["drum_pct"] = max(0, min(100, int(m_dr.group(1))))
                if info["toner_pct"] is None:
                    m_tn = re.search(r'(?:Toner|碳粉|墨粉)[^\d]{0,60}(\d{1,3})\s*%', html, re.I)
                    if m_tn:
                        info["toner_pct"] = max(0, min(100, int(m_tn.group(1))))
        except Exception:
            continue
    return info


def fetch_brother_telemetry_safe(ip: str, ipp_port: int = 631, ipp_path: str = DEFAULT_IPP_PATH) -> dict:
    """按需安全读取打印机耗材与状态：仅走 IPP(631) + 内置状态页(80)，绝不发 SNMP 包。"""
    res = {"ip": ip or "", "toner_pct": None, "drum_pct": None, "page_count": None, "lcd_text": "", "markers": [], "reasons": []}
    ip = (ip or "").strip()
    if not ip:
        return res
    try:
        ipp = ipp_get_status(ip, ipp_port, ipp_path)
        if ipp.get("online"):
            res["markers"] = ipp.get("markers") or []
            res["reasons"] = ipp.get("reasons") or []
            for mk in res["markers"]:
                name = str(mk.get("name", "")).lower()
                lvl = mk.get("level")
                if isinstance(lvl, (int, float)) and 0 <= lvl <= 100:
                    if any(k in name for k in ("drum", "opc", "硒鼓")):
                        res["drum_pct"] = int(lvl)
                    elif res["toner_pct"] is None:
                        res["toner_pct"] = int(lvl)
    except Exception:
        pass
    http_info = fetch_brother_http_info(ip, timeout=2.2)
    if http_info["lcd_text"]:
        res["lcd_text"] = http_info["lcd_text"]
    if res["toner_pct"] is None and http_info["toner_pct"] is not None:
        res["toner_pct"] = http_info["toner_pct"]
    if res["drum_pct"] is None and http_info["drum_pct"] is not None:
        res["drum_pct"] = http_info["drum_pct"]
    if http_info["page_count"] is not None:
        res["page_count"] = http_info["page_count"]
    return res


def trigger_direct_scan(scan_dir: Path, cfg: dict) -> tuple:
    """三层直扫引擎：1) 局域网 eSCL 免驱直扫 -> 2) Windows WIA 静默直扫 -> 3) WIA 可见弹窗兜底。"""
    tried_ips = []
    candidate_ips = []
    cfg_ip = (cfg.get("printer_ip") or "").strip()
    if cfg_ip:
        candidate_ips.append(cfg_ip)
    if IS_WINDOWS:
        try:
            det_ip = win_detect_brother_ip()
            if det_ip and det_ip not in candidate_ips:
                candidate_ips.append(det_ip)
        except Exception:
            pass
    if not candidate_ips:
        try:
            for item in discover_lan_printers():
                ip = (item.get("ip") or "").strip()
                if ip and ip not in candidate_ips:
                    candidate_ips.append(ip)
        except Exception:
            pass

    escl_err = ""
    for ip in candidate_ips[:3]:
        tried_ips.append(ip)
        ok, fname, info = escl_scan_to_file(scan_dir, ip)
        if ok:
            if not cfg.get("printer_ip"):
                cfg["printer_ip"] = ip
                save_config(cfg)
            return (True, fname, info)
        escl_err = info

    if IS_WINDOWS:
        ok, fname, info = win_trigger_wia_silent(scan_dir)
        if ok:
            return (True, fname, info)
        # 如果明确未检测到 WIA 扫描仪，绝不弹出阻塞 90 秒的旧版 WIA 弹窗！
        if "未检测到本机 WIA" not in info:
            ok2, msg2 = win_trigger_wia_scan(scan_dir)
            if ok2:
                return (True, msg2, "WIA 交互扫描")
            if msg2 == "已取消扫描":
                return (False, "", "已取消扫描")

    ip_hint = f"（已尝试 IP: {', '.join(tried_ips)}）" if tried_ips else "（尚未获取到打印机 IP）"
    detail = f"：{escl_err}" if escl_err else ""
    return (False, "", f"未能连上扫描仪{ip_hint}{detail}。请先到「设备与连接」点一次查找打印机或填入打印机 IP，即可启用局域网免驱直扫。")


def convert_to_pdf_if_needed(file_path: Path, tmp_dir: Path) -> tuple:
    ext = file_path.suffix.lower()
    if ext == ".pdf":
        return (file_path, "application/pdf", "")
    if ext in (".jpg", ".jpeg"):
        return (file_path, "image/jpeg", "")
    if ext == ".png":
        return (file_path, "image/png", "")
    if ext == ".txt":
        return (file_path, "text/plain", "")
    if ext in (".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"):
        soffice = shutil.which("soffice") or shutil.which("libreoffice")
        if not soffice and IS_WINDOWS:
            for c in (r"C:\Program Files\LibreOffice\program\soffice.exe", r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"):
                if os.path.exists(c):
                    soffice = c; break
        if soffice:
            cf = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0
            subprocess.run([soffice, "--headless", "--convert-to", "pdf", "--outdir", str(tmp_dir), str(file_path)], capture_output=True, timeout=45, creationflags=cf)
            pdf_out = tmp_dir / (file_path.stem + ".pdf")
            if pdf_out.exists():
                return (pdf_out, "application/pdf", "已自动转换为 PDF")
    return (file_path, mimetypes.guess_type(str(file_path))[0] or "application/octet-stream", "")


def parse_multipart(content_type: str, body: bytes) -> tuple:
    fields, files, boundary = {}, [], None
    for part in content_type.split(";"):
        part = part.strip()
        if part.lower().startswith("boundary="):
            boundary = part.split("=", 1)[1].strip().strip('"'); break
    if not boundary:
        return fields, files
    delim = ("--" + boundary).encode("utf-8")
    for chunk in body.split(delim)[1:]:
        if chunk.startswith(b"--"):
            break
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]
        sep = chunk.find(b"\r\n\r\n")
        if sep == -1:
            continue
        header_text, payload = chunk[:sep].decode("utf-8", errors="replace"), chunk[sep + 4:]
        name_m = re.search(r'name="([^"]+)"', header_text)
        file_m = re.search(r'filename="([^"]*)"', header_text)
        if not name_m:
            continue
        if file_m is not None:
            files.append((file_m.group(1) or "upload.bin", payload))
        else:
            fields[name_m.group(1)] = payload.decode("utf-8", errors="replace")
    return fields, files


# =============================================================================
# 4. Apple macOS Sequoia 旗舰级自由排版打印工作台 (v4.0)
# =============================================================================

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Brother DCP-L2548DW</title>
<script async src="https://cdn.jsdelivr.net/npm/pdfjs-dist@3.11.174/build/pdf.min.js" onload="if(window.pdfjsLib){pdfjsLib.GlobalWorkerOptions.workerSrc='https://cdn.jsdelivr.net/npm/pdfjs-dist@3.11.174/build/pdf.worker.min.js';}"></script>
<style>
  :root {
    --bg: #fbfbfd;
    --stage-bg: #f3f3f7;
    --surface: rgba(255, 255, 255, 0.80);
    --surface-solid: #ffffff;
    --surface-inset: rgba(118, 118, 128, 0.08);
    --border: rgba(0, 0, 0, 0.07);
    --border-strong: rgba(0, 0, 0, 0.13);
    --text-1: #1d1d1f;
    --text-2: #6e6e73;
    --text-3: #86868b;
    --accent: #fa2d48;
    --accent-hover: #e3233d;
    --accent-soft: rgba(250, 45, 72, 0.10);
    --green: #34c759;
    --amber: #ff9f0a;
    --red: #ff3b30;
    --shadow-paper: 0 24px 60px rgba(0,0,0,0.10), 0 6px 18px rgba(0,0,0,0.06), 0 0 0 0.5px rgba(0,0,0,0.08);
    --shadow-dock: 0 12px 34px rgba(0,0,0,0.09), 0 2px 8px rgba(0,0,0,0.04);
    --shadow-drawer: -16px 0 48px rgba(0,0,0,0.12);
    --ease: cubic-bezier(0.25, 0.1, 0.25, 1);
    --spring: cubic-bezier(0.22, 1.18, 0.36, 1);
    --smooth: cubic-bezier(0.22, 1, 0.36, 1);
  }
  html[data-theme="dark"] {
    --bg: #161618;
    --stage-bg: #0f0f11;
    --surface: rgba(36, 36, 40, 0.80);
    --surface-solid: #232326;
    --surface-inset: rgba(255, 255, 255, 0.075);
    --border: rgba(255, 255, 255, 0.09);
    --border-strong: rgba(255, 255, 255, 0.16);
    --text-1: #f5f5f7;
    --text-2: #a1a1a6;
    --text-3: #6e6e73;
    --accent: #ff375f;
    --accent-hover: #ff5173;
    --accent-soft: rgba(255, 55, 95, 0.16);
    --shadow-paper: 0 28px 70px rgba(0,0,0,0.55), 0 6px 18px rgba(0,0,0,0.35), 0 0 0 0.5px rgba(255,255,255,0.08);
    --shadow-dock: 0 14px 40px rgba(0,0,0,0.48), 0 2px 8px rgba(0,0,0,0.30);
    --shadow-drawer: -16px 0 56px rgba(0,0,0,0.55);
  }

  * { box-sizing: border-box; -webkit-font-smoothing: antialiased; }
  button, input, select { font-family: inherit; color: inherit; }
  select option { background: var(--surface-solid); color: var(--text-1); }
  html, body {
    margin: 0; padding: 0; height: 100%; overflow: hidden;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "PingFang SC", "Microsoft YaHei UI", sans-serif;
    background: var(--bg); color: var(--text-1); font-size: 13px;
  }

  .app { display: flex; flex-direction: column; height: 100vh; width: 100vw; overflow: hidden; }

  /* 顶部极简栏：只留左侧打印机名 + 右侧单个实时状态胶囊 */
  .topbar {
    height: 62px; padding: 0 24px; flex-shrink: 0;
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    background: var(--surface); border-bottom: 1px solid var(--border);
    backdrop-filter: blur(28px) saturate(180%); -webkit-backdrop-filter: blur(28px) saturate(180%);
    z-index: 20;
  }
  .brand-head { display: flex; flex-direction: column; min-width: 0; }
  .brand-head h1 {
    margin: 0; font-size: 22px; font-weight: 720; letter-spacing: -0.025em; line-height: 1.15;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .brand-head p {
    margin: 2px 0 0; font-size: 12px; color: var(--text-2);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }

  .status-pill {
    display: inline-flex; align-items: center; gap: 10px;
    padding: 7px 14px 7px 10px; border-radius: 999px;
    background: var(--surface-solid); color: var(--text-1); border: 1px solid var(--border);
    box-shadow: 0 4px 16px rgba(0,0,0,0.05); cursor: pointer;
    transition: transform .2s var(--spring), box-shadow .2s var(--ease), border-color .2s;
    flex-shrink: 0;
  }
  .status-pill:hover { transform: translateY(-1px); border-color: var(--border-strong); box-shadow: 0 8px 22px rgba(0,0,0,0.08); }
  .status-pill:active { transform: scale(0.98); }
  .pill-icon {
    width: 28px; height: 28px; border-radius: 50%;
    background: var(--text-1); color: var(--surface-solid);
    display: flex; align-items: center; justify-content: center; flex-shrink: 0;
  }
  .pill-meta { display: flex; flex-direction: column; text-align: left; }
  .pill-meta strong { font-size: 12.5px; font-weight: 640; line-height: 1.15; }
  .pill-meta span { font-size: 11px; color: var(--text-2); display: inline-flex; align-items: center; gap: 5px; margin-top: 2px; }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--amber); flex-shrink: 0; }
  .dot.ok { background: var(--green); box-shadow: 0 0 0 3px rgba(52,199,89,0.18); }
  .dot.err { background: var(--red); }
  .pill-chev { color: var(--text-3); font-size: 11px; margin-left: 2px; }

  /* 统一单画布主工作区 */
  .studio {
    flex: 1; min-height: 0;
    display: grid; grid-template-columns: 1fr 362px;
    overflow: hidden;
  }

  /* 左侧舞台：严格留白，永不遮挡 A4 纸 */
  .stage {
    background: var(--stage-bg); position: relative;
    display: flex; flex-direction: column; overflow: hidden;
    padding: 14px 24px 86px;
  }
  .stage-bar {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    min-height: 32px; margin-bottom: 10px; z-index: 4; flex-shrink: 0;
  }
  .stage-pill {
    display: inline-flex; align-items: center; gap: 7px; padding: 5px 12px; border-radius: 999px;
    background: var(--surface); border: 1px solid var(--border); font-size: 11.5px; color: var(--text-2);
    backdrop-filter: blur(18px); -webkit-backdrop-filter: blur(18px);
  }
  .quick-bar {
    display: inline-flex; align-items: center; gap: 4px; padding: 3px; border-radius: 999px;
    background: var(--surface); border: 1px solid var(--border);
    backdrop-filter: blur(18px); -webkit-backdrop-filter: blur(18px);
  }
  .qbtn {
    border: none; background: transparent; color: var(--text-2);
    padding: 4px 10px; border-radius: 999px; font-size: 11.5px; font-weight: 550;
    cursor: pointer; transition: all .15s var(--ease);
  }
  .qbtn:hover { background: var(--surface-inset); color: var(--text-1); }
  .qbtn.on { background: var(--accent-soft); color: var(--accent); }
  .pager { display: inline-flex; align-items: center; gap: 6px; }
  .pager button {
    width: 22px; height: 22px; border-radius: 50%; border: 1px solid var(--border);
    background: var(--surface-solid); color: var(--text-1); cursor: pointer; font-weight: 650;
    display: inline-flex; align-items: center; justify-content: center;
  }
  .pager button:disabled { opacity: 0.35; cursor: not-allowed; }

  .canvas-area {
    flex: 1; min-height: 0;
    display: flex; align-items: center; justify-content: center;
    position: relative; perspective: 1600px;
  }

  .empty-drop {
    width: 100%; max-width: 430px; padding: 42px 30px; text-align: center;
    border-radius: 26px; background: var(--surface); border: 1.5px dashed var(--border-strong);
    backdrop-filter: blur(24px); cursor: pointer; transition: all .24s var(--ease);
    box-shadow: 0 18px 44px rgba(0,0,0,0.05);
  }
  .empty-drop:hover, .empty-drop.dragover {
    border-color: var(--accent); background: var(--surface-solid); transform: translateY(-2px);
    box-shadow: 0 22px 52px rgba(250,45,72,0.12);
  }
  .drop-emblem {
    width: 56px; height: 56px; border-radius: 17px; margin: 0 auto 14px;
    background: var(--accent-soft); color: var(--accent);
    display: flex; align-items: center; justify-content: center;
  }
  .empty-drop h3 { margin: 0 0 6px; font-size: 16px; font-weight: 680; letter-spacing: -0.02em; }
  .empty-drop p { margin: 0; font-size: 12.5px; color: var(--text-2); line-height: 1.6; }
  .empty-actions { display: flex; gap: 8px; justify-content: center; margin-top: 16px; }

  .paper-wrap {
    display: none; flex-direction: column; align-items: center; justify-content: center;
    width: 100%; height: 100%; min-height: 0;
  }
  .paper-stack {
    position: relative;
    height: min(100%, 580px); max-height: calc(100% - 24px);
    aspect-ratio: 210 / 297; max-width: 92%;
    transition: aspect-ratio .32s var(--ease), transform .32s var(--spring);
  }
  .paper-stack.landscape { aspect-ratio: 297 / 210; height: min(82%, 440px); max-height: calc(100% - 24px); }
  .paper-stack.stacked::before, .paper-stack.stacked::after {
    content: ""; position: absolute; inset: 0; border-radius: 4px; background: #fff;
    box-shadow: 0 4px 14px rgba(0,0,0,0.09); border: 0.5px solid rgba(0,0,0,0.07);
  }
  .paper-stack.stacked::before { transform: translate(7px, 7px) rotate(0.9deg); z-index: 0; opacity: 0.85; }
  .paper-stack.stacked::after { transform: translate(3.5px, 3.5px) rotate(0.4deg); z-index: 1; opacity: 0.93; }
  .paper-sheet {
    position: relative; z-index: 2; width: 100%; height: 100%; background: #fdfdfb;
    border-radius: 4px; box-shadow: var(--shadow-paper); overflow: hidden;
    display: flex; align-items: center; justify-content: center; cursor: grab;
  }
  .paper-sheet:active { cursor: grabbing; }
  #previewCanvas { width: 100%; height: 100%; display: block; }
  .stage-hint { margin-top: 8px; font-size: 11px; color: var(--text-3); user-select: none; flex-shrink: 0; }

  /* 激光扫描/打印动效 + 纸张弹入/出纸动效 */
  .laser-beam {
    position: absolute; left: 0; right: 0; height: 3px; z-index: 9; pointer-events: none; opacity: 0;
    background: linear-gradient(90deg, transparent, var(--accent), #ff7a8c, var(--accent), transparent);
    box-shadow: 0 0 18px 4px rgba(250,45,72,0.45);
  }
  .paper-sheet.scanning .laser-beam { opacity: 1; animation: laserSweep 1.1s var(--smooth) infinite; }
  @keyframes laserSweep { 0% { top: 0%; } 50% { top: 98%; } 100% { top: 0%; } }
  @keyframes dropIn { 0% { opacity: 0; transform: translateY(-18px) scale(0.96); } 100% { opacity: 1; transform: translateY(0) scale(1); } }
  @keyframes paperFeed {
    0% { transform: translateY(0) scale(1); opacity: 1; }
    45% { transform: translateY(-48px) scale(0.94); opacity: 0.25; }
    55% { transform: translateY(28px) scale(0.96); opacity: 0; }
    100% { transform: translateY(0) scale(1); opacity: 1; }
  }
  @keyframes flipNext {
    0% { opacity: 0.35; transform: translateX(34px) rotateY(-12deg) scale(0.955); }
    65% { opacity: 1; transform: translateX(-3px) rotateY(1.2deg) scale(1.006); }
    100% { opacity: 1; transform: translateX(0) rotateY(0deg) scale(1); }
  }
  @keyframes flipPrev {
    0% { opacity: 0.35; transform: translateX(-34px) rotateY(12deg) scale(0.955); }
    65% { opacity: 1; transform: translateX(3px) rotateY(-1.2deg) scale(1.006); }
    100% { opacity: 1; transform: translateX(0) rotateY(0deg) scale(1); }
  }
  @keyframes deckSwap {
    0% { opacity: 0; transform: translateY(20px) scale(0.945) rotate(-1.1deg); }
    65% { opacity: 1; transform: translateY(-3px) scale(1.008) rotate(0.2deg); }
    100% { opacity: 1; transform: translateY(0) scale(1) rotate(0deg); }
  }
  @keyframes paperMorph {
    0% { transform: scale(0.955); }
    55% { transform: scale(1.016); }
    100% { transform: scale(1); }
  }
  @keyframes rotPop {
    0% { transform: scale(0.94) rotate(-4deg); }
    60% { transform: scale(1.015) rotate(1deg); }
    100% { transform: scale(1) rotate(0deg); }
  }
  .paper-stack { transform-style: preserve-3d; will-change: transform; }
  .paper-stack.drop-in { animation: dropIn .44s var(--spring) both; }
  .paper-stack.printing { animation: paperFeed 1.2s var(--smooth) both; }
  .paper-stack.flip-next { animation: flipNext .38s var(--spring) both; }
  .paper-stack.flip-prev { animation: flipPrev .38s var(--spring) both; }
  .paper-stack.deck-swap { animation: deckSwap .42s var(--spring) both; }
  .paper-stack.paper-morph { animation: paperMorph .34s var(--spring) both; }
  .paper-stack.rot-pop { animation: rotPop .32s var(--spring) both; }

  /* 发票模式：直接在 A4 纸面上点选槽位（旋转/换位/删除） */
  .inv-overlay {
    position: absolute; inset: 0; z-index: 6; display: none; pointer-events: none;
  }
  .inv-overlay.active { display: grid; }
  .inv-overlay.grid-2 { grid-template-columns: 1fr; grid-template-rows: 1fr 1fr; }
  .inv-overlay.grid-4 { grid-template-columns: 1fr 1fr; grid-template-rows: 1fr 1fr; }
  .inv-overlay.grid-1 { grid-template-columns: 1fr; grid-template-rows: 1fr; }
  .inv-hit {
    position: relative; pointer-events: auto; cursor: pointer;
    border: 2px solid transparent; transition: border-color .15s, background .15s;
  }
  .inv-hit:hover { background: rgba(250,45,72,0.035); border-color: rgba(250,45,72,0.35); }
  .inv-hit.selected { border-color: var(--accent); background: rgba(250,45,72,0.045); }
  .inv-slot-bar {
    position: absolute; top: 8px; right: 8px;
    display: none; align-items: center; gap: 4px; padding: 3px 5px; border-radius: 999px;
    background: rgba(29,29,31,0.84); color: #fff; backdrop-filter: blur(12px);
    box-shadow: 0 6px 18px rgba(0,0,0,0.22);
  }
  .inv-hit:hover .inv-slot-bar, .inv-hit.selected .inv-slot-bar { display: inline-flex; }
  .inv-slot-bar button {
    border: none; background: transparent; color: #fff; cursor: pointer;
    padding: 3px 7px; border-radius: 999px; font-size: 11px; font-weight: 550;
  }
  .inv-slot-bar button:hover { background: rgba(255,255,255,0.18); }

  /* 底部统一悬浮文件栏（位于 stage padding-bottom 内，永不压纸） */
  .file-dock {
    position: absolute; left: 50%; bottom: 18px; transform: translateX(-50%);
    display: flex; align-items: center; gap: 6px; padding: 6px 8px;
    border-radius: 999px; background: var(--surface); border: 1px solid var(--border);
    backdrop-filter: blur(28px) saturate(180%); -webkit-backdrop-filter: blur(28px) saturate(180%);
    box-shadow: var(--shadow-dock); max-width: calc(100% - 36px); z-index: 8;
  }
  .dock-scroll {
    display: flex; align-items: center; gap: 6px; overflow-x: auto; max-width: 480px;
    padding: 2px; scroll-behavior: smooth;
  }
  .dock-scroll::-webkit-scrollbar { display: none; }
  .dock-chip {
    display: inline-flex; align-items: center; gap: 5px; padding: 5px 11px; border-radius: 999px;
    font-size: 11.5px; background: var(--surface-inset); color: var(--text-1);
    border: 1px solid transparent; cursor: pointer; white-space: nowrap; flex-shrink: 0; max-width: 205px;
    transition: all .18s var(--ease);
  }
  .dock-chip .fname { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 132px; display: inline-block; }
  .dock-chip .fpages { opacity: 0.78; font-size: 10.5px; flex-shrink: 0; }
  .dock-chip.active { background: var(--accent); color: #fff; box-shadow: 0 4px 12px rgba(250,45,72,0.28); }
  .dock-chip .x { opacity: 0.72; font-size: 12px; margin-left: 2px; flex-shrink: 0; }
  .dock-chip .x:hover { opacity: 1; }

  /* 右侧极简控制栏 */
  .inspector {
    background: var(--surface); border-left: 1px solid var(--border);
    backdrop-filter: blur(28px) saturate(180%); -webkit-backdrop-filter: blur(28px) saturate(180%);
    display: flex; flex-direction: column; overflow: hidden;
  }
  .mode-switch-wrap { padding: 14px 16px 10px; border-bottom: 1px solid var(--border); flex-shrink: 0; }
  .mode-switch {
    display: grid; grid-template-columns: repeat(3, 1fr); gap: 3px;
    padding: 3px; border-radius: 12px; background: var(--surface-inset);
  }
  .mode-switch button {
    border: none; background: transparent; color: var(--text-2);
    padding: 7px 6px; border-radius: 9px; font-size: 12.5px; font-weight: 600;
    cursor: pointer; transition: all .2s var(--ease);
  }
  .mode-switch button.active {
    background: var(--surface-solid); color: var(--accent);
    box-shadow: 0 2px 8px rgba(0,0,0,0.08);
  }

  .insp-body {
    flex: 1; overflow-y: auto; padding: 14px 16px 20px;
    display: flex; flex-direction: column; gap: 14px;
  }
  .insp-body::-webkit-scrollbar { width: 5px; }
  .insp-body::-webkit-scrollbar-thumb { background: var(--border-strong); border-radius: 99px; }
  .mode-pane { display: none; flex-direction: column; gap: 14px; }
  .mode-pane.active { display: flex; }

  .g-label {
    font-size: 11px; font-weight: 640; color: var(--text-2); letter-spacing: 0.02em;
    margin: 0 0 6px 2px; display: flex; justify-content: space-between; align-items: center;
  }
  .g-card {
    background: var(--surface-solid); border: 1px solid var(--border); border-radius: 15px;
    overflow: hidden;
  }
  .g-row {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 10px 13px; border-bottom: 1px solid var(--border); min-height: 42px;
  }
  .g-row:last-child { border-bottom: none; }
  .g-row label { font-size: 12.5px; color: var(--text-1); font-weight: 500; }
  .g-col { padding: 10px 13px; border-bottom: 1px solid var(--border); }
  .g-col:last-child { border-bottom: none; }
  .slider-head { display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px; }
  .slider-val { color: var(--accent); font-weight: 620; font-variant-numeric: tabular-nums; }

  .preset-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .preset-grid.cols-3 { grid-template-columns: repeat(3, 1fr); }
  .preset-tile {
    text-align: left; padding: 10px 11px; border-radius: 13px;
    background: var(--surface-solid); border: 1px solid var(--border);
    cursor: pointer; transition: all .18s var(--ease); color: var(--text-1);
  }
  .preset-tile:hover { border-color: var(--border-strong); transform: translateY(-1px); }
  .preset-tile.active { border-color: var(--accent); background: var(--accent-soft); }
  .preset-tile strong { display: block; font-size: 12.5px; font-weight: 640; }
  .preset-tile span { display: block; font-size: 10.5px; color: var(--text-2); margin-top: 2px; }

  .seg { display: inline-flex; padding: 2px; border-radius: 9px; background: var(--surface-inset); gap: 2px; }
  .seg button {
    border: none; background: transparent; color: var(--text-2);
    padding: 4px 9px; border-radius: 7px; font-size: 11.5px; font-weight: 560; cursor: pointer;
    transition: all .16s var(--ease);
  }
  .seg button.active { background: var(--surface-solid); color: var(--text-1); box-shadow: 0 1px 4px rgba(0,0,0,0.09); }

  .stepper { display: inline-flex; align-items: center; background: var(--surface-inset); border-radius: 9px; padding: 2px; }
  .stepper button {
    width: 26px; height: 24px; border: none; background: transparent; color: var(--text-1);
    font-size: 15px; cursor: pointer; border-radius: 7px;
  }
  .stepper button:hover { background: var(--surface-solid); }
  .stepper input {
    width: 36px; border: none; background: transparent; text-align: center;
    color: var(--text-1); font-weight: 650; font-size: 13px; outline: none;
  }

  .field {
    border: 1px solid var(--border); background: var(--surface-inset); color: var(--text-1);
    border-radius: 9px; padding: 6px 10px; font-size: 12px; outline: none;
  }
  .field:focus { border-color: var(--accent); background: var(--surface-solid); }
  input[type="range"] { width: 100%; accent-color: var(--accent); cursor: pointer; margin: 0; }

  .switch { position: relative; display: inline-block; width: 38px; height: 22px; flex-shrink: 0; }
  .switch input { opacity: 0; width: 0; height: 0; }
  .switch span {
    position: absolute; inset: 0; background: var(--border-strong); border-radius: 999px;
    transition: .2s; cursor: pointer;
  }
  .switch span::before {
    content: ""; position: absolute; width: 18px; height: 18px; left: 2px; top: 2px;
    background: #fff; border-radius: 50%; transition: .2s var(--spring); box-shadow: 0 1px 3px rgba(0,0,0,0.22);
  }
  .switch input:checked + span { background: var(--green); }
  .switch input:checked + span::before { transform: translateX(16px); }

  /* 高级折叠区 */
  details.adv-fold {
    background: var(--surface-solid); border: 1px solid var(--border); border-radius: 15px; overflow: hidden;
  }
  details.adv-fold summary {
    padding: 11px 13px; font-size: 12.5px; font-weight: 600; color: var(--text-2);
    cursor: pointer; list-style: none; display: flex; align-items: center; justify-content: space-between;
  }
  details.adv-fold summary::-webkit-details-marker { display: none; }
  details.adv-fold summary::after { content: "▾"; font-size: 12px; transition: transform .2s; }
  details.adv-fold[open] summary::after { transform: rotate(180deg); }
  details.adv-fold[open] summary { border-bottom: 1px solid var(--border); color: var(--text-1); }

  /* 发票统计条 */
  .inv-stats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
  .inv-stat {
    background: var(--surface-solid); border: 1px solid var(--border); border-radius: 13px;
    padding: 9px 8px; text-align: center;
  }
  .inv-stat .n { font-size: 17px; font-weight: 720; letter-spacing: -0.02em; font-variant-numeric: tabular-nums; }
  .inv-stat .n.accent { color: var(--accent); }
  .inv-stat .l { font-size: 10.5px; color: var(--text-2); margin-top: 2px; }

  .copy-slots { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .copy-slot {
    padding: 12px 10px; border-radius: 13px; background: var(--surface-solid);
    border: 1.5px dashed var(--border-strong); text-align: center; cursor: pointer;
    transition: all .18s var(--ease);
  }
  .copy-slot:hover { border-color: var(--accent); }
  .copy-slot.filled { border-style: solid; border-color: var(--green); background: rgba(52,199,89,0.08); }
  .copy-slot strong { display: block; font-size: 12.5px; }
  .copy-slot span { display: block; font-size: 11px; color: var(--text-2); margin-top: 3px; }

  .insp-foot {
    padding: 12px 16px; border-top: 1px solid var(--border);
    background: var(--surface-solid); display: flex; align-items: center; justify-content: space-between; gap: 10px;
    flex-shrink: 0;
  }
  .foot-meta strong { display: block; font-size: 13px; font-weight: 660; }
  .foot-meta span { display: block; font-size: 11px; color: var(--text-2); margin-top: 1px; }

  .btn {
    border: 1px solid var(--border); background: var(--surface-solid); color: var(--text-1);
    padding: 7px 13px; border-radius: 999px; font-size: 12px; font-weight: 580;
    cursor: pointer; transition: all .16s var(--ease); display: inline-flex; align-items: center; justify-content: center; gap: 5px;
    white-space: nowrap;
  }
  .btn:hover { border-color: var(--border-strong); background: var(--surface-inset); }
  .btn:active { transform: scale(0.97); }
  .btn:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn-primary {
    background: var(--accent); color: #fff; border-color: transparent;
    box-shadow: 0 6px 18px rgba(250,45,72,0.28);
  }
  .btn-primary:hover { background: var(--accent-hover); border-color: transparent; }
  .btn-danger { color: var(--red); border-color: rgba(255,59,48,0.25); }

  /* 右上角点击弹出的毛玻璃设备抽屉 */
  .drawer-mask {
    position: fixed; inset: 0; background: rgba(0,0,0,0.24); backdrop-filter: blur(4px);
    z-index: 40; opacity: 0; pointer-events: none; transition: opacity .24s var(--ease);
  }
  .drawer-mask.open { opacity: 1; pointer-events: auto; }
  .drawer {
    position: fixed; top: 0; right: 0; bottom: 0; width: 410px; max-width: 92vw;
    background: var(--surface); border-left: 1px solid var(--border);
    backdrop-filter: blur(36px) saturate(190%); -webkit-backdrop-filter: blur(36px) saturate(190%);
    box-shadow: var(--shadow-drawer); z-index: 41;
    transform: translateX(104%); transition: transform .32s var(--smooth);
    display: flex; flex-direction: column; overflow: hidden;
  }
  .drawer.open { transform: translateX(0); }
  .drawer-head {
    padding: 18px 20px 14px; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between;
  }
  .drawer-head h2 { margin: 0; font-size: 17px; font-weight: 700; letter-spacing: -0.02em; }
  .drawer-body {
    flex: 1; overflow-y: auto; padding: 16px 20px 26px;
    display: flex; flex-direction: column; gap: 16px;
  }

  .meter-wrap { padding: 12px 14px; display: flex; flex-direction: column; gap: 11px; }
  .meter-row { display: flex; flex-direction: column; gap: 5px; }
  .meter-head { display: flex; justify-content: space-between; font-size: 12px; }
  .meter-bar { height: 7px; border-radius: 999px; background: var(--surface-inset); overflow: hidden; }
  .meter-bar > i { display: block; height: 100%; border-radius: 999px; background: var(--accent); transition: width .4s var(--smooth); }
  .meter-bar.drum > i { background: var(--green); }
  .tel-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; padding: 0 14px 12px; }
  .tel-box { background: var(--surface-inset); border-radius: 11px; padding: 9px 11px; }
  .tel-box span { display: block; font-size: 10.5px; color: var(--text-2); }
  .tel-box strong { display: block; font-size: 14px; margin-top: 2px; font-weight: 680; }

  .util-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .job-row {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 9px 12px; border-bottom: 1px solid var(--border); font-size: 12px;
  }
  .job-row:last-child { border-bottom: none; }

  .toast {
    position: fixed; left: 50%; top: 74px; transform: translate(-50%, -12px);
    background: rgba(29,29,31,0.90); color: #fff; padding: 9px 16px; border-radius: 999px;
    font-size: 12.5px; font-weight: 540; backdrop-filter: blur(18px);
    box-shadow: 0 10px 28px rgba(0,0,0,0.22); z-index: 60;
    opacity: 0; pointer-events: none; transition: all .24s var(--spring);
    max-width: 82vw; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .toast.show { opacity: 1; transform: translate(-50%, 0); }

  /* 打印指令回执悬浮卡（清晰展示发送状态与完成回执） */
  .job-banner {
    position: fixed; left: 50%; top: 72px; transform: translate(-50%, -18px) scale(0.96);
    display: flex; align-items: center; gap: 12px;
    padding: 11px 14px 11px 13px; border-radius: 18px;
    background: var(--surface-solid); border: 1px solid var(--border-strong);
    box-shadow: 0 18px 46px rgba(0,0,0,0.16); backdrop-filter: blur(28px);
    z-index: 55; opacity: 0; pointer-events: none; max-width: min(560px, 90vw);
    transition: all .28s var(--spring);
  }
  .job-banner.show { opacity: 1; pointer-events: auto; transform: translate(-50%, 0) scale(1); }
  .jb-ico {
    width: 32px; height: 32px; border-radius: 50%; flex-shrink: 0;
    display: flex; align-items: center; justify-content: center; font-weight: 750; font-size: 15px;
    background: var(--accent-soft); color: var(--accent);
  }
  .job-banner.ok .jb-ico { background: rgba(52,199,89,0.14); color: var(--green); }
  .job-banner.err .jb-ico { background: rgba(255,59,48,0.14); color: var(--red); }
  .jb-body { min-width: 0; flex: 1; }
  .jb-title { font-size: 13px; font-weight: 680; color: var(--text-1); line-height: 1.25; }
  .jb-detail { font-size: 11.5px; color: var(--text-2); margin-top: 2px; line-height: 1.4; }
  .jb-acts { display: flex; align-items: center; gap: 5px; flex-shrink: 0; }
  .ic { width: 16px; height: 16px; stroke: currentColor; fill: none; stroke-width: 1.9; stroke-linecap: round; stroke-linejoin: round; }
</style>
</head>
<body>
<div class="app">
  <!-- 顶部极简栏 -->
  <header class="topbar">
    <div class="brand-head">
      <h1 id="topbarTitle">Brother DCP-L2548DW</h1>
      <p id="topbarSub">正在读取本机打印状态...</p>
    </div>
    <button class="status-pill" id="printerPill" onclick="toggleDrawer(true)">
      <span class="pill-icon">
        <svg class="ic" viewBox="0 0 24 24"><polyline points="6 9 6 2 18 2 18 9"/><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/><rect x="6" y="14" width="12" height="8"/></svg>
      </span>
      <span class="pill-meta">
        <strong id="pillName">Brother DCP-L2548DW</strong>
        <span><i class="dot" id="pillDot"></i><em id="pillState" style="font-style:normal;">连接中</em></span>
      </span>
      <span class="pill-chev">▾</span>
    </button>
  </header>

  <!-- 统一单画布工作台 -->
  <main class="studio">
    <section class="stage" id="dropzone">
      <div class="stage-bar">
        <div class="stage-pill"><span id="paperMetaTag">A4 · 单面 · 准备就绪</span></div>
        <div class="quick-bar" id="quickBar" style="display:none;">
          <button class="qbtn" onclick="quickRotate()">↻ 旋转</button>
          <button class="qbtn" id="qCleanBtn" onclick="quickToggleClean()">✦ 去灰底</button>
          <button class="qbtn" id="qDuplexBtn" onclick="quickToggleDuplex()">⇅ 双面</button>
          <button class="qbtn" onclick="centerPaper()">⌖ 回正</button>
          <button class="qbtn" onclick="clearCurrentMode()">✕ 清空</button>
        </div>
        <div class="stage-pill pager" id="pagerPill" style="display:none;">
          <button onclick="stepSheet(-1)" id="prevSheetBtn">‹</button>
          <span id="sheetCounter">第 1 / 1 张</span>
          <button onclick="stepSheet(1)" id="nextSheetBtn">›</button>
        </div>
      </div>

      <div class="canvas-area">
        <div class="empty-drop" id="emptyDrop" onclick="document.getElementById('fileInput').click()">
          <div class="drop-emblem">
            <svg class="ic" style="width:26px;height:26px;" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>
          </div>
          <h3 id="emptyTitle">拖入文件或电子发票，或 Ctrl+V 粘贴截图</h3>
          <p id="emptyDesc">同一画布支持普通文档打印、多张电子发票 300DPI 上下两拼，以及免驱一键扫描复印。</p>
          <div class="empty-actions" onclick="event.stopPropagation()">
            <button class="btn btn-primary" onclick="document.getElementById('fileInput').click()">选择文件 / 发票</button>
            <button class="btn" id="emptyScanBtn" onclick="scanDirect()">从打印机扫描</button>
          </div>
        </div>

        <div class="paper-wrap" id="paperWrap">
          <div class="paper-stack" id="paperStack">
            <div class="paper-sheet" id="paperSheet">
              <div class="laser-beam"></div>
              <canvas id="previewCanvas" width="827" height="1169"></canvas>
              <div class="inv-overlay" id="invOverlay"></div>
            </div>
          </div>
          <div class="stage-hint" id="stageHint">拖拽纸面可调位置，滚轮缩放，双击回正居中</div>
        </div>
      </div>

      <!-- 底部统一输入浮栏 -->
      <div class="file-dock">
        <div class="dock-scroll" id="fileStrip">
          <span style="font-size:12px; color:var(--text-3); padding:0 10px;">未导入文件</span>
        </div>
        <button class="btn" id="dockScanBtn" style="padding:5px 11px; font-size:11.5px; flex-shrink:0;" onclick="scanDirect()">扫描直入</button>
        <button class="btn" style="padding:5px 12px; font-size:11.5px; flex-shrink:0;" onclick="document.getElementById('fileInput').click()">+ 添加文件</button>
      </div>
      <input type="file" id="fileInput" multiple style="display:none" accept=".pdf,.png,.jpg,.jpeg,.bmp,.webp,.gif,.txt" />
      <input type="file" id="copyFileFront" style="display:none" accept="image/*" />
      <input type="file" id="copyFileBack" style="display:none" accept="image/*" />
    </section>

    <!-- 右侧极简控制栏（3 模式切换） -->
    <aside class="inspector">
      <div class="mode-switch-wrap">
        <div class="mode-switch" id="modeSwitch">
          <button class="active" data-mode="print" onclick="switchMode('print', this)">普通打印</button>
          <button data-mode="invoice" onclick="switchMode('invoice', this)">发票两拼</button>
          <button data-mode="copy" onclick="switchMode('copy', this)">复印 / 证件</button>
        </div>
      </div>

      <div class="insp-body">
        <!-- 模式 1：普通打印 -->
        <div class="mode-pane active" id="pane-print">
          <div>
            <div class="g-label">快捷场景</div>
            <div class="preset-grid">
              <button class="preset-tile active" onclick="applyPreset('single', this)"><strong>标准单面</strong><span>A4 · 激光清晰</span></button>
              <button class="preset-tile" onclick="applyPreset('duplex', this)"><strong>双面省纸</strong><span>长边翻页 · 省 50%</span></button>
              <button class="preset-tile" onclick="applyPreset('clean', this)"><strong>扫描件去灰底</strong><span>白底纯净 · 字迹锐利</span></button>
              <button class="preset-tile" onclick="applyPreset('ppt4up', this)"><strong>讲义 4 合 1</strong><span>横向 4 拼 · 带边框</span></button>
            </div>
          </div>

          <div>
            <div class="g-label">打印设置</div>
            <div class="g-card">
              <div class="g-row">
                <label>打印份数</label>
                <div class="stepper">
                  <button type="button" onclick="stepVal('copies', -1)">−</button>
                  <input type="number" id="copies" value="1" min="1" max="99" oninput="renderStage()" />
                  <button type="button" onclick="stepVal('copies', 1)">+</button>
                </div>
              </div>
              <div class="g-row">
                <label>双面打印</label>
                <div class="seg" id="sidesSeg">
                  <button type="button" class="active" data-val="one-sided" onclick="pickSeg('sides', this)">单面</button>
                  <button type="button" data-val="two-sided-long-edge" onclick="pickSeg('sides', this)">长边</button>
                  <button type="button" data-val="two-sided-short-edge" onclick="pickSeg('sides', this)">短边</button>
                </div>
              </div>
              <div class="g-row">
                <label>纸张方向</label>
                <div class="seg" id="oriSeg">
                  <button type="button" class="active" data-val="3" onclick="pickSeg('orientation', this)">纵向</button>
                  <button type="button" data-val="4" onclick="pickSeg('orientation', this)">横向</button>
                </div>
              </div>
              <div class="g-row">
                <label>纸张尺寸</label>
                <select class="field" id="media" onchange="renderStage(); playPaperAnim('paper-morph');">
                  <option value="iso_a4_210x297mm">A4 (210 × 297 mm)</option>
                  <option value="iso_a5_148x210mm">A5 (148 × 210 mm)</option>
                  <option value="jis_b5_182x257mm">B5 (182 × 257 mm)</option>
                  <option value="na_letter_8.5x11in">Letter</option>
                </select>
              </div>
              <div class="g-row">
                <label>打印质量</label>
                <div class="seg" id="qualSeg">
                  <button type="button" data-val="3" onclick="pickSeg('quality', this)">省墨</button>
                  <button type="button" class="active" data-val="4" onclick="pickSeg('quality', this)">标准</button>
                  <button type="button" data-val="5" onclick="pickSeg('quality', this)">高清</button>
                </div>
              </div>
            </div>
          </div>

          <details class="adv-fold">
            <summary>高级微调（缩放 · 边距 · 拼版 · 水印）</summary>
            <div>
              <div class="g-col">
                <div class="slider-head"><span>自由缩放</span><span class="slider-val" id="scaleVal">100%</span></div>
                <input type="range" id="scaleRange" min="25" max="220" value="100" oninput="renderStage()" />
              </div>
              <div class="g-col">
                <div class="slider-head"><span>统一页边距</span><span class="slider-val" id="marginVal">8 mm</span></div>
                <input type="range" id="marginAll" min="0" max="30" value="8" oninput="renderStage()" />
              </div>
              <div class="g-row">
                <label>每张拼版</label>
                <div class="seg" id="nupSeg">
                  <button type="button" class="active" data-val="1" onclick="pickSeg('number_up', this)">1</button>
                  <button type="button" data-val="2" onclick="pickSeg('number_up', this)">2合1</button>
                  <button type="button" data-val="4" onclick="pickSeg('number_up', this)">4合1</button>
                </div>
              </div>
              <div class="g-row">
                <label>页码范围</label>
                <input class="field" id="pageRanges" placeholder="如 1-3, 5（留空全打）" style="width:155px;" oninput="renderStage()" />
              </div>
              <div class="g-row">
                <label>去灰底增强</label>
                <label class="switch"><input type="checkbox" id="cleanToggle" onchange="renderStage()" /><span></span></label>
              </div>
              <div class="g-row">
                <label>文字水印</label>
                <input class="field" id="watermarkText" placeholder="留空不加水印" style="width:155px;" oninput="renderStage()" />
              </div>
            </div>
          </details>
        </div>

        <!-- 模式 2：发票两拼（300DPI 矢量直渲 + 红章保留） -->
        <div class="mode-pane" id="pane-invoice">
          <div class="inv-stats">
            <div class="inv-stat"><div class="n" id="invStatTotal">0</div><div class="l">已导入发票</div></div>
            <div class="inv-stat"><div class="n accent" id="invStatSheets">0</div><div class="l">拼成纸张</div></div>
            <div class="inv-stat"><div class="n" id="invStatSaved">0</div><div class="l">省纸张数</div></div>
          </div>

          <div>
            <div class="g-label">拼版规格</div>
            <div class="preset-grid cols-3">
              <button class="preset-tile active" id="invMode2up" onclick="setInvMode('a4_2up', this)"><strong>A4 上下2拼</strong><span>210×140 贴满</span></button>
              <button class="preset-tile" id="invMode4up" onclick="setInvMode('a4_4up', this)"><strong>A4 四拼</strong><span>小额/高速票</span></button>
              <button class="preset-tile" id="invModeA5" onclick="setInvMode('a5_1up', this)"><strong>A5 半张</strong><span>专用发票纸</span></button>
            </div>
          </div>

          <div>
            <div class="g-label">300DPI 财税画质与排版</div>
            <div class="g-card">
              <div class="g-row">
                <label>红章与浅色框线加深</label>
                <label class="switch"><input type="checkbox" id="invRedBoost" checked onchange="renderStage()" /><span></span></label>
              </div>
              <div class="g-row">
                <label>中间裁切虚线 + ✂</label>
                <label class="switch"><input type="checkbox" id="invCutLine" checked onchange="renderStage()" /><span></span></label>
              </div>
              <div class="g-row">
                <label>竖版票自动转横对齐</label>
                <label class="switch"><input type="checkbox" id="invAutoRot" checked onchange="renderStage()" /><span></span></label>
              </div>
              <div class="g-row">
                <label>智能去多余白边</label>
                <label class="switch"><input type="checkbox" id="invAutoTrim" checked onchange="renderStage()" /><span></span></label>
              </div>
              <div class="g-row">
                <label>左侧装订留白</label>
                <div class="seg" id="invBindSeg">
                  <button type="button" class="active" data-val="0" onclick="pickInvBind(this)">无</button>
                  <button type="button" data-val="8" onclick="pickInvBind(this)">8mm</button>
                  <button type="button" data-val="15" onclick="pickInvBind(this)">15mm</button>
                </div>
              </div>
              <div class="g-row">
                <label>打印份数</label>
                <div class="stepper">
                  <button type="button" onclick="stepVal('invCopies', -1)">−</button>
                  <input type="number" id="invCopies" value="1" min="1" max="99" oninput="renderStage()" />
                  <button type="button" onclick="stepVal('invCopies', 1)">+</button>
                </div>
              </div>
            </div>
          </div>

          <div style="font-size:11.5px; color:var(--text-2); line-height:1.55; padding:0 2px;">
            提示：直接点击左侧 A4 纸面上的任意一张发票，即可单独<b>旋转 90°</b>、<b>换位</b>或<b>移除</b>；输出时 PDF 会直接按 300DPI 矢量重绘，保证税号、二维码与红章清晰。
          </div>
        </div>

        <!-- 模式 3：复印 / 证件 -->
        <div class="mode-pane" id="pane-copy">
          <div>
            <div class="g-label">复印模式</div>
            <div class="preset-grid">
              <button class="preset-tile active" id="copyModeNormal" onclick="setCopyMode('normal', this)"><strong>普通文档复印</strong><span>放纸即扫 · 清晰直出</span></button>
              <button class="preset-tile" id="copyModeId" onclick="setCopyMode('idcard', this)"><strong>身份证正反拼页</strong><span>正反居中拼在同一张 A4</span></button>
            </div>
          </div>

          <div id="copyIdSlots" style="display:none;">
            <div class="g-label">证件正反面采集</div>
            <div class="copy-slots">
              <div class="copy-slot" id="slotFront" onclick="copyTriggerScan('front')">
                <strong>① 采集正面</strong>
                <span id="slotFrontTxt">点此直扫原稿</span>
              </div>
              <div class="copy-slot" id="slotBack" onclick="copyTriggerScan('back')">
                <strong>② 采集反面</strong>
                <span id="slotBackTxt">点此直扫原稿</span>
              </div>
            </div>
            <div style="display:flex; gap:8px; margin-top:8px;">
              <button class="btn" style="flex:1; font-size:11.5px;" onclick="document.getElementById('copyFileFront').click()">选正面图</button>
              <button class="btn" style="flex:1; font-size:11.5px;" onclick="document.getElementById('copyFileBack').click()">选反面图</button>
            </div>
          </div>

          <div>
            <div class="g-label">复印参数</div>
            <div class="g-card">
              <div class="g-row">
                <label>复印份数</label>
                <div class="stepper">
                  <button type="button" onclick="stepVal('copyCopies', -1)">−</button>
                  <input type="number" id="copyCopies" value="1" min="1" max="99" oninput="renderStage()" />
                  <button type="button" onclick="stepVal('copyCopies', 1)">+</button>
                </div>
              </div>
              <div class="g-row">
                <label>双面输出</label>
                <div class="seg" id="copySidesSeg">
                  <button type="button" class="active" data-val="one-sided" onclick="pickCopySides(this)">单面</button>
                  <button type="button" data-val="two-sided-long-edge" onclick="pickCopySides(this)">长边双面</button>
                </div>
              </div>
              <div class="g-col">
                <div class="slider-head"><span>复印浓度</span><span class="slider-val" id="copyContrastVal">+20</span></div>
                <input type="range" id="copyContrast" min="-30" max="80" value="20" oninput="renderStage()" />
              </div>
              <div class="g-row">
                <label>自动去灰底漂白</label>
                <label class="switch"><input type="checkbox" id="copyClean" checked onchange="renderStage()" /><span></span></label>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- 唯一底部操作栏 -->
      <div class="insp-foot">
        <div class="foot-meta">
          <strong id="footSummary">等待导入文件</strong>
          <span id="footSub">Win32 硬件直打引擎</span>
        </div>
        <div style="display:flex; gap:6px; align-items:center;">
          <button class="btn" id="secondaryActionBtn" style="display:none; padding:9px 12px;" onclick="saveCopyImage()">保存扫描件</button>
          <button class="btn btn-primary" id="primaryActionBtn" style="padding:9px 18px; font-size:13px;" onclick="handlePrimaryAction()">立即打印</button>
        </div>
      </div>
    </aside>
  </main>
</div>

<!-- 右上角设备抽屉（按需读取状态、耗材、队列与连接设置，零后台静默轮询） -->
<div class="drawer-mask" id="drawerMask" onclick="toggleDrawer(false)"></div>
<aside class="drawer" id="deviceDrawer">
  <div class="drawer-head">
    <h2>设备与实时状态</h2>
    <div style="display:flex; gap:6px;">
      <button class="btn" style="padding:5px 11px; font-size:11.5px;" onclick="refreshDrawerData()">刷新状态</button>
      <button class="btn" style="padding:5px 10px;" onclick="toggleDrawer(false)">✕</button>
    </div>
  </div>
  <div class="drawer-body">
    <!-- 实时耗材与印量 -->
    <div>
      <div class="g-label"><span>硬件实时信息（按需 IPP / 内置状态页）</span><span id="telIpTag" style="font-weight:500;">--</span></div>
      <div class="g-card">
        <div class="meter-wrap">
          <div class="meter-row">
            <div class="meter-head"><span>碳粉剩余量</span><strong id="tonerVal">--</strong></div>
            <div class="meter-bar"><i id="tonerBar" style="width:0%"></i></div>
          </div>
          <div class="meter-row">
            <div class="meter-head"><span>硒鼓寿命</span><strong id="drumVal">--</strong></div>
            <div class="meter-bar drum"><i id="drumBar" style="width:0%"></i></div>
          </div>
        </div>
        <div class="tel-grid">
          <div class="tel-box"><span>液晶屏实时状态</span><strong id="lcdVal">就绪</strong></div>
          <div class="tel-box"><span>累计打印总页数</span><strong id="pageCountVal">--</strong></div>
        </div>
      </div>
    </div>

    <!-- 常用工具 -->
    <div>
      <div class="g-label">快捷工具</div>
      <div class="util-grid">
        <button class="btn" onclick="openDriverProps()">Brother 驱动属性</button>
        <button class="btn" onclick="printTestPage()">打印测试页</button>
        <button class="btn" onclick="toggleTheme()">切换深浅外观</button>
        <button class="btn" onclick="openScansFolder()">打开扫描文件夹</button>
      </div>
    </div>

    <!-- 连接与 IP 配置 -->
    <div>
      <div class="g-label">连接方式</div>
      <div class="g-card">
        <div class="g-row">
          <label>打印通道</label>
          <div class="seg" id="connModeSeg">
            <button type="button" class="active" data-val="windows" onclick="setConnMode('windows', this)">本机直打</button>
            <button type="button" data-val="ipp" onclick="setConnMode('ipp', this)">局域网 IPP</button>
          </div>
        </div>
        <div class="g-row">
          <label>本机打印机</label>
          <select class="field" id="winPrinterSel" style="width:190px;"></select>
        </div>
        <div class="g-row">
          <label>打印机 IP</label>
          <div style="display:flex; gap:6px; align-items:center;">
            <input class="field" id="printerIpInput" placeholder="如 192.168.1.50" style="width:128px;" />
            <button class="btn" style="padding:5px 10px; font-size:11.5px;" onclick="saveConnConfig()">保存</button>
          </div>
        </div>
        <div class="g-row">
          <label>局域网发现</label>
          <div style="display:flex; gap:6px;">
            <button class="btn" style="padding:5px 10px; font-size:11.5px;" id="discoverBtn" onclick="discoverPrinters()">查找打印机</button>
            <button class="btn" style="padding:5px 10px; font-size:11.5px;" onclick="installDriver()">安装驱动</button>
          </div>
        </div>
      </div>
      <div id="discoverBox" style="margin-top:8px; display:flex; flex-direction:column; gap:6px;"></div>
    </div>

    <!-- 实时队列 -->
    <div>
      <div class="g-label">
        <span>当前打印队列 (<b id="queueCount">0</b>)</span>
        <button class="btn btn-danger" style="padding:3px 9px; font-size:11px;" onclick="clearAllJobs()">清空队列</button>
      </div>
      <div class="g-card" id="jobsBox"><div class="job-row" style="color:var(--text-3);">暂无排队任务</div></div>
    </div>

    <!-- 最近记录 -->
    <div>
      <div class="g-label">最近打印记录</div>
      <div class="g-card" id="historyBox"><div class="job-row" style="color:var(--text-3);">暂无记录</div></div>
    </div>

    <!-- 版本清理与退出 -->
    <div>
      <div class="g-label">程序管理</div>
      <div class="util-grid">
        <button class="btn" onclick="resetOldConfig()">清理旧配置缓存</button>
        <button class="btn btn-danger" onclick="shutdownApp()">彻底退出后台</button>
      </div>
    </div>
  </div>
</aside>

<div class="toast" id="toast"></div>
<div class="job-banner" id="jobBanner" onmouseenter="clearTimeout(jobBannerTimer)" onmouseleave="scheduleHideJobBanner(5000)">
  <div class="jb-ico" id="jbIco">✓</div>
  <div class="jb-body">
    <div class="jb-title" id="jbTitle">已下发打印指令</div>
    <div class="jb-detail" id="jbDetail"></div>
  </div>
  <div class="jb-acts">
    <button class="btn" style="padding:4px 10px; font-size:11px;" onclick="hideJobBanner(); toggleDrawer(true);">查看队列</button>
    <button class="btn" style="padding:4px 8px; font-size:11px;" onclick="hideJobBanner()">✕</button>
  </div>
</div>

<script>
const state = {
  mode: 'print', // print | invoice | copy
  printerName: 'Brother DCP-L2548DW',
  connMode: 'windows',
  // Print state
  files: [], activeIdx: -1, sheetIdx: 0,
  sides: 'one-sided', orientation: 3, quality: 4, number_up: 1, rotation: 0,
  offsetX: 0, offsetY: 0,
  // Invoice state (stores pdfDoc + pageNum for true 300DPI direct vector render!)
  invItems: [], invMode: 'a4_2up', invBindMm: 0, invSheetIdx: 0, invSelectedSlot: -1,
  // Copy state
  copyMode: 'normal', copySides: 'one-sided', copyFront: null, copyBack: null, lastScanUrl: '',
};

let toastTimer = null;
function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg; el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 2800);
}
let jobBannerTimer = null;
function showJobBanner(kind, title, detail, autoMs = 9000) {
  const el = document.getElementById('jobBanner');
  el.className = 'job-banner show ' + (kind || '');
  document.getElementById('jbIco').textContent = kind === 'ok' ? '✓' : (kind === 'err' ? '!' : '⋯');
  document.getElementById('jbTitle').textContent = title;
  document.getElementById('jbDetail').textContent = detail;
  clearTimeout(jobBannerTimer);
  if (autoMs > 0) jobBannerTimer = setTimeout(() => el.classList.remove('show'), autoMs);
}
function scheduleHideJobBanner(ms) {
  clearTimeout(jobBannerTimer);
  jobBannerTimer = setTimeout(() => document.getElementById('jobBanner').classList.remove('show'), ms);
}
function hideJobBanner() {
  clearTimeout(jobBannerTimer);
  document.getElementById('jobBanner').classList.remove('show');
}
function escapeHtml(s) { return String(s||'').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m])); }
async function fetchJson(url, opts) { const r = await fetch(url, opts); return await r.json(); }

// ---------- 主题与抽屉 ----------
function applyTheme(t) {
  document.documentElement.dataset.theme = t === 'dark' ? 'dark' : 'light';
}
async function toggleTheme() {
  const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  applyTheme(next);
  await fetchJson('/api/config', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ theme: next }) });
}
function toggleDrawer(open) {
  document.getElementById('drawerMask').classList.toggle('open', open);
  document.getElementById('deviceDrawer').classList.toggle('open', open);
  if (open) refreshDrawerData();
}

// ---------- 按需状态 & 硬件遥测（零后台轮询，零 SNMP） ----------
async function loadConfig() {
  try {
    const cfg = await fetchJson('/api/config');
    if (cfg.theme) applyTheme(cfg.theme);
    state.connMode = cfg.mode || 'windows';
    state.printerName = (cfg.mode === 'windows' ? cfg.windows_printer : cfg.printer_ip) || 'Brother DCP-L2548DW';
    syncPrinterTitle();
    document.getElementById('printerIpInput').value = cfg.printer_ip || '';
    document.querySelectorAll('#connModeSeg button').forEach(b => b.classList.toggle('active', b.dataset.val === state.connMode));
    const sel = document.getElementById('winPrinterSel');
    const list = cfg.windows_printers || [];
    sel.innerHTML = list.length
      ? list.map(p => `<option value="${escapeHtml(p.Name)}" ${p.Name===cfg.windows_printer?'selected':''}>${escapeHtml(p.Name)}</option>`).join('')
      : `<option value="${escapeHtml(cfg.windows_printer||state.printerName)}">${escapeHtml(cfg.windows_printer||state.printerName)}</option>`;
  } catch {}
}

function syncPrinterTitle() {
  const name = state.printerName || 'Brother DCP-L2548DW';
  document.getElementById('topbarTitle').textContent = name;
  document.getElementById('pillName').textContent = name;
  document.title = name;
}

async function loadStatus() {
  try {
    const st = await fetchJson('/api/status');
    if (st.model) { state.printerName = st.model; syncPrinterTitle(); }
    const dot = document.getElementById('pillDot');
    dot.className = 'dot ' + (st.online ? 'ok' : 'err');
    const tel = st.telemetry || {};
    const parts = [st.online ? (tel.lcd_text || st.state_text || '就绪') : (st.message || '离线')];
    if (typeof tel.toner_pct === 'number') parts.push(`碳粉 ${tel.toner_pct}%`);
    if (typeof tel.drum_pct === 'number') parts.push(`硒鼓 ${tel.drum_pct}%`);
    if (typeof tel.page_count === 'number') parts.push(`累计 ${tel.page_count.toLocaleString()} 页`);
    document.getElementById('topbarSub').textContent = parts.join(' · ');
    document.getElementById('pillState').textContent = st.online
      ? (typeof tel.toner_pct === 'number' ? `就绪 · 碳粉 ${tel.toner_pct}%` : (st.state_text || '就绪'))
      : '未连接';

    // Update drawer telemetry
    document.getElementById('telIpTag').textContent = st.ip || st.port || '本地端口';
    const hasToner = typeof tel.toner_pct === 'number';
    const hasDrum = typeof tel.drum_pct === 'number';
    document.getElementById('tonerVal').textContent = hasToner ? tel.toner_pct + '%' : '需局域网 IP';
    document.getElementById('tonerBar').style.width = hasToner ? tel.toner_pct + '%' : '0%';
    document.getElementById('drumVal').textContent = hasDrum ? tel.drum_pct + '%' : '需局域网 IP';
    document.getElementById('drumBar').style.width = hasDrum ? tel.drum_pct + '%' : '0%';
    document.getElementById('lcdVal').textContent = tel.lcd_text || (st.online ? '就绪' : '离线');
    document.getElementById('pageCountVal').textContent = typeof tel.page_count === 'number' ? tel.page_count.toLocaleString() + ' 页' : '--';
  } catch {
    document.getElementById('pillState').textContent = '状态读取失败';
  }
}

async function loadJobsAndHistory() {
  try {
    const j = await fetchJson('/api/jobs');
    const jobs = j.jobs || [];
    document.getElementById('queueCount').textContent = jobs.length;
    document.getElementById('jobsBox').innerHTML = jobs.length
      ? jobs.map(x => `<div class="job-row"><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(x.DocumentName||x.name||'打印任务')}</span><span style="color:var(--text-2);flex-shrink:0;">${escapeHtml(x.JobStatus||x.state||'排队中')}</span></div>`).join('')
      : '<div class="job-row" style="color:var(--text-3);">当前无排队任务</div>';
  } catch {}
  try {
    const h = await fetchJson('/api/history');
    const hist = (h.history || []).slice(0, 8);
    document.getElementById('historyBox').innerHTML = hist.length
      ? hist.map(x => `<div class="job-row"><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(x.file||x.name||'打印文档')}</span><span style="color:var(--text-2);flex-shrink:0;">${escapeHtml(x.time||'')} · ${x.copies||1}份</span></div>`).join('')
      : '<div class="job-row" style="color:var(--text-3);">暂无打印记录</div>';
  } catch {}
}

async function refreshDrawerData() {
  await Promise.all([loadStatus(), loadJobsAndHistory()]);
}

function setConnMode(m, btn) {
  state.connMode = m;
  btn.parentElement.querySelectorAll('button').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
}
async function saveConnConfig() {
  const payload = {
    mode: state.connMode,
    windows_printer: document.getElementById('winPrinterSel').value,
    printer_ip: document.getElementById('printerIpInput').value.trim(),
  };
  await fetchJson('/api/config', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload) });
  toast('连接设置已保存');
  await loadConfig(); await loadStatus();
}
async function discoverPrinters() {
  const btn = document.getElementById('discoverBtn');
  btn.disabled = true; btn.textContent = '查找中...';
  try {
    const r = await fetchJson('/api/discover');
    const lans = r.lan_printers || [];
    const box = document.getElementById('discoverBox');
    if (!lans.length) {
      box.innerHTML = '<div style="font-size:11.5px; color:var(--text-2); padding:4px 2px;">未发现新的局域网 IPP 设备，可直接手填打印机 IP。</div>';
    } else {
      box.innerHTML = lans.map(p => `<div class="g-card" style="padding:8px 12px; display:flex; justify-content:space-between; align-items:center;">
        <div><strong style="font-size:12px;">${escapeHtml(p.model||'局域网打印机')}</strong><div style="font-size:11px;color:var(--text-2);">${escapeHtml(p.ip)}</div></div>
        <button class="btn btn-primary" style="padding:4px 10px; font-size:11px;" onclick="useDiscoveredIp('${escapeHtml(p.ip)}')">使用此 IP</button>
      </div>`).join('');
    }
    await loadConfig();
  } catch { toast('查找失败'); }
  finally { btn.disabled = false; btn.textContent = '查找打印机'; }
}
async function useDiscoveredIp(ip) {
  document.getElementById('printerIpInput').value = ip;
  await saveConnConfig();
}
async function openDriverProps() {
  const r = await fetchJson('/api/driver_props', { method:'POST' });
  toast(r.message || '已打开驱动属性');
}
async function printTestPage() {
  const r = await fetchJson('/api/test_page', { method:'POST' });
  toast(r.message || '测试页已发送');
}
async function clearAllJobs() {
  const r = await fetchJson('/api/clear_jobs', { method:'POST' });
  toast(r.message || '已清空队列');
  loadJobsAndHistory();
}
async function installDriver() {
  const r = await fetchJson('/api/install_driver', { method:'POST' });
  toast(r.message || '已启动驱动安装');
}
async function openScansFolder() {
  const r = await fetchJson('/api/open_scans', { method:'POST' });
  toast(r.message || '已打开扫描目录');
}
async function resetOldConfig() {
  if (!confirm('将清空旧版配置文件与打印历史，重新自动识别当前打印机，继续吗？')) return;
  const r = await fetchJson('/api/reset_config', { method:'POST' });
  toast(r.message || '已清理旧配置');
  await loadConfig(); await refreshDrawerData();
}
async function shutdownApp() {
  try { await fetchJson('/api/shutdown', { method:'POST' }); } catch {}
  toast('后台服务已安全退出，可直接关闭窗口');
  setTimeout(() => { try { window.close(); } catch {} }, 450);
}

// ---------- 3 模式切换 ----------
function playPaperAnim(cls) {
  const ps = document.getElementById('paperStack');
  if (!ps) return;
  ps.classList.remove('drop-in', 'flip-next', 'flip-prev', 'deck-swap', 'paper-morph', 'rot-pop');
  void ps.offsetWidth;
  ps.classList.add(cls);
}

function switchMode(m, btn) {
  state.mode = m;
  document.querySelectorAll('#modeSwitch button').forEach(b => b.classList.toggle('active', b.dataset.mode === m));
  document.querySelectorAll('.mode-pane').forEach(p => p.classList.remove('active'));
  document.getElementById('pane-' + m).classList.add('active');
  state.invSelectedSlot = -1;
  stopLaser();
  renderDock();
  renderStage();
  playPaperAnim('deck-swap');
}

function stepVal(id, delta) {
  const el = document.getElementById(id);
  el.value = Math.max(1, Math.min(99, (parseInt(el.value, 10) || 1) + delta));
  renderStage();
}
function pickSeg(key, btn) {
  btn.parentElement.querySelectorAll('button').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  const v = btn.dataset.val;
  state[key] = isNaN(Number(v)) ? v : Number(v);
  state.sheetIdx = 0;
  renderStage();
  if (key === 'orientation' || key === 'number_up') playPaperAnim('paper-morph');
}
function setSeg(id, key, val) {
  state[key] = val;
  document.querySelectorAll(`#${id} button`).forEach(b => b.classList.toggle('active', String(b.dataset.val) === String(val)));
}
function applyPreset(name, btn) {
  document.querySelectorAll('#pane-print .preset-tile').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  if (name === 'single') {
    setSeg('sidesSeg', 'sides', 'one-sided'); setSeg('oriSeg', 'orientation', 3); setSeg('nupSeg', 'number_up', 1);
    document.getElementById('cleanToggle').checked = false;
  } else if (name === 'duplex') {
    setSeg('sidesSeg', 'sides', 'two-sided-long-edge'); setSeg('oriSeg', 'orientation', 3); setSeg('nupSeg', 'number_up', 1);
  } else if (name === 'clean') {
    document.getElementById('cleanToggle').checked = true; setSeg('qualSeg', 'quality', 5);
  } else if (name === 'ppt4up') {
    setSeg('sidesSeg', 'sides', 'two-sided-long-edge'); setSeg('oriSeg', 'orientation', 4); setSeg('nupSeg', 'number_up', 4);
  }
  state.sheetIdx = 0;
  renderStage();
}

// ---------- 文件解析（保留 PDF 矢量句柄以支持 300DPI 直渲！） ----------
function computeTightBox(src) {
  const sw = src.naturalWidth || src.width, sh = src.naturalHeight || src.height;
  if (!sw || !sh) return { sx: 0, sy: 0, sw: 1, sh: 1 };
  const s = Math.min(1, 360 / Math.max(sw, sh));
  const tw = Math.max(1, Math.round(sw * s)), th = Math.max(1, Math.round(sh * s));
  const c = document.createElement('canvas'); c.width = tw; c.height = th;
  const ctx = c.getContext('2d', { willReadFrequently: true });
  ctx.fillStyle = '#ffffff'; ctx.fillRect(0, 0, tw, th);
  ctx.drawImage(src, 0, 0, tw, th);
  const d = ctx.getImageData(0, 0, tw, th).data;
  let minX = tw, minY = th, maxX = 0, maxY = 0, found = false;
  for (let y = 0; y < th; y++) {
    for (let x = 0; x < tw; x++) {
      const i = (y * tw + x) * 4;
      if (d[i] < 246 || d[i+1] < 246 || d[i+2] < 246) {
        if (x < minX) minX = x; if (x > maxX) maxX = x;
        if (y < minY) minY = y; if (y > maxY) maxY = y;
        found = true;
      }
    }
  }
  if (!found || (maxX - minX) < 8 || (maxY - minY) < 8) return { sx: 0, sy: 0, sw, sh };
  const padX = Math.round((maxX - minX) * 0.015), padY = Math.round((maxY - minY) * 0.015);
  const x0 = Math.max(0, Math.floor((minX - padX) / s));
  const y0 = Math.max(0, Math.floor((minY - padY) / s));
  const x1 = Math.min(sw, Math.ceil((maxX + padX) / s));
  const y1 = Math.min(sh, Math.ceil((maxY + padY) / s));
  return { sx: x0, sy: y0, sw: Math.max(1, x1 - x0), sh: Math.max(1, y1 - y0) };
}

async function parseFileToPages(file) {
  const lower = file.name.toLowerCase();
  if (/\.(png|jpe?g|webp|gif|bmp)$/.test(lower)) {
    const img = await new Promise((res, rej) => {
      const im = new Image(); im.onload = () => res(im); im.onerror = rej; im.src = URL.createObjectURL(file);
    });
    return { name: file.name, type: 'image', pages: [{ preview: img, pdfDoc: null, pageNum: 1, box: computeTightBox(img) }] };
  }
  if (lower.endsWith('.txt')) {
    const text = await file.text();
    const c = document.createElement('canvas'); c.width = 1240; c.height = 1754;
    const ctx = c.getContext('2d'); ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, c.width, c.height);
    ctx.fillStyle = '#111'; ctx.font = '22px "Microsoft YaHei UI", monospace';
    text.replace(/\r/g,'').split('\n').slice(0, 46).forEach((ln, i) => ctx.fillText(ln.slice(0, 52), 70, 90 + i * 34));
    return { name: file.name, type: 'text', pages: [{ preview: c, pdfDoc: null, pageNum: 1, box: { sx:0, sy:0, sw:c.width, sh:c.height } }] };
  }
  if (lower.endsWith('.pdf')) {
    if (!window.pdfjsLib) { toast('正在加载联网 PDF 引擎，请稍候 1 秒重试'); return null; }
    const buf = await file.arrayBuffer();
    const pdfDoc = await pdfjsLib.getDocument({ data: buf }).promise;
    const pages = [];
    for (let i = 1; i <= pdfDoc.numPages; i++) {
      const page = await pdfDoc.getPage(i);
      const vp = page.getViewport({ scale: 2.0 });
      const c = document.createElement('canvas'); c.width = Math.round(vp.width); c.height = Math.round(vp.height);
      const ctx = c.getContext('2d'); ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, c.width, c.height);
      await page.render({ canvasContext: ctx, viewport: vp }).promise;
      pages.push({ preview: c, pdfDoc, pageNum: i, box: computeTightBox(c) });
    }
    return { name: file.name, type: 'pdf', pages };
  }
  toast('暂不支持该格式：' + file.name);
  return null;
}

async function ingestFiles(fileList) {
  if (!fileList || !fileList.length) return;
  if (state.mode === 'copy') {
    const f = fileList[0];
    if (f && f.type.startsWith('image/')) loadCopyImageFile(state.copyMode === 'idcard' && state.copyFront ? 'back' : 'front', f);
    else toast('复印模式请导入图片文件，或切回普通打印');
    return;
  }
  let count = 0;
  for (const f of fileList) {
    try {
      const parsed = await parseFileToPages(f);
      if (!parsed || !parsed.pages.length) continue;
      if (state.mode === 'invoice') {
        parsed.pages.forEach((pg, idx) => {
          const nm = parsed.pages.length > 1 ? `${f.name} (${idx + 1})` : f.name;
          state.invItems.push({ id: Date.now() + Math.random(), name: nm, ...pg, userRot: 0 });
          count++;
        });
      } else {
        state.files.push(parsed);
        if (state.activeIdx === -1) state.activeIdx = 0;
        count++;
      }
    } catch (e) { toast(`解析 ${f.name} 失败: ${e.message}`); }
  }
  if (count) {
    // 如果在普通打印模式下一次拖入多张带“发票”字样的文件，智能提示可一键切发票两拼
    if (state.mode === 'print' && fileList.length >= 2 && Array.from(fileList).some(f => /发票|dzfp|invoice|行程单/i.test(f.name))) {
      toast('检测到多张发票，可点右侧「发票两拼」自动合并省纸');
    }
    renderDock();
    renderStage();
    const ps = document.getElementById('paperStack');
    if (ps) { ps.classList.remove('drop-in'); void ps.offsetWidth; ps.classList.add('drop-in'); }
  }
}

// 拖拽与 Ctrl+V 粘贴
const dz = document.getElementById('dropzone');
dz.addEventListener('dragover', e => { e.preventDefault(); document.getElementById('emptyDrop').classList.add('dragover'); });
dz.addEventListener('dragleave', () => document.getElementById('emptyDrop').classList.remove('dragover'));
dz.addEventListener('drop', e => { e.preventDefault(); document.getElementById('emptyDrop').classList.remove('dragover'); ingestFiles(e.dataTransfer.files); });
document.getElementById('fileInput').addEventListener('change', e => { ingestFiles(e.target.files); e.target.value = ''; });
window.addEventListener('paste', e => {
  const items = e.clipboardData && e.clipboardData.items;
  if (!items) return;
  const arr = [];
  for (const it of items) {
    if (it.type && it.type.startsWith('image/')) {
      const f = it.getAsFile();
      if (f) arr.push(new File([f], `剪贴板_${new Date().toTimeString().slice(0,8).replace(/:/g,'')}.png`, { type: f.type }));
    }
  }
  if (arr.length) { ingestFiles(arr); toast('已粘贴剪贴板图片'); }
});

// 纸面拖拽与滚轮缩放（普通打印模式）
let dragging = false, dragSX = 0, dragSY = 0, baseOX = 0, baseOY = 0;
const paperSheetEl = document.getElementById('paperSheet');
paperSheetEl.addEventListener('mousedown', e => {
  if (state.mode !== 'print' || !state.files.length) return;
  dragging = true; dragSX = e.clientX; dragSY = e.clientY; baseOX = state.offsetX; baseOY = state.offsetY;
});
window.addEventListener('mousemove', e => {
  if (!dragging) return;
  state.offsetX = baseOX + (e.clientX - dragSX) * 1.4;
  state.offsetY = baseOY + (e.clientY - dragSY) * 1.4;
  renderStage();
});
window.addEventListener('mouseup', () => { dragging = false; });
paperSheetEl.addEventListener('wheel', e => {
  if (state.mode !== 'print' || !state.files.length) return;
  e.preventDefault();
  const r = document.getElementById('scaleRange');
  r.value = Math.max(25, Math.min(220, Number(r.value) + (e.deltaY < 0 ? 5 : -5)));
  renderStage();
}, { passive: false });
paperSheetEl.addEventListener('dblclick', () => { if (state.mode === 'print') centerPaper(); });

// ---------- 底部统一文件浮栏 ----------
function renderDock() {
  const strip = document.getElementById('fileStrip');
  if (state.mode === 'invoice') {
    if (!state.invItems.length) {
      strip.innerHTML = '<span style="font-size:12px; color:var(--text-3); padding:0 10px;">未导入发票</span>';
      return;
    }
    const per = invPerSheet();
    strip.innerHTML = state.invItems.map((it, i) => {
      const sh = Math.floor(i / per);
      const act = sh === state.invSheetIdx;
      return `<div class="dock-chip ${act?'active':''}" title="${escapeHtml(it.name)}" onclick="jumpInvSheet(${sh})">
        <span class="fname">${i+1}. ${escapeHtml(it.name)}</span>
        <span class="x" onclick="event.stopPropagation(); removeInvItem(${i})">✕</span>
      </div>`;
    }).join('');
  } else if (state.mode === 'copy') {
    const n = (state.copyFront ? 1 : 0) + (state.copyBack ? 1 : 0);
    strip.innerHTML = n
      ? `<div class="dock-chip active"><span class="fname">已采集原稿 (${n}面)</span><span class="x" onclick="clearCurrentMode()">✕</span></div>`
      : '<span style="font-size:12px; color:var(--text-3); padding:0 10px;">放纸后点「扫描直入」</span>';
  } else {
    if (!state.files.length) {
      strip.innerHTML = '<span style="font-size:12px; color:var(--text-3); padding:0 10px;">未导入文档</span>';
      return;
    }
    strip.innerHTML = state.files.map((f, i) => `
      <div class="dock-chip ${i===state.activeIdx?'active':''}" title="${escapeHtml(f.name)}" onclick="selectPrintFile(${i})">
        <span class="fname">${escapeHtml(f.name)}</span>
        <span class="fpages">${f.pages.length}页</span>
        <span class="x" onclick="event.stopPropagation(); removePrintFile(${i})">✕</span>
      </div>`).join('');
  }
}
function selectPrintFile(i) { state.activeIdx = i; state.sheetIdx = 0; renderDock(); renderStage(); playPaperAnim('deck-swap'); }
function removePrintFile(i) {
  state.files.splice(i, 1);
  if (state.activeIdx >= state.files.length) state.activeIdx = state.files.length - 1;
  state.sheetIdx = 0; renderDock(); renderStage();
}
function jumpInvSheet(sh) { const dir = sh >= state.invSheetIdx ? 'flip-next' : 'flip-prev'; state.invSheetIdx = sh; state.invSelectedSlot = -1; renderDock(); renderStage(); playPaperAnim(dir); }
function removeInvItem(i) {
  state.invItems.splice(i, 1);
  const tot = invSheetCount();
  if (state.invSheetIdx >= tot) state.invSheetIdx = Math.max(0, tot - 1);
  state.invSelectedSlot = -1;
  renderDock(); renderStage();
}

// ---------- 快捷条 ----------
function quickRotate() { state.rotation = (state.rotation + 90) % 360; renderStage(); playPaperAnim('rot-pop'); }
function quickToggleClean() {
  const el = document.getElementById('cleanToggle'); el.checked = !el.checked;
  renderStage(); toast(el.checked ? '已开启扫描件去灰底' : '已关闭去灰底');
}
function quickToggleDuplex() {
  const next = state.sides === 'one-sided' ? 'two-sided-long-edge' : 'one-sided';
  setSeg('sidesSeg', 'sides', next); renderStage();
  toast(next === 'one-sided' ? '已切换单面打印' : '已开启长边自动双面');
}
function centerPaper() { state.offsetX = 0; state.offsetY = 0; renderStage(); toast('已居中回正'); }
function clearCurrentMode() {
  if (state.mode === 'invoice') { state.invItems = []; state.invSheetIdx = 0; }
  else if (state.mode === 'copy') {
    state.copyFront = null; state.copyBack = null; state.lastScanUrl = '';
    document.getElementById('slotFront').classList.remove('filled');
    document.getElementById('slotBack').classList.remove('filled');
    document.getElementById('slotFrontTxt').textContent = '点此直扫原稿';
    document.getElementById('slotBackTxt').textContent = '点此直扫原稿';
  } else { state.files = []; state.activeIdx = -1; state.sheetIdx = 0; }
  renderDock(); renderStage(); toast('已清空');
}

// ---------- 300DPI 发票引擎（红章与框线保留算法 + 纸面直接点选编辑） ----------
function invPerSheet() { return state.invMode === 'a4_4up' ? 4 : (state.invMode === 'a4_2up' ? 2 : 1); }
function invSheetCount() { return state.invItems.length ? Math.ceil(state.invItems.length / invPerSheet()) : 0; }
function setInvMode(m, btn) {
  state.invMode = m; state.invSheetIdx = 0; state.invSelectedSlot = -1;
  document.querySelectorAll('#pane-invoice .preset-tile').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  renderDock(); renderStage(); playPaperAnim('paper-morph');
}
function pickInvBind(btn) {
  btn.parentElement.querySelectorAll('button').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  state.invBindMm = parseInt(btn.dataset.val, 10) || 0;
  renderStage();
}

function rotateInvSlot(globalIdx) {
  const it = state.invItems[globalIdx];
  if (!it) return;
  it.userRot = ((it.userRot || 0) + 90) % 360;
  renderStage();
}
function swapInvSlot(globalIdx) {
  const next = (globalIdx + 1 < state.invItems.length) ? globalIdx + 1 : Math.max(0, globalIdx - 1);
  if (next === globalIdx) return;
  const tmp = state.invItems[globalIdx]; state.invItems[globalIdx] = state.invItems[next]; state.invItems[next] = tmp;
  renderDock(); renderStage();
}

function applyRedSealPreserveMono(ctx, W, H) {
  // 专为中国电子发票黑白激光打印设计：RGB 最小通道保留红章与浅橙/浅棕框线，同时保持纸底纯白！
  const imgData = ctx.getImageData(0, 0, W, H);
  const d = imgData.data;
  for (let i = 0; i < d.length; i += 4) {
    const r = d[i], g = d[i+1], b = d[i+2];
    const minCh = r < g ? (r < b ? r : b) : (g < b ? g : b);
    const lum = 0.299 * r + 0.587 * g + 0.114 * b;
    let v = minCh * 0.68 + lum * 0.32;
    if (v >= 240) {
      v = 255;
    } else {
      // 温和加深中灰/红章/细框线，不做生硬二值化避免锯齿
      v = Math.max(0, Math.min(255, Math.pow(v / 240, 1.38) * 235));
    }
    d[i] = d[i+1] = d[i+2] = v;
  }
  ctx.putImageData(imgData, 0, 0);
}

async function renderInvoiceSourceHighRes(item, targetW, targetH, highRes) {
  if (!highRes || !item.pdfDoc) return { src: item.preview, box: item.box };
  // 真正的 300DPI 矢量直渲：直接按目标槽位像素尺寸从 PDF 矢量渲染，杜绝二次缩放发糊！
  const page = await item.pdfDoc.getPage(item.pageNum);
  const vp1 = page.getViewport({ scale: 1.0 });
  const scale = Math.min(4.2, Math.max(2.6, Math.max(targetW / vp1.width, targetH / vp1.height) * 1.15));
  const vp = page.getViewport({ scale });
  const c = document.createElement('canvas'); c.width = Math.round(vp.width); c.height = Math.round(vp.height);
  const ctx = c.getContext('2d'); ctx.fillStyle = '#ffffff'; ctx.fillRect(0, 0, c.width, c.height);
  await page.render({ canvasContext: ctx, viewport: vp }).promise;
  const ratioX = c.width / (item.preview.width || 1), ratioY = c.height / (item.preview.height || 1);
  const b = item.box || { sx:0, sy:0, sw:item.preview.width, sh:item.preview.height };
  return { src: c, box: { sx: Math.round(b.sx*ratioX), sy: Math.round(b.sy*ratioY), sw: Math.max(1, Math.round(b.sw*ratioX)), sh: Math.max(1, Math.round(b.sh*ratioY)) } };
}

async function drawInvoiceSheet(canvas, sheetIdx, highRes = false) {
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  const W = canvas.width, H = canvas.height;
  ctx.fillStyle = '#ffffff'; ctx.fillRect(0, 0, W, H);

  const per = invPerSheet();
  const slice = state.invItems.slice(sheetIdx * per, sheetIdx * per + per);
  const autoTrim = document.getElementById('invAutoTrim').checked;
  const autoRot = document.getElementById('invAutoRot').checked;
  const redBoost = document.getElementById('invRedBoost').checked;
  const cutLine = document.getElementById('invCutLine').checked;

  // 最小化外边距（仅 3.5mm），让 210x140mm 标准电子发票真正贴满半张 A4、不缩水！
  const pxPerMm = W / 210;
  const marginPx = Math.round(3.5 * pxPerMm);
  const leftBindPx = Math.round(state.invBindMm * pxPerMm);
  const workX = Math.max(marginPx, leftBindPx);
  const workW = W - workX - marginPx;
  const workH = H - marginPx * 2;

  async function drawSlot(item, bx, by, bw, bh) {
    if (!item) return;
    const { src, box } = await renderInvoiceSourceHighRes(item, bw, bh, highRes);
    const fullW = src.naturalWidth || src.width, fullH = src.naturalHeight || src.height;
    const b = (autoTrim && box) ? box : { sx: 0, sy: 0, sw: fullW, sh: fullH };
    let rot = item.userRot || 0;
    // 在 A4 上下 2 拼或 A5 横向模式下，如果遇到竖版发票（高明显大于宽）自动转横 90° 对齐
    if (autoRot && (state.invMode === 'a4_2up' || state.invMode === 'a5_1up') && rot % 180 === 0 && b.sh > b.sw * 1.18) {
      rot = (rot + 90) % 360;
    }
    const isRot90 = rot % 180 !== 0;
    const effW = isRot90 ? b.sh : b.sw, effH = isRot90 ? b.sw : b.sh;
    const pad = Math.round(Math.min(bw, bh) * 0.014);
    const r = Math.min((bw - pad * 2) / effW, (bh - pad * 2) / effH);
    const dw = b.sw * r, dh = b.sh * r;
    ctx.save();
    ctx.translate(bx + bw / 2, by + bh / 2);
    if (rot) ctx.rotate(rot * Math.PI / 180);
    ctx.imageSmoothingEnabled = true; ctx.imageSmoothingQuality = 'high';
    ctx.drawImage(src, b.sx, b.sy, b.sw, b.sh, -dw / 2, -dh / 2, dw, dh);
    ctx.restore();
  }

  if (state.invMode === 'a4_2up') {
    const halfH = workH / 2;
    await drawSlot(slice[0], workX, marginPx, workW, halfH);
    await drawSlot(slice[1], workX, marginPx + halfH, workW, halfH);
  } else if (state.invMode === 'a4_4up') {
    const cw = workW / 2, ch = workH / 2;
    await drawSlot(slice[0], workX, marginPx, cw, ch);
    await drawSlot(slice[1], workX + cw, marginPx, cw, ch);
    await drawSlot(slice[2], workX, marginPx + ch, cw, ch);
    await drawSlot(slice[3], workX + cw, marginPx + ch, cw, ch);
  } else {
    await drawSlot(slice[0], workX, marginPx, workW, workH);
  }

  if (redBoost) applyRedSealPreserveMono(ctx, W, H);

  if (cutLine && (state.invMode === 'a4_2up' || state.invMode === 'a4_4up')) {
    ctx.save();
    ctx.strokeStyle = '#9ca3af';
    ctx.lineWidth = Math.max(1.2, W / 900);
    ctx.setLineDash([Math.round(W * 0.012), Math.round(W * 0.009)]);
    const midY = Math.round(H / 2);
    ctx.beginPath(); ctx.moveTo(Math.round(W * 0.02), midY); ctx.lineTo(Math.round(W * 0.98), midY); ctx.stroke();
    if (state.invMode === 'a4_4up') {
      const midX = Math.round(workX + workW / 2);
      ctx.beginPath(); ctx.moveTo(midX, Math.round(H * 0.02)); ctx.lineTo(midX, Math.round(H * 0.98)); ctx.stroke();
    }
    ctx.setLineDash([]);
    ctx.fillStyle = '#6b7280';
    ctx.font = `${Math.round(W * 0.02)}px sans-serif`;
    ctx.fillText('✂', Math.round(W * 0.022), midY - Math.round(W * 0.005));
    ctx.restore();
  }
}

function updateInvOverlay() {
  const ov = document.getElementById('invOverlay');
  if (state.mode !== 'invoice' || !state.invItems.length) {
    ov.className = 'inv-overlay'; ov.innerHTML = ''; return;
  }
  const per = invPerSheet();
  const base = state.invSheetIdx * per;
  ov.className = 'inv-overlay active ' + (per === 2 ? 'grid-2' : (per === 4 ? 'grid-4' : 'grid-1'));
  let html = '';
  for (let s = 0; s < per; s++) {
    const gIdx = base + s;
    const item = state.invItems[gIdx];
    if (!item) {
      html += `<div class="inv-hit" onclick="document.getElementById('fileInput').click()"></div>`;
    } else {
      html += `<div class="inv-hit ${state.invSelectedSlot===gIdx?'selected':''}" onclick="state.invSelectedSlot=${gIdx}; updateInvOverlay();">
        <div class="inv-slot-bar" onclick="event.stopPropagation()">
          <button onclick="rotateInvSlot(${gIdx})">↻ 旋转</button>
          <button onclick="swapInvSlot(${gIdx})">⇄ 换位</button>
          <button onclick="removeInvItem(${gIdx})">✕</button>
        </div>
      </div>`;
    }
  }
  ov.innerHTML = html;
}

// ---------- 普通打印渲染 ----------
function getPrintPages() {
  const f = state.files[state.activeIdx];
  if (!f || !f.pages.length) return [];
  const raw = document.getElementById('pageRanges').value.trim();
  if (!raw) return f.pages;
  const set = new Set();
  raw.split(/[,，]/).forEach(seg => {
    const m = seg.trim().match(/^(\d+)(?:-(\d+))?$/);
    if (m) {
      const a = Math.max(1, parseInt(m[1],10)), b = Math.min(f.pages.length, parseInt(m[2]||m[1],10));
      for (let i = a; i <= b; i++) set.add(i - 1);
    }
  });
  return set.size ? Array.from(set).sort((a,b)=>a-b).map(i => f.pages[i]) : f.pages;
}

function drawPrintSheet(canvas, sheetIdx) {
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  const W = canvas.width, H = canvas.height;
  ctx.fillStyle = '#ffffff'; ctx.fillRect(0, 0, W, H);
  const pages = getPrintPages();
  const nup = state.number_up || 1;
  const slice = pages.slice(sheetIdx * nup, sheetIdx * nup + nup);
  const marginMm = Number(document.getElementById('marginAll').value) || 0;
  const pad = Math.round(marginMm * (W / (state.orientation === 4 ? 297 : 210)));
  const scalePct = (Number(document.getElementById('scaleRange').value) || 100) / 100;
  const cols = nup === 4 ? 2 : (nup === 2 ? 2 : 1);
  const rows = nup === 4 ? 2 : 1;
  const cellW = (W - pad * 2) / cols, cellH = (H - pad * 2) / rows;

  slice.forEach((pg, idx) => {
    const src = pg.preview;
    const sw = src.naturalWidth || src.width, sh = src.naturalHeight || src.height;
    const c = idx % cols, r = Math.floor(idx / cols);
    const bx = pad + c * cellW, by = pad + r * cellH;
    const isRot90 = state.rotation % 180 !== 0;
    const ew = isRot90 ? sh : sw, eh = isRot90 ? sw : sh;
    const fit = Math.min(cellW / ew, cellH / eh) * scalePct;
    const dw = sw * fit, dh = sh * fit;
    ctx.save();
    ctx.beginPath(); ctx.rect(bx, by, cellW, cellH); ctx.clip();
    ctx.translate(bx + cellW / 2 + (nup === 1 ? state.offsetX * (W / 827) : 0), by + cellH / 2 + (nup === 1 ? state.offsetY * (H / 1169) : 0));
    if (state.rotation) ctx.rotate(state.rotation * Math.PI / 180);
    ctx.drawImage(src, -dw / 2, -dh / 2, dw, dh);
    ctx.restore();
    if (nup > 1) { ctx.strokeStyle = '#d1d5db'; ctx.lineWidth = 1; ctx.strokeRect(bx + 2, by + 2, cellW - 4, cellH - 4); }
  });

  if (document.getElementById('cleanToggle').checked) {
    applyRedSealPreserveMono(ctx, W, H);
  }
  const wm = document.getElementById('watermarkText').value.trim();
  if (wm) {
    ctx.save(); ctx.translate(W / 2, H / 2); ctx.rotate(-32 * Math.PI / 180);
    ctx.fillStyle = 'rgba(120,120,128,0.16)'; ctx.font = `700 ${Math.round(W * 0.08)}px sans-serif`;
    ctx.textAlign = 'center'; ctx.fillText(wm, 0, 0); ctx.restore();
  }
}

// ---------- 复印 / 证件模式 ----------
function setCopyMode(m, btn) {
  state.copyMode = m;
  document.getElementById('copyModeNormal').classList.toggle('active', m === 'normal');
  document.getElementById('copyModeId').classList.toggle('active', m === 'idcard');
  document.getElementById('copyIdSlots').style.display = m === 'idcard' ? 'block' : 'none';
  renderStage();
}
function pickCopySides(btn) {
  btn.parentElement.querySelectorAll('button').forEach(b => b.classList.remove('active'));
  btn.classList.add('active'); state.copySides = btn.dataset.val; renderStage();
}
function loadCopyImageFile(slot, file) {
  if (!file) return;
  const im = new Image();
  im.onload = () => {
    if (slot === 'front') {
      state.copyFront = im;
      document.getElementById('slotFront').classList.add('filled');
      document.getElementById('slotFrontTxt').textContent = '已采集正面 ✓';
    } else {
      state.copyBack = im;
      document.getElementById('slotBack').classList.add('filled');
      document.getElementById('slotBackTxt').textContent = '已采集反面 ✓';
    }
    renderDock(); renderStage();
  };
  im.src = URL.createObjectURL(file);
}
document.getElementById('copyFileFront').addEventListener('change', e => { loadCopyImageFile('front', e.target.files[0]); e.target.value = ''; });
document.getElementById('copyFileBack').addEventListener('change', e => { loadCopyImageFile('back', e.target.files[0]); e.target.value = ''; });

function drawCopySheet(canvas) {
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  const W = canvas.width, H = canvas.height;
  ctx.fillStyle = '#ffffff'; ctx.fillRect(0, 0, W, H);
  function fitDraw(im, bx, by, bw, bh) {
    if (!im) return;
    const r = Math.min(bw / im.width, bh / im.height);
    const dw = im.width * r, dh = im.height * r;
    ctx.drawImage(im, bx + (bw - dw)/2, by + (bh - dh)/2, dw, dh);
  }
  if (state.copyMode === 'idcard') {
    const px = W * 0.16, cw = W * 0.68, ch = H * 0.27;
    fitDraw(state.copyFront, px, H * 0.15, cw, ch);
    fitDraw(state.copyBack, px, H * 0.54, cw, ch);
  } else {
    const pad = W * 0.03;
    fitDraw(state.copyFront || state.copyBack, pad, pad, W - pad * 2, H - pad * 2);
  }
  const contrast = Number(document.getElementById('copyContrast').value) || 0;
  const clean = document.getElementById('copyClean').checked;
  const imgData = ctx.getImageData(0, 0, W, H);
  const d = imgData.data;
  const cf = (259 * (contrast + 255)) / (255 * (259 - contrast));
  for (let i = 0; i < d.length; i += 4) {
    let g = 0.299 * d[i] + 0.587 * d[i+1] + 0.114 * d[i+2];
    g = cf * (g - 128) + 128;
    if (clean) g = g >= 216 ? 255 : Math.max(0, (g / 216) * 210);
    g = g < 0 ? 0 : (g > 255 ? 255 : g);
    d[i] = d[i+1] = d[i+2] = g;
  }
  ctx.putImageData(imgData, 0, 0);
}

// ---------- 统一舞台渲染 ----------
function stepSheet(d) {
  if (state.mode === 'invoice') {
    const next = Math.max(0, Math.min(invSheetCount() - 1, state.invSheetIdx + d));
    if (next === state.invSheetIdx) return;
    state.invSheetIdx = next;
    state.invSelectedSlot = -1;
    renderDock();
  } else {
    const tot = Math.ceil(getPrintPages().length / (state.number_up || 1));
    const next = Math.max(0, Math.min(tot - 1, state.sheetIdx + d));
    if (next === state.sheetIdx) return;
    state.sheetIdx = next;
  }
  renderStage();
  playPaperAnim(d >= 0 ? 'flip-next' : 'flip-prev');
}

async function renderStage() {
  const cv = document.getElementById('previewCanvas');
  const ps = document.getElementById('paperStack');
  const empty = document.getElementById('emptyDrop');
  const wrap = document.getElementById('paperWrap');
  const qb = document.getElementById('quickBar');
  const pager = document.getElementById('pagerPill');
  const secBtn = document.getElementById('secondaryActionBtn');
  const priBtn = document.getElementById('primaryActionBtn');

  document.getElementById('scaleVal').textContent = document.getElementById('scaleRange').value + '%';
  document.getElementById('marginVal').textContent = document.getElementById('marginAll').value + ' mm';
  const cc = Number(document.getElementById('copyContrast').value);
  document.getElementById('copyContrastVal').textContent = (cc >= 0 ? '+' : '') + cc;

  if (state.mode === 'invoice') {
    secBtn.style.display = 'none';
    priBtn.textContent = '批量打印发票';
    qb.style.display = 'none';
    const totItems = state.invItems.length, totSheets = invSheetCount(), saved = Math.max(0, totItems - totSheets);
    const copies = parseInt(document.getElementById('invCopies').value, 10) || 1;
    document.getElementById('invStatTotal').textContent = totItems;
    document.getElementById('invStatSheets').textContent = totSheets;
    document.getElementById('invStatSaved').textContent = saved;
    const isLand = state.invMode === 'a5_1up';
    ps.classList.toggle('landscape', isLand);
    ps.classList.toggle('stacked', totSheets > 1 || copies > 1);
    empty.style.display = totItems ? 'none' : 'block';
    wrap.style.display = totItems ? 'flex' : 'none';
    pager.style.display = totSheets > 1 ? 'inline-flex' : 'none';
    document.getElementById('emptyTitle').textContent = '拖入多张电子发票（PDF / 图片），一键 300DPI 两拼';
    document.getElementById('emptyDesc').textContent = '标准 210×140mm 发票自动贴满半张 A4，红章与细框线保留增强，点击纸面单张即可旋转或删除。';
    document.getElementById('stageHint').textContent = '直接点击纸面上任意一张发票可单独旋转、换位或移除';
    if (totItems) {
      document.getElementById('paperMetaTag').textContent = `发票拼打 · ${totItems} 张 → ${totSheets} 张纸` + (saved ? `（省 ${saved} 张）` : '');
      document.getElementById('sheetCounter').textContent = `第 ${state.invSheetIdx + 1} / ${totSheets} 张`;
      document.getElementById('prevSheetBtn').disabled = state.invSheetIdx <= 0;
      document.getElementById('nextSheetBtn').disabled = state.invSheetIdx >= totSheets - 1;
      document.getElementById('footSummary').textContent = `${totSheets} 张纸 × ${copies} 份`;
      document.getElementById('footSub').textContent = '300DPI 矢量直渲 · 红章加深';
      cv.width = isLand ? 1169 : 827; cv.height = isLand ? 827 : 1169;
      await drawInvoiceSheet(cv, state.invSheetIdx, false);
    } else {
      document.getElementById('paperMetaTag').textContent = '发票两拼 · 等待导入电子发票';
      document.getElementById('footSummary').textContent = '等待导入电子发票';
      document.getElementById('footSub').textContent = '支持一次拖入多张 PDF / 图片';
    }
    updateInvOverlay();
  } else if (state.mode === 'copy') {
    document.getElementById('invOverlay').className = 'inv-overlay';
    qb.style.display = 'none'; pager.style.display = 'none';
    const hasImg = !!(state.copyFront || state.copyBack);
    secBtn.style.display = hasImg ? 'inline-flex' : 'none';
    priBtn.textContent = hasImg ? '立即复印' : '扫描并复印';
    ps.classList.remove('landscape');
    const copies = parseInt(document.getElementById('copyCopies').value, 10) || 1;
    ps.classList.toggle('stacked', copies > 1);
    empty.style.display = hasImg ? 'none' : 'block';
    wrap.style.display = hasImg ? 'flex' : 'none';
    document.getElementById('emptyTitle').textContent = '把原稿放到 Brother 扫描玻璃板，点击一键复印';
    document.getElementById('emptyDesc').textContent = '支持局域网 eSCL 免驱直扫与 WIA 静默直扫，扫完可立即打印复印或直接保存成图片。';
    document.getElementById('stageHint').textContent = '复印效果实时预览 · 可调节浓度或直接保存扫描件';
    document.getElementById('paperMetaTag').textContent = `${state.copyMode==='idcard'?'身份证拼页复印':'普通复印'} · A4 · ${copies} 份`;
    document.getElementById('footSummary').textContent = hasImg ? `已就绪 · ${copies} 份` : '放好纸点击开始';
    document.getElementById('footSub').textContent = 'eSCL 免驱直扫 · Win32 直打';
    if (hasImg) { cv.width = 827; cv.height = 1169; drawCopySheet(cv); }
  } else {
    document.getElementById('invOverlay').className = 'inv-overlay';
    secBtn.style.display = 'none'; priBtn.textContent = '立即打印';
    const pages = getPrintPages();
    const totSheets = pages.length ? Math.ceil(pages.length / (state.number_up || 1)) : 0;
    const isLand = state.orientation === 4;
    const copies = parseInt(document.getElementById('copies').value, 10) || 1;
    ps.classList.toggle('landscape', isLand);
    ps.classList.toggle('stacked', totSheets > 1 || copies > 1);
    empty.style.display = pages.length ? 'none' : 'block';
    wrap.style.display = pages.length ? 'flex' : 'none';
    qb.style.display = pages.length ? 'inline-flex' : 'none';
    pager.style.display = totSheets > 1 ? 'inline-flex' : 'none';
    document.getElementById('qCleanBtn').classList.toggle('on', document.getElementById('cleanToggle').checked);
    document.getElementById('qDuplexBtn').classList.toggle('on', state.sides !== 'one-sided');
    document.getElementById('emptyTitle').textContent = '拖入文件或电子发票，或 Ctrl+V 粘贴截图';
    document.getElementById('emptyDesc').textContent = '同一画布支持普通文档打印、多张电子发票 300DPI 上下两拼，以及免驱一键扫描复印。';
    document.getElementById('stageHint').textContent = '拖拽纸面可调位置，滚轮缩放，双击回正居中';
    if (pages.length) {
      document.getElementById('paperMetaTag').textContent = `${isLand?'横向':'纵向'} · ${state.sides==='one-sided'?'单面':'双面'} · ${document.getElementById('scaleRange').value}%`;
      document.getElementById('sheetCounter').textContent = `第 ${state.sheetIdx + 1} / ${totSheets} 张`;
      document.getElementById('prevSheetBtn').disabled = state.sheetIdx <= 0;
      document.getElementById('nextSheetBtn').disabled = state.sheetIdx >= totSheets - 1;
      document.getElementById('footSummary').textContent = `${totSheets} 张纸 × ${copies} 份`;
      document.getElementById('footSub').textContent = 'Win32 硬件直打引擎';
      cv.width = isLand ? 1169 : 827; cv.height = isLand ? 827 : 1169;
      drawPrintSheet(cv, state.sheetIdx);
    } else {
      document.getElementById('paperMetaTag').textContent = 'A4 · 单面 · 准备就绪';
      document.getElementById('footSummary').textContent = '等待导入文档';
      document.getElementById('footSub').textContent = 'Win32 硬件直打引擎';
    }
  }
}

// ---------- 免驱直扫（带 28s 硬超时 + 点击即停，绝不无限扫红条） ----------
let activeScanCtrl = null;
function stopLaser() {
  const sh = document.getElementById('paperSheet');
  if (sh) sh.classList.remove('scanning');
}
async function scanDirect() {
  if (activeScanCtrl) {
    activeScanCtrl.abort();
    activeScanCtrl = null;
    stopLaser();
    toast('已取消扫描');
    return;
  }
  if (state.mode === 'copy') { await copyTriggerScan(state.copyMode === 'idcard' && state.copyFront ? 'back' : 'front'); return; }
  const b = document.getElementById('dockScanBtn');
  const sh = document.getElementById('paperSheet');
  activeScanCtrl = new AbortController();
  const hardTimer = setTimeout(() => { if (activeScanCtrl) activeScanCtrl.abort(); }, 28000);
  b.textContent = '停止扫描';
  if (sh) sh.classList.add('scanning');
  toast('正在免驱直连打印机扫描（再次点击可取消）...');
  try {
    const resp0 = await fetch('/api/scan_trigger', { method: 'POST', signal: activeScanCtrl.signal });
    const r = await resp0.json();
    if (!r.ok || !r.url) { toast(r.message || '未检测到扫描仪'); return; }
    const resp = await fetch(r.url + '&t=' + Date.now());
    const blob = await resp.blob();
    const file = new File([blob], r.filename || 'Scan.jpg', { type: blob.type || 'image/jpeg' });
    await ingestFiles([file]);
    toast('扫描已落纸' + (r.engine ? ' · ' + r.engine : ''));
  } catch (e) {
    toast(e.name === 'AbortError' ? '扫描已停止或超时，请检查打印机 IP 与盖板' : ('扫描失败: ' + e.message));
  } finally {
    clearTimeout(hardTimer);
    activeScanCtrl = null;
    b.textContent = '扫描直入';
    stopLaser();
  }
}

async function copyTriggerScan(slot) {
  const sh = document.getElementById('paperSheet');
  if (sh) sh.classList.add('scanning');
  toast('正在唤醒 Brother 免驱扫描...');
  try {
    const r = await fetchJson('/api/scan_trigger', { method: 'POST' });
    if (!r.ok || !r.url) { toast(r.message || '未检测到扫描仪'); return; }
    state.lastScanUrl = r.url;
    const im = new Image();
    im.onload = () => {
      if (slot === 'front') {
        state.copyFront = im;
        document.getElementById('slotFront').classList.add('filled');
        document.getElementById('slotFrontTxt').textContent = '扫描完成 ✓';
      } else {
        state.copyBack = im;
        document.getElementById('slotBack').classList.add('filled');
        document.getElementById('slotBackTxt').textContent = '扫描完成 ✓';
      }
      renderDock(); renderStage();
      toast('原稿采集完成' + (r.engine ? ' · ' + r.engine : ''));
    };
    im.src = r.url + '&t=' + Date.now();
  } catch (e) { toast('扫描失败: ' + e.message); }
  finally { if (sh) sh.classList.remove('scanning'); }
}

function saveCopyImage() {
  const cv = document.getElementById('previewCanvas');
  const a = document.createElement('a');
  a.href = cv.toDataURL('image/png');
  a.download = `Brother_Scan_${new Date().toTimeString().slice(0,8).replace(/:/g,'')}.png`;
  a.click();
  toast('已保存扫描图片');
}

// ---------- BMP + GZIP 硬件直打输出 ----------
function canvasToBmp24(canvas) {
  const w = canvas.width, h = canvas.height;
  const rgba = canvas.getContext('2d').getImageData(0, 0, w, h).data;
  const rowSize = (w * 3 + 3) & ~3, imgSize = rowSize * h;
  const buf = new ArrayBuffer(54 + imgSize), dv = new DataView(buf), out = new Uint8Array(buf);
  dv.setUint16(0, 0x4D42, true); dv.setUint32(2, 54 + imgSize, true); dv.setUint32(10, 54, true);
  dv.setUint32(14, 40, true); dv.setInt32(18, w, true); dv.setInt32(22, h, true);
  dv.setUint16(26, 1, true); dv.setUint16(28, 24, true); dv.setUint32(34, imgSize, true);
  dv.setInt32(38, 11811, true); dv.setInt32(42, 11811, true);
  for (let y = 0; y < h; y++) {
    const srcY = h - 1 - y, rowOff = 54 + y * rowSize;
    for (let x = 0; x < w; x++) {
      const si = (srcY * w + x) * 4, di = rowOff + x * 3;
      out[di] = rgba[si + 2]; out[di + 1] = rgba[si + 1]; out[di + 2] = rgba[si];
    }
  }
  return out;
}
async function gzipBytes(bytes) {
  if (typeof CompressionStream === 'undefined') return { bytes, compressed: false };
  const cs = new CompressionStream('gzip');
  const w = cs.writable.getWriter(); w.write(bytes); w.close();
  return { bytes: new Uint8Array(await new Response(cs.readable).arrayBuffer()), compressed: true };
}

async function handlePrimaryAction() {
  const btn = document.getElementById('primaryActionBtn');
  const sh = document.getElementById('paperSheet');
  const ps = document.getElementById('paperStack');
  if (state.mode === 'copy' && !state.copyFront && !state.copyBack) {
    await copyTriggerScan('front');
    if (!state.copyFront && !state.copyBack) return;
  }
  if (state.mode === 'print' && !getPrintPages().length) { toast('请先拖入或选择要打印的文件'); return; }
  if (state.mode === 'invoice' && !state.invItems.length) { toast('请先拖入至少一张电子发票'); return; }

  const origText = btn.textContent;
  btn.disabled = true; btn.textContent = '渲染输出中...';
  if (sh) sh.classList.add('scanning');
  try {
    const fd = new FormData();
    const off = document.createElement('canvas');
    let totalSheets = 1;

    if (state.mode === 'invoice') {
      totalSheets = invSheetCount();
      const isA5 = state.invMode === 'a5_1up';
      // 300 DPI 真高清画布（A4: 2480x3508 / A5横向: 2480x1748）
      off.width = 2480; off.height = isA5 ? 1748 : 3508;
      fd.append('doc_name', `报销发票(${state.invItems.length}张)`);
      fd.append('copies', document.getElementById('invCopies').value);
      fd.append('sides', 'one-sided');
      fd.append('orientation', isA5 ? '4' : '3');
      fd.append('quality', '5');
      fd.append('media', isA5 ? 'iso_a5_148x210mm' : 'iso_a4_210x297mm');
      fd.append('collate', '1');
      for (let s = 0; s < totalSheets; s++) {
        btn.textContent = `300DPI 渲染 ${s + 1}/${totalSheets}...`;
        await drawInvoiceSheet(off, s, true);
        const gz = await gzipBytes(canvasToBmp24(off));
        fd.append('pages', new Blob([gz.bytes]), gz.compressed ? `inv_${s+1}.bmp.gz` : `inv_${s+1}.bmp`);
      }
    } else if (state.mode === 'copy') {
      off.width = 1654; off.height = 2339;
      drawCopySheet(off);
      const gz = await gzipBytes(canvasToBmp24(off));
      fd.append('doc_name', state.copyMode === 'idcard' ? '身份证拼页复印' : '文档复印件');
      fd.append('copies', document.getElementById('copyCopies').value);
      fd.append('sides', state.copySides);
      fd.append('orientation', '3'); fd.append('quality', '5');
      fd.append('media', 'iso_a4_210x297mm'); fd.append('collate', '1');
      fd.append('pages', new Blob([gz.bytes]), gz.compressed ? 'copy.bmp.gz' : 'copy.bmp');
    } else {
      const pages = getPrintPages();
      totalSheets = Math.ceil(pages.length / (state.number_up || 1));
      const isLand = state.orientation === 4;
      off.width = isLand ? 2339 : 1654; off.height = isLand ? 1654 : 2339;
      fd.append('doc_name', (state.files[state.activeIdx] && state.files[state.activeIdx].name) || 'Document');
      fd.append('copies', document.getElementById('copies').value);
      fd.append('sides', state.sides);
      fd.append('orientation', String(state.orientation));
      fd.append('quality', String(state.quality));
      fd.append('media', document.getElementById('media').value);
      fd.append('collate', '1');
      for (let s = 0; s < totalSheets; s++) {
        btn.textContent = `渲染第 ${s + 1}/${totalSheets} 张...`;
        drawPrintSheet(off, s);
        const gz = await gzipBytes(canvasToBmp24(off));
        fd.append('pages', new Blob([gz.bytes]), gz.compressed ? `p_${s+1}.bmp.gz` : `p_${s+1}.bmp`);
      }
    }

    btn.textContent = '直发打印机...';
    const docLabel = fd.get('doc_name') || '文档';
    const copiesNum = fd.get('copies') || '1';
    const sideLabel = fd.get('sides') === 'one-sided' ? '单面' : '自动双面';
    const dpiLabel = state.mode === 'invoice' ? '300DPI 矢量' : '200DPI 硬件直打';
    showJobBanner('busy', `正在下发指令至 ${state.printerName}...`, `${docLabel} · ${totalSheets} 张 × ${copiesNum} 份 · ${sideLabel}`, 0);
    const res = await fetchJson('/api/print_gdi', { method: 'POST', body: fd });
    if (res.ok) {
      showJobBanner(
        'ok',
        `打印指令已下发至 ${state.printerName}`,
        `${docLabel} · 共 ${totalSheets} 张 × ${copiesNum} 份 · ${sideLabel} · ${dpiLabel}（${res.message || '已进入硬件出纸队列'}）`,
        9500
      );
      if (ps) { ps.classList.remove('printing'); void ps.offsetWidth; ps.classList.add('printing'); setTimeout(() => ps.classList.remove('printing'), 1400); }
      loadStatus();
    } else {
      showJobBanner('err', '打印指令发送失败', res.message || '请点右侧查看队列或检查打印机连接', 10000);
    }
  } catch (e) { showJobBanner('err', '打印请求异常', e.message, 10000); }
  finally {
    if (sh) sh.classList.remove('scanning');
    btn.disabled = false; btn.textContent = origText;
  }
}

// 启动时仅按需查一次配置和状态，绝无后台高频轮询
(async function init() {
  await loadConfig();
  await loadStatus();
  renderDock();
  renderStage();
})();
</script>
</body>
</html>
"""


# =============================================================================
# 5. 本地 HTTP 服务与启动器
# =============================================================================

_CLIENT_ABORT_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


class SilentHTTPServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        _, exc, _ = sys.exc_info()
        if isinstance(exc, _CLIENT_ABORT_ERRORS):
            return
        super().handle_error(request, client_address)


class RequestHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_json(self, obj: dict, status: int = 200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except _CLIENT_ABORT_ERRORS:
            pass

    def _send_bytes(self, data: bytes, ctype: str):
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except _CLIENT_ABORT_ERRORS:
            pass

    def do_GET(self):
        try:
            self._handle_get()
        except _CLIENT_ABORT_ERRORS:
            pass
        except Exception as e:
            self._send_json({"online": False, "ok": False, "message": f"内部错误: {e}"}, 500)

    def _handle_get(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            self._send_bytes(INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif parsed.path == "/api/config":
            cfg = load_config()
            printers = win_list_printers()
            cfg["windows_printers"] = printers
            saved_name = cfg.get("windows_printer", "")
            has_saved = any(p.get("Name") == saved_name for p in printers)
            if (not cfg.get("initialized")) or (cfg.get("mode") == "windows" and printers and not has_saved):
                brother_local = next((p for p in printers if "brother" in str(p.get("Name", "")).lower() or "2548" in str(p.get("Name", "")).lower()), None)
                detected_ip = win_detect_brother_ip(printers)
                if brother_local:
                    cfg["mode"] = "windows"; cfg["windows_printer"] = brother_local.get("Name")
                    if detected_ip: cfg["printer_ip"] = detected_ip
                    cfg["initialized"] = True; save_config(cfg)
                elif printers and not has_saved:
                    cfg["mode"] = "windows"; cfg["windows_printer"] = printers[0].get("Name")
                    cfg["initialized"] = True; save_config(cfg)
                elif detected_ip:
                    cfg["mode"] = "ipp"; cfg["printer_ip"] = detected_ip; cfg["initialized"] = True; save_config(cfg)
            self._send_json(cfg)
        elif parsed.path == "/api/discover":
            self._send_json({"local_printers": win_list_printers(), "lan_printers": discover_lan_printers(), "lan_ips": get_real_lan_ipv4s()})
        elif parsed.path == "/api/history":
            self._send_json({"history": load_history()})
        elif parsed.path == "/api/scans":
            cfg = load_config(); sdir = Path(cfg.get("scan_dir") or DEFAULT_SCAN_DIR); items = []
            if sdir.exists() and sdir.is_dir():
                for p in sorted(sdir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
                    if p.is_file() and p.suffix.lower() in (".pdf", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"):
                        st = p.stat()
                        items.append({"name": p.name, "size_kb": round(st.st_size / 1024, 1), "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M")})
            self._send_json({"files": items[:60]})
        elif parsed.path == "/api/scan_file":
            fname = Path(urllib.parse.parse_qs(parsed.query).get("name", [""])[0]).name
            target = Path(load_config().get("scan_dir") or DEFAULT_SCAN_DIR) / fname
            if fname and target.exists() and target.is_file():
                self._send_bytes(target.read_bytes(), mimetypes.guess_type(str(target))[0] or "application/octet-stream")
            else:
                self._send_json({"ok": False, "message": "文件不存在"}, 404)
        elif parsed.path == "/api/status":
            cfg = load_config()
            if cfg["mode"] == "ipp":
                ip = cfg.get("printer_ip", "").strip()
                if not ip:
                    self._send_json({"online": False, "message": "未设置打印机 IP（可切换 Windows 本机直打，或在设备抽屉中查找）"}); return
                try:
                    st = ipp_get_status(ip, cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH))
                    tel = fetch_brother_telemetry_safe(ip, cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH))
                    st.update({"telemetry": tel, "ip": ip})
                    self._send_json(st)
                except Exception as e:
                    self._send_json({"online": False, "message": f"无法连接 {ip}:631 ({e})"})
            else:
                printers = win_list_printers()
                target = cfg.get("windows_printer", DEFAULT_PRINTER_NAME)
                matched = next((p for p in printers if p.get("Name") == target), None)
                if not matched and printers:
                    matched = next((p for p in printers if "brother" in p.get("Name", "").lower()), printers[0])
                if matched:
                    ip = (cfg.get("printer_ip") or "").strip() or win_detect_brother_ip(printers)
                    tel = fetch_brother_telemetry_safe(ip, cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH)) if ip else {}
                    self._send_json({
                        "online": not matched.get("Offline", False), "model": matched.get("Name"),
                        "port": matched.get("PortName", ""), "driver": matched.get("DriverName", ""),
                        "ip": ip, "telemetry": tel,
                        "state_code": "stopped" if matched.get("Offline") else "idle",
                        "state_text": f"{tel.get('lcd_text') or matched.get('PrinterStatus', '就绪')} · {matched.get('PortType', '本地')}",
                        "reasons": tel.get("reasons") or ["正常"], "queued_jobs": matched.get("Jobs", 0),
                        "markers": tel.get("markers") or [],
                    })
                else:
                    self._send_json({"online": False, "message": f"未在 Windows 找到打印机：{target}"})
        elif parsed.path == "/api/jobs":
            cfg = load_config()
            try:
                if cfg["mode"] == "ipp" and cfg.get("printer_ip"):
                    jobs = ipp_get_jobs(cfg["printer_ip"], cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH))
                elif cfg["mode"] == "windows":
                    jobs = win_get_jobs(cfg.get("windows_printer", DEFAULT_PRINTER_NAME))
                else:
                    jobs = []
                self._send_json({"jobs": jobs})
            except Exception as e:
                self._send_json({"jobs": [], "error": str(e)})
        else:
            self._send_json({"ok": False, "message": "Not Found"}, 404)

    def do_POST(self):
        try:
            self._handle_post()
        except _CLIENT_ABORT_ERRORS:
            pass
        except Exception as e:
            self._send_json({"ok": False, "message": f"内部错误: {e}"}, 500)

    def _handle_post(self):
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length > 0 else b""
        if parsed.path == "/api/config":
            data = json.loads(body.decode("utf-8")); cfg = load_config()
            for k in ("mode", "printer_ip", "ipp_port", "ipp_path", "windows_printer", "scan_dir", "theme", "initialized"):
                if k in data: cfg[k] = data[k]
            save_config(cfg); self._send_json({"ok": True})
        elif parsed.path == "/api/shutdown":
            self._send_json({"ok": True, "message": "程序正在安全退出..."})
            threading.Timer(0.15, lambda: os._exit(0)).start()
        elif parsed.path == "/api/reset_config":
            for fp in (CONFIG_FILE, HISTORY_FILE):
                try:
                    if fp.exists():
                        fp.unlink()
                except Exception:
                    pass
            self._send_json({"ok": True, "message": "已清理旧配置与历史缓存"})
        elif parsed.path == "/api/open_scans":
            sdir = Path(load_config().get("scan_dir") or DEFAULT_SCAN_DIR)
            sdir.mkdir(parents=True, exist_ok=True)
            try:
                if IS_WINDOWS:
                    os.startfile(str(sdir))
                elif IS_MAC:
                    subprocess.Popen(["open", str(sdir)])
                self._send_json({"ok": True, "path": str(sdir), "message": f"已打开扫描目录：{sdir}"})
            except Exception as e:
                self._send_json({"ok": False, "message": str(e)})
        elif parsed.path == "/api/driver_props":
            ok, msg = win32_open_driver_properties(load_config().get("windows_printer", DEFAULT_PRINTER_NAME))
            self._send_json({"ok": ok, "message": msg})
        elif parsed.path == "/api/install_driver":
            try: ip = json.loads(body.decode("utf-8") or "{}").get("ip", "")
            except Exception: ip = ""
            ok, msg = install_bundled_driver(ip); self._send_json({"ok": ok, "message": msg})
        elif parsed.path == "/api/pick_folder":
            folder = win_pick_folder_dialog(); self._send_json({"ok": bool(folder), "path": folder})
        elif parsed.path == "/api/cancel":
            job_id = int(json.loads(body.decode("utf-8"))["job_id"]); cfg = load_config()
            if cfg["mode"] == "ipp":
                uri = build_ipp_uri(cfg["printer_ip"], cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH))
                res = send_ipp_request(cfg["printer_ip"], cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH), build_cancel_job(uri, job_id))
                self._send_json({"ok": res["ok"], "message": "已取消任务" if res["ok"] else "取消失败"})
            else:
                ok, msg = win_cancel_job(cfg.get("windows_printer", DEFAULT_PRINTER_NAME), job_id); self._send_json({"ok": ok, "message": msg})
        elif parsed.path == "/api/clear_jobs":
            cfg = load_config()
            if cfg["mode"] == "windows":
                ok, msg = win_clear_all_jobs(cfg.get("windows_printer", DEFAULT_PRINTER_NAME)); self._send_json({"ok": ok, "message": msg})
            else:
                ip = cfg.get("printer_ip", "").strip()
                if not ip: self._send_json({"ok": False, "message": "未设置打印机 IP"}, 400); return
                uri = build_ipp_uri(ip, cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH)); cnt = 0
                for j in ipp_get_jobs(ip, cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH)):
                    try:
                        if send_ipp_request(ip, cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH), build_cancel_job(uri, j["id"]))["ok"]: cnt += 1
                    except Exception: pass
                self._send_json({"ok": True, "message": f"已取消 {cnt} 个任务"})
        elif parsed.path == "/api/pause_resume":
            ok, msg = win_pause_resume(load_config().get("windows_printer", DEFAULT_PRINTER_NAME), bool(json.loads(body.decode("utf-8")).get("pause")))
            self._send_json({"ok": ok, "message": msg})
        elif parsed.path == "/api/scan_trigger":
            cfg = load_config()
            ok, fname, info = trigger_direct_scan(Path(cfg.get("scan_dir") or DEFAULT_SCAN_DIR), cfg)
            self._send_json({
                "ok": ok,
                "filename": fname if ok else "",
                "engine": info if ok else "",
                "url": f"/api/scan_file?name={urllib.parse.quote(fname)}" if ok else "",
                "message": f"扫描完成（{info}）：{fname}" if ok else info,
            })
        elif parsed.path == "/api/test_page":
            cfg = load_config()
            if cfg["mode"] == "ipp":
                ip = cfg.get("printer_ip", "").strip()
                if not ip: self._send_json({"ok": False, "message": "请先设置打印机 IP"}, 400); return
                uri = build_ipp_uri(ip, cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH))
                res = send_ipp_request(ip, cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH), build_print_job(uri, generate_test_page_pdf(DEFAULT_PRINTER_NAME), job_name="TestPage.pdf"), timeout=15.0)
                ok, msg = res["ok"], ("测试页已发送" if res["ok"] else "发送失败")
            else:
                bmp = generate_test_page_bmp()
                ok, msg = win32_print_bmp_pages(cfg.get("windows_printer", DEFAULT_PRINTER_NAME), [bmp], doc_name="BrotherPrintShell_TestPage")
            append_history({"time": datetime.now().strftime("%m-%d %H:%M"), "file": "硬件测试页", "copies": 1, "sides": "单面", "mode": "WIN32 GDI" if cfg["mode"] == "windows" else "IPP", "status": "已发送" if ok else "失败"})
            self._send_json({"ok": ok, "message": msg})
        elif parsed.path == "/api/print_gdi":
            fields, files = parse_multipart(self.headers.get("Content-Type", ""), body)
            if not files:
                self._send_json({"ok": False, "message": "未收到渲染页面"}, 400); return
            cfg = load_config()
            doc_name = fields.get("doc_name", "Document")
            copies = max(1, min(99, int(fields.get("copies", "1") or "1")))
            sides = fields.get("sides", "one-sided")
            orientation = int(fields.get("orientation", "3") or "3")
            quality = int(fields.get("quality", "4") or "4")
            media = fields.get("media", "iso_a4_210x297mm")
            collate = fields.get("collate", "1") == "1"
            bmp_pages = []
            for fname, payload in files:
                if fname.endswith(".gz") or payload[:2] == b"\x1f\x8b":
                    bmp_pages.append(gzip.decompress(payload))
                else:
                    bmp_pages.append(payload)
            if cfg.get("mode") == "ipp":
                ip = cfg.get("printer_ip", "").strip()
                if not ip:
                    ok, msg = False, "请先在右上角设备抽屉填写打印机 IP"
                else:
                    pdf_data = bmps_to_pdf_bytes(bmp_pages, media=media, orientation=orientation)
                    uri = build_ipp_uri(ip, cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH))
                    payload = build_print_job(uri, pdf_data, doc_name + ".pdf", "application/pdf", copies, sides, media, quality, orientation, 1, collate, None)
                    res = send_ipp_request(ip, cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH), payload, timeout=30.0)
                    ok, msg = res["ok"], (f"已通过局域网 IPP 直发 {len(bmp_pages)} 页" if res["ok"] else "IPP 打印被拒绝")
                mode_tag = "IPP"
            elif IS_WINDOWS:
                ok, msg = win32_print_bmp_pages(
                    cfg.get("windows_printer", DEFAULT_PRINTER_NAME),
                    bmp_pages, doc_name=doc_name, copies=copies, sides=sides,
                    orientation=orientation, media=media, quality=quality, collate=collate,
                )
                mode_tag = "WIN32 GDI"
            else:
                ok, msg = cups_print_bmp_pages(
                    cfg.get("windows_printer", DEFAULT_PRINTER_NAME),
                    bmp_pages, doc_name=doc_name, copies=copies, sides=sides,
                    orientation=orientation, media=media, quality=quality, collate=collate,
                )
                mode_tag = "macOS CUPS"
            sides_label = {"one-sided": "单面", "two-sided-long-edge": "长边双面", "two-sided-short-edge": "短边双面"}.get(sides, sides)
            append_history({"time": datetime.now().strftime("%m-%d %H:%M"), "file": doc_name, "copies": copies, "sides": sides_label, "mode": mode_tag, "status": "已直打" if ok else "失败"})
            self._send_json({"ok": ok, "message": msg}, 200 if ok else 500)
        elif parsed.path == "/api/print":
            fields, files = parse_multipart(self.headers.get("Content-Type", ""), body)
            if not files: self._send_json({"ok": False, "message": "未收到文件"}, 400); return
            cfg = load_config()
            copies = max(1, min(99, int(fields.get("copies", "1") or "1")))
            sides, orientation = fields.get("sides", "one-sided"), int(fields.get("orientation", "3") or "3")
            number_up, quality = int(fields.get("number_up", "1") or "1"), int(fields.get("quality", "4") or "4")
            media, collate = fields.get("media", "iso_a4_210x297mm"), fields.get("collate", "1") == "1"
            try: page_ranges = parse_page_ranges(fields.get("page_ranges", ""))
            except ValueError as e: self._send_json({"ok": False, "message": str(e)}, 400); return
            sides_label = {"one-sided": "单面", "two-sided-long-edge": "长边双面", "two-sided-short-edge": "短边双面"}.get(sides, sides)
            results = []
            with tempfile.TemporaryDirectory(prefix="bps_") as tmp:
                tmp_dir = Path(tmp)
                for fname, fbytes in files:
                    safe_fname = Path(fname).name or "document.pdf"
                    src_path = tmp_dir / safe_fname; src_path.write_bytes(fbytes)
                    if cfg["mode"] == "ipp":
                        ip = cfg.get("printer_ip", "").strip()
                        if not ip: self._send_json({"ok": False, "message": "请先填写打印机 IP"}, 400); return
                        final_path, mime, note = convert_to_pdf_if_needed(src_path, tmp_dir)
                        uri = build_ipp_uri(ip, cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH))
                        payload = build_print_job(uri, final_path.read_bytes(), safe_fname, mime, copies, sides, media, quality, orientation, number_up, collate, page_ranges)
                        res = send_ipp_request(ip, cfg.get("ipp_port", 631), cfg.get("ipp_path", DEFAULT_IPP_PATH), payload, timeout=25.0)
                        if not res["ok"]: self._send_json({"ok": False, "message": f"{safe_fname} 被拒绝 {note}"}, 500); return
                    else:
                        bmps = win_rasterize_pdf_to_bmps(src_path, tmp_dir) if src_path.suffix.lower() == ".pdf" else []
                        if not bmps:
                            self._send_json({"ok": False, "message": f"{safe_fname} 离线光栅化失败，请确认文件为 PDF/图片/TXT"}, 500); return
                        ok, msg = win32_print_bmp_pages(
                            cfg.get("windows_printer", DEFAULT_PRINTER_NAME),
                            bmps, doc_name=safe_fname, copies=copies, sides=sides,
                            orientation=orientation, media=media, quality=quality, collate=collate,
                        )
                        if not ok: self._send_json({"ok": False, "message": f"{safe_fname}: {msg}"}, 500); return
                    results.append(safe_fname)
                    append_history({"time": datetime.now().strftime("%m-%d %H:%M"), "file": safe_fname, "copies": copies, "sides": sides_label, "mode": cfg["mode"].upper(), "status": "已发送"})
            self._send_json({"ok": True, "message": f"已成功发送 {len(results)} 个文件到打印机"})
        else:
            self._send_json({"ok": False, "message": "Not Found"}, 404)


def open_app_window(url: str):
    if IS_WINDOWS:
        for exe in (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ):
            if os.path.exists(exe):
                try:
                    subprocess.Popen([exe, f"--app={url}", "--window-size=1280,840"])
                    return
                except Exception:
                    pass
    if IS_MAC:
        for app in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"):
            if os.path.exists(app):
                try:
                    subprocess.Popen([app, f"--app={url}", "--window-size=1280,840"])
                    return
                except Exception:
                    pass
    webbrowser.open(url)


def stop_old_instances():
    """启动新版时自动关闭后台残留的旧版 BrotherPrintShell 进程，无缝接管端口。"""
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{DEFAULT_PORT}/api/shutdown", method="POST", data=b"{}")
        _DIRECT_OPENER.open(req, timeout=0.6)
        time.sleep(0.35)
    except Exception:
        pass
    if IS_WINDOWS:
        my_pid = os.getpid()
        ps = (
            f"$me={my_pid};"
            "Get-CimInstance Win32_Process | Where-Object { "
            "$_.ProcessId -ne $me -and ("
            "$_.Name -ieq 'BrotherPrintShell.exe' -or "
            "($_.CommandLine -and $_.CommandLine -match 'brother_print_shell\.py')"
            ") } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        try:
            _run_ps(ps, timeout=5)
            time.sleep(0.35)
        except Exception:
            pass


def main():
    stop_old_instances()
    port = DEFAULT_PORT
    server = None
    for p in range(DEFAULT_PORT, DEFAULT_PORT + 20):
        try:
            server = SilentHTTPServer(("127.0.0.1", p), RequestHandler)
            port = p; break
        except OSError:
            continue
    if server is None:
        sys.exit(1)
    url = f"http://127.0.0.1:{port}"
    print(f"[{APP_NAME} v{APP_VERSION}] 运行中: {url}")
    threading.Timer(0.6, lambda: open_app_window(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
