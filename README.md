# CAD 图纸批量导出 · Windows 版

macOS 原版 `~/cad-export-tool` 的 Windows 移植版。基础架构：
- `win_gui.py`：tkinter 图形界面
- `export_engine.py`：导出引擎（ODA→DXF→字体修复→CADCraft→PDF）
- `fonts/`：SHX 字体
- `vendor/cadcraft-cli.exe`：Windows CADCraft CLI（CI 下载）
- `oda/`：ODA File Converter（CI 下载安装）
- `build.spec`：PyInstaller 单文件打包
- `.github/workflows/build.yml`：GitHub Actions 在 Windows 上构建并上传 zip

本地构建（需在 Windows 上）：见 workflow 步骤。
# rebuild 1797840531
