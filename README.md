# OOmkt Brother Print Shell

A local printing and scanning utility for Windows and macOS, designed around the Brother DCP-L2548DW. It brings printer queues, scanning, and invoice layouts into a single workspace.

[简体中文](README.zh-CN.md)

## What it does

- Print through an installed system queue, or send compatible jobs directly to a printer on your local network using IPP.
- Scan with eSCL on compatible devices. Preview a scan before sending it to print.
- Arrange two invoices on one A4 sheet with a 300 DPI output layout.
- View and manage print jobs where the printer or system queue supports it.

Other models may work, but compatibility with every printer is not claimed. This is an independent project and is not an official Brother product.

## Run locally

Use Python 3.11 if you are setting up the project for the first time; this is the version used by the Windows build workflow.

| System | How to start | Printing options |
| --- | --- | --- |
| Windows | Run `run.bat`, or run `python brother_print_shell.py` from the project folder. | Windows print queues or direct IPP. |
| macOS | Run `python3 brother_print_shell.py` from the project folder. | macOS print queues (CUPS) or direct IPP. |

The app opens a browser interface on your own computer. Use printer discovery only on a network you are allowed to use. A Windows driver can be installed separately when a system queue needs it; no vendor drivers are bundled in this repository.

## Build a Windows executable

On Windows, run `build_exe.bat` to build `dist/BrotherPrintShell.exe` with PyInstaller. The supplied GitHub Actions workflow can build the same executable. In Actions, run **Build Windows EXE** manually; a successful build provides the executable as a workflow artifact.

## Contribute

Try one print and one scan first, then report the operating system, printer model, connection type, and what you expected to happen. Use a small sample file with no customer or billing data. Do not attach real invoices, scans, print history, or network details to public issues.

Good first tests: Windows and macOS printer queues, direct IPP, eSCL scanning, and invoice alignment on A4.
