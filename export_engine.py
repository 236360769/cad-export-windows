#!/usr/bin/env python3
"""CAD 图纸批量导出引擎（CADCraft 渲染链）。

历史版本用 ezdxf+matplotlib 渲染：ezdxf 无法加载 bigfont 中文字体，
回退 TTF 度量错误，导致中文文字叠压。2026-12 起改用开源 CADCraft
CLI（原生 SHX shape/bigfont/unifont 渲染），中文按字体真实笔程度量排版。

对外 CLI 契约保持不变（--mode/--paper/--json/@@PROGRESS/@@RESULT），
GUI 无需修改：
  python3 export_engine.py --mode batch|split_layout|split_frame
      [--paper 自动|A0..A4] [--mono] [--landscape|--portrait] --outdir DIR files...

流程：DWG --ODA--> DXF --解码\\M+转义--> 清洁 DXF
      --CADCraft convert--> 内容 PDF --fitz--> 标准纸张/单色后处理
"""
import argparse
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback

PAPER_MM = {"a0": (1189, 841), "a1": (841, 594), "a2": (594, 420),
            "a3": (420, 297), "a4": (297, 210)}
MM_TO_PT = 72.0 / 25.4
M_ESCAPE = re.compile(r"\\M\+(\d)([0-9A-Fa-f]{4})")
BAD_BIGFONT = re.compile(r"(?i)gbcbig0?(?:\.shx)?")
SAFE_BIGFONT = "hztxt.shx"

# 缺失字体统一映射到「仿宋」hzfs.shx（本机已验证：单线、中文与数字同高）。
# 缺任何字体时 CADCraft 会回退到系统 TTF（SimHei 等粗黑体），字高/字宽与
# SHX 数字对不上：中文变粗黑团、数字相对显得过大。统一映射到仿宋后，
# 中文与数字都是单线同高，图纸清爽一致。
FALLBACK_FONT = "hzfs.shx"

# ezdxf 读 DWG→DXF 产物时会刷上千行 ACAD_PROXY_OBJECT 的 warning，
# 会把 GUI 日志刷爆（不影响结果）。只留 error 级别。
logging.getLogger("ezdxf").setLevel(logging.ERROR)

# GUI 取消标志：图形界面把 _CANCEL[0] 置 True，引擎在当前图纸/图框结束后停止。
_CANCEL = [False]


def emit(s):
    print(s, flush=True)


def _res_dir():
    """资源根目录：PyInstaller 单文件解包目录，或源码目录。"""
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


def find_shx_dir():
    """SHX 字体搜索路径（`;` 分隔，CADCraft 按顺序找）。

    Windows 版：EXE 内嵌 fonts（解压到 _MEIPASS）+ 用户目录 cad-fonts。
    用户往 ~/cad-fonts 补字体即可生效；缺 hztxt.shx 时明确报错。
    """
    base = _res_dir()
    dirs = []
    for c in (os.path.join(base, "fonts"),
              os.path.join(os.path.expanduser("~"), "cad-fonts")):
        try:
            if os.path.isdir(c) and "hztxt.shx" in os.listdir(c):
                dirs.append(c)
        except Exception:
            continue
    if not dirs:
        raise RuntimeError("找不到 SHX 字体目录（需含 hztxt.shx）；检查 EXE 内 fonts 或用户目录 cad-fonts")
    return ";".join(dirs)


def merge_pdfs(paths, out_path):
    """把多份单页 PDF 合并成一份（每页一个图框）。

    天正整张图常把多张 A1 图框上下叠放在模型空间（如本测试图 7 张 42m×30m
    的图框）。整幅渲染时字高被压到 0.4pt，汉字糊成黑块、完全读不出来。
    分图框渲染后每页字高恢复到 3pt+ 清晰可读，再合并回一份 PDF：既保留
    「一个图纸 → 一个 PDF」的契约，又让文字/线条可辨认。
    """
    fitzmod = fitz()
    if fitzmod is None or not paths:
        return False
    if len(paths) == 1:
        if os.path.abspath(paths[0]) != os.path.abspath(out_path):
            shutil.move(paths[0], out_path)
        return True
    dst = fitzmod.open()
    try:
        for p in paths:
            src = fitzmod.open(p)
            try:
                dst.insert_pdf(src)
            finally:
                src.close()
        dst.save(out_path, garbage=3, deflate=True)
    finally:
        dst.close()
    for p in paths:
        try:
            os.remove(p)
        except OSError:
            pass
    return True


def verify_pdf(path):
    """渲染后体检：输出 PDF 必须能打开且至少有一条可见绘图路径，防静默空页。
    （缺 PyMuPDF 时跳过。）"""
    fitzmod = fitz()
    if fitzmod is None:
        return
    d = fitzmod.open(path)
    try:
        if len(d) < 1:
            raise RuntimeError("输出 PDF 没有页面: %s" % os.path.basename(path))
        n = len(d[0].get_drawings())
        if n < 1:
            raise RuntimeError("输出 PDF 是空页（无绘图路径）: %s" % os.path.basename(path))
    finally:
        d.close()


def find_cadcraft_cli():
    base = _res_dir()
    for cand in (os.path.join(base, "vendor", "cadcraft-cli.exe"),
                 os.path.join(base, "vendor", "cadcraft-cli"),
                 shutil.which("cadcraft-cli.exe"),
                 shutil.which("cadcraft-cli")):
        if cand and os.path.isfile(cand):
            return cand
    raise RuntimeError("找不到 cadcraft-cli.exe（应位于 EXE 内 vendor/ 目录）")


def find_oda():
    base = _res_dir()
    cands = [
        os.path.join(base, "oda", "ODAFileConverter.exe"),
        os.path.join(base, "oda", "ODAFileConverter_QT6_vc16_amd64dll", "ODAFileConverter.exe"),
    ]
    for cand in cands:
        if os.path.isfile(cand):
            return cand
    # 系统安装兜底
    for p in (shutil.which("ODAFileConverter.exe"),
              os.path.join(os.environ.get("ProgramFiles", ""),
                           "ODA", "ODAFileConverter", "ODAFileConverter.exe")):
        if p and os.path.isfile(p):
            return p
    raise RuntimeError("需要 ODA File Converter 才能读 DWG（EXE 内 oda/ 目录缺失）")


def decode_m_escapes(data):
    """天正 \\M+NXXXX 大字体转义 -> 真实中文（GBK，繁体回退 Big5）。"""

    def rep(m):
        try:
            return bytes.fromhex(m.group(2)).decode("gbk")
        except Exception:
            try:
                return bytes.fromhex(m.group(2)).decode("big5")
            except Exception:
                return m.group(0)

    return M_ESCAPE.sub(rep, data)


def _patched_style_names(data):
    names = set()
    order = []
    for rec in data.split("AcDbTextStyleTableRecord")[1:]:
        mn = re.search(r"\n  2\n([^\n]*)\n", rec)
        if not mn:
            continue
        nm = mn.group(1).strip()
        mb = re.search(r"\n  4\n([^\n]*)\n", rec)
        big = mb.group(1).strip() if mb else ""
        order.append(nm)
        if BAD_BIGFONT.search(big):
            names.add(nm)
    if order and order[0] in names:
        names.add("")  # 隐式默认样式 = 样式表第一条
    return names


def _available_font_names():
    """本机字体搜索目录里已有的字体文件名（小写，含 .shx / .ttf）。"""
    names = set()
    try:
        dirs = find_shx_dir().split(";")
    except Exception:
        dirs = []
    for d in dirs:
        try:
            for fn in os.listdir(d):
                if fn.lower().endswith((".shx", ".ttf")):
                    names.add(fn.lower())
        except Exception:
            continue
    return names


def _map_missing_fonts(data):
    """把任意缺失的字体映射到仿宋 hzfs.shx，避免 CADCraft 回退粗黑 TTF。

    扫描 STYLE 表的字体字段（组码 3=主字体 / 4=大字体）：字体名在本机字体
    目录里找不到（且不是内置占位名）时，统一替换成 FALLBACK_FONT。
    不碰 TEXT/MTEXT 实体内容。返回是否有改动。
    """
    avail = _available_font_names()
    if not avail:
        return data, False
    changed = [False]

    # 这些是 CADCraft 内置/无字形含义的名字，或空值，不当作「缺失字体」
    KEEP = {"", "standard", "txt", "annotative"}

    def repl(m):
        code, name = m.group(1), m.group(2).strip()
        low = name.lower()
        if not name or low in KEEP:
            return m.group(0)
        # 带不带扩展名都算存在
        base = low if low.endswith((".shx", ".ttf")) else low
        if base in avail or (base + ".shx") in avail or (base + ".ttf") in avail:
            return m.group(0)
        changed[0] = True
        return "\n  %s\n%s" % (code, FALLBACK_FONT)

    # 组码 3/4 出现在 AcDbTextStyleTableRecord 里；限定在该段内以防误伤实体。
    # 用 (?=\n) 前瞻匹配行尾，避免吃掉换行导致相邻字体字段漏匹配。
    parts = data.split("AcDbTextStyleTableRecord")
    # 第一段位于任何 STYLE 记录之前，不含字体字段；其余段紧跟在标记之后
    for i in range(1, len(parts)):
        parts[i] = re.sub(r"\n  ([34])\n([^\n]*)(?=\n)", repl, parts[i])
    return "AcDbTextStyleTableRecord".join(parts), changed[0]


def fix_text_styles(data):
    """修正不完整的大字体：gbcbig.shx 的字体记录 above=0（应为字格高），
    CADCraft 按「文字高/above」定标度 → 回退 1 → 用它的文字被放大十几倍叠在一起。
    改用同为本图纸已验证正常的 hztxt.shx 大字体（同 GBK 编码页），
    并把用过它的样式的文字宽度回调到原 gbcbig 的设计宽度。

    另外把缺失的 hzfs1/bzxw/bzhz 等大字体映射到本机已有字体，避免回退粗 TTF
    导致中文变粗黑团、与数字字高不匹配。"""
    data = data.replace("\r\n", "\n")  # 统一行尾（to_clean_dxf 读时已转 LF）
    data, _ = _map_missing_fonts(data)
    if not BAD_BIGFONT.search(data):
        return data
    patched = _patched_style_names(data)
    swapped = BAD_BIGFONT.sub(SAFE_BIGFONT, data)
    return fix_patched_text_width(swapped, patched)


CJK_RE = re.compile("[\u3000-\u9fff\uff00-\uffef]")
SEP_TEXT = "  0\nTEXT\n"


def fix_patched_text_width(data, patched):
    """hztxt 字形比 gbcbig 宽约 20%：给「大字体被换过」的样式（含隐式默认样式）的
    含中文 TEXT 补宽度因子 0.83（原未给 41 组时），让字串宽度回到原 gbcbig 设计值。"""
    if not patched:
        return data
    head, sep, body = data.partition(SEP_TEXT)
    if not sep:
        return data
    parts = body.split(SEP_TEXT)
    fixed = []
    for ch in parts:
        k = ch.find("\n  0\n")
        rec, rest = (ch[:k], ch[k:]) if k >= 0 else (ch, "")
        m = re.search(r"\n  7\n([^\n]*)\n", rec)
        st = m.group(1).strip() if m else ""
        if st in patched and CJK_RE.search(rec) and "\n 41\n" not in rec:
            new, n = re.subn(r"(\n 40\n[0-9.]+\n)", r"\1 41\n0.83\n", rec, 1)
            if n:
                rec = new
        fixed.append(rec + rest)
    return head + sep + SEP_TEXT.join(fixed)


def to_clean_dxf(path, workdir):
    """DWG->DXF（ODA）并解码 \\M+ 转义，返回清洁 DXF 路径。"""
    if path.lower().endswith(".dxf"):
        with open(path, encoding="utf-8", errors="replace") as f:
            data = f.read()
        if "\\M+" not in data and "gbcbig" not in data.lower():
            return path
        clean = os.path.join(workdir, ".clean_" + os.path.basename(path))
        with open(clean, "w", encoding="utf-8") as f:
            f.write(fix_text_styles(decode_m_escapes(data)))
        return clean
    # ODA File Converter 的入参是「文件夹」：直接传源文件所在目录会把同目录的
    # 所有 DWG 都转出来，listdir 顺序不定 → cands[0] 可能是别的图。必须把目标
    # DWG 单独复制到临时目录再转，并按文件名核对结果。
    indir = tempfile.mkdtemp(dir=workdir)
    outdir = tempfile.mkdtemp(dir=workdir)
    shutil.copy2(path, os.path.join(indir, os.path.basename(path)))
    subprocess.run([find_oda(), indir, outdir,
                    "ACAD2018", "DXF", "0", "1"], check=True, timeout=600,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    cands = [f for f in os.listdir(outdir) if f.lower().endswith(".dxf")]
    if not cands:
        raise RuntimeError("ODA 转换未产出 DXF: %s" % path)
    want = os.path.splitext(os.path.basename(path))[0].lower()
    hit = [c for c in cands if os.path.splitext(c)[0].lower() == want]
    if hit:
        dxf = os.path.join(outdir, hit[0])
    elif len(cands) == 1:
        dxf = os.path.join(outdir, cands[0])
    else:
        raise RuntimeError("ODA 输出与输入文件不对应: %s" % ", ".join(cands[:5]))
    with open(dxf, encoding="utf-8", errors="replace") as f:
        data = f.read()
    clean = os.path.join(outdir, ".clean_" + os.path.basename(dxf))
    with open(clean, "w", encoding="utf-8") as f:
        f.write(fix_text_styles(decode_m_escapes(data)))
    return clean


def entity_centers(doc):
    """一次算好每个实体的包围盒中心（裁剪图框时复用）。

    旧做法每裁一个图框就把 1 万多个实体的 bbox 重算一遍（实测 ~23s/遍），
    32 个图框就是 12 分钟。这里只算一遍，各图框按 handle 查中心。
    """
    from ezdxf import bbox as ez_bbox
    centers = {}
    for layout in doc.layouts:
        for e in layout:
            try:
                ext = ez_bbox.extents([e])
                if ext is None:
                    continue
                centers[e.dxf.handle] = ((ext.extmin.x + ext.extmax.x) / 2.0,
                                         (ext.extmin.y + ext.extmax.y) / 2.0)
            except Exception:
                continue
    return centers


def thin_text_strokes(doc, out_dxf, hundredths=13):
    """把文字类实体的线宽压到 0.13mm，另存一份 DXF。

    图纸里 TEXT/MTEXT 的线宽是 ByLayer(-1)，图层又是默认 0.25mm，于是字高
    只有 0.5mm 的小字也被 0.25mm 粗的笔画填满，缩小看就是一团黑。实测把
    文字线宽降到 0.13mm 后，字腔（字内空白）露出来，同字号清晰度明显提升，
    线条本身粗细不变。块定义里的文字（图框标题、设备编号）也要一起改。
    """
    n = 0
    thin_types = ("TEXT", "MTEXT", "ATTDEF", "ATTRIB")
    for layout in doc.layouts:
        for e in layout:
            if e.dxftype() in thin_types:
                try:
                    e.dxf.lineweight = hundredths
                    n += 1
                except Exception:
                    continue
    for blk in doc.blocks:
        for e in blk:
            if e.dxftype() in thin_types:
                try:
                    e.dxf.lineweight = hundredths
                    n += 1
                except Exception:
                    continue
    if not n:
        return None
    doc.saveas(out_dxf)
    return out_dxf


def cadcraft_convert(clean_dxf, out_pdf, window=None, centers=None):
    """CADCraft 渲染。

    window=(x0,y0,x1,y1) 时先把 DXF 裁剪到该矩形（删除框外实体）再整幅渲染。
    不用 CLI 的 --window：实测其坐标变换有 bug（内容偏移出页、缩放不均匀，
    导致文字变形叠压）。预处理裁剪走的是整幅渲染这条已验证的路径。
    """
    src = clean_dxf
    tmp = None
    if window:
        import ezdxf
        from ezdxf import bbox as ez_bbox
        doc = ezdxf.readfile(clean_dxf)
        x0, y0, x1, y1 = window

        fw, fh = x1 - x0, y1 - y0

        def clip_layout(layout):
            for e in list(layout):
                try:
                    ext = ez_bbox.extents([e])
                    if ext is None:
                        continue
                    if centers is not None:
                        c = centers.get(e.dxf.handle)
                        if c is None:
                            continue
                        cx, cy = c
                    else:
                        # 用包围盒中心判断归属：相邻图框共边（bx1 == x0），
                        # 用容差会把邻框一起留下
                        cx = (ext.extmin.x + ext.extmax.x) / 2
                        cy = (ext.extmin.y + ext.extmax.y) / 2
                    if not (x0 <= cx <= x1 and y0 <= cy <= y1):
                        layout.delete_entity(e)
                        continue
                    # 中心在图框内、但整体几何远超图框的实体要剔除：典型是跨多张
                    # 图的竖直标注带/索引条 INSERT（实测 01-P 里一个 18179×92202
                    # 的 INSERT 中心落在二层平面图内，渲染后散线上下伸出图框，
                    # 把自动页面拉成 280×593 的窄条）。用「实体包围盒与图框的
                    # 相交面积占自身面积比」判断，主体在图框外的直接删掉。
                    ex0, ey0, ex1, ey1 = ext.extmin.x, ext.extmin.y, ext.extmax.x, ext.extmax.y
                    iw = max(0.0, min(ex1, x1) - max(ex0, x0))
                    ih = max(0.0, min(ey1, y1) - max(ey0, y0))
                    earea = max((ex1 - ex0) * (ey1 - ey0), 1e-9)
                    # 小实体（尺寸远小于图框）完整保留；只有明显大于图框且
                    # 主体在框外的才剔除
                    if earea > fw * fh * 0.5 and (iw * ih) / earea < 0.4:
                        layout.delete_entity(e)
                except Exception:
                    continue

        clip_layout(doc.modelspace())
        for layout in doc.layouts:  # 图纸空间布局里也留着完整副本，必须一起裁
            if layout.name.lower() == "model":
                continue
            clip_layout(layout)
        tmp = os.path.join(tempfile.gettempdir(),
                           ".clip_" + os.path.basename(clean_dxf))
        doc.saveas(tmp)
        src = tmp
    cmd = [find_cadcraft_cli(), "convert", src, out_pdf]
    env = dict(os.environ, CADCRAFT_SHXPATH=find_shx_dir())
    subprocess.run(cmd, check=True, env=env, timeout=900,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if tmp:
        try:
            os.remove(tmp)
        except OSError:
            pass


def fitz():
    try:
        import fitz  # PyMuPDF
        return fitz
    except ImportError:
        return None


_PDF_NUM = rb"[-+]?(?:\d+(?:\.\d*)?|\.\d+)"
_RGB_OP = re.compile(rb"(?<![\w.])(" + _PDF_NUM + rb")\s+(" + _PDF_NUM + rb")\s+("
                     + _PDF_NUM + rb")\s+(rg|RG)(?=\s|$)")
_GRAY_OP = re.compile(rb"(?<![\w.])(" + _PDF_NUM + rb")\s+(g|G)(?=\s|$)")
_CMYK_OP = re.compile(rb"(?<![\w.])(" + _PDF_NUM + rb")\s+(" + _PDF_NUM + rb")\s+("
                      + _PDF_NUM + rb")\s+(" + _PDF_NUM + rb")\s+(k|K)(?=\s|$)")
_WIDTH_OP = re.compile(rb"(?<![\w.])(" + _PDF_NUM + rb")\s+w(?=\s|$)")


def scale_stroke_widths(doc, factor):
    """把 PDF 内容流里的线宽算子 w 乘以 factor。

    CADCraft 输出的线宽是**纸面毫米**（0.25mm→0.709pt 等标准线宽）。
    旧 apply_paper 用 show_pdf_page 把 Letter 页放大 ~3.03 倍铺到 A1，
    线宽也跟着 ×3.03：0.25mm 变 0.76mm，整数张图线条粗得发黑。
    这里在缩放后把 w 除回去，线宽回到 CAD 设定的纸面 mm（与 AutoCAD
    打印时线宽不随视口比例缩放一致）。
    """
    if abs(factor - 1.0) < 1e-6:
        return 0
    changed = 0
    for xref in range(1, doc.xref_length()):
        if not doc.xref_is_stream(xref):
            continue
        try:
            if doc.xref_get_key(xref, "Subtype")[1] == "/Image":
                continue
            data = doc.xref_stream(xref)
        except Exception:
            continue
        if b" w" not in data:
            continue

        def repl(m):
            try:
                v = float(m.group(1))
            except ValueError:
                return m.group(0)
            return ("%.4f w" % (v * factor)).encode()

        new = _WIDTH_OP.sub(repl, data)
        if new != data:
            doc.update_stream(xref, new)
            changed += 1
    return changed


def mono_blacken(doc):
    """把矢量内容流里的颜色算子改成纯黑（纯白遮挡保持白色）。

    旧做法是 600dpi 光栅化：源页只有 Letter(11×8.5in)，600dpi=6600px，
    铺到 A1(594mm) 后有效分辨率只剩 ~294dpi，字边发虚；灰度亮度又把青色
    文字（luminance 0.7）变成了浅灰。这里直接改 PDF 内容流的颜色算子：
    矢量不丢，放大任意倍数仍清晰，彩线/彩字全部变纯黑。
    """

    def repl_rgb(m):
        try:
            if min(float(m.group(1)), float(m.group(2)), float(m.group(3))) >= 0.99:
                return m.group(0)  # 纯白保持（遮挡/底色）
        except ValueError:
            return m.group(0)
        return b"0 0 0 " + m.group(4)

    def repl_gray(m):
        try:
            if float(m.group(1)) >= 0.99:
                return m.group(0)
        except ValueError:
            return m.group(0)
        return b"0 " + m.group(2)

    def repl_cmyk(m):
        try:
            if (float(m.group(1)) <= 0.01 and float(m.group(2)) <= 0.01
                    and float(m.group(3)) <= 0.01 and float(m.group(4)) <= 0.01):
                return m.group(0)  # C=M=Y=K=0 是白色
        except ValueError:
            return m.group(0)
        return b"0 0 0 1 " + m.group(5)

    changed = 0
    for xref in range(1, doc.xref_length()):
        if not doc.xref_is_stream(xref):
            continue
        try:
            if doc.xref_get_key(xref, "Subtype")[1] == "/Image":
                continue
            data = doc.xref_stream(xref)
        except Exception:
            continue
        if b" rg" not in data and b" RG" not in data and b" k" not in data \
                and b" K" not in data and b" g" not in data and b" G" not in data:
            continue
        new = _RGB_OP.sub(repl_rgb, data)
        new = _GRAY_OP.sub(repl_gray, new)
        new = _CMYK_OP.sub(repl_cmyk, new)
        if new != data:
            doc.update_stream(xref, new)
            changed += 1
    return changed


def _content_bbox(page, fitzmod):
    """页面实际绘图内容的包围盒（不含 CADCraft 默认 Letter 页的大片白边）。"""
    rect = None
    try:
        for _kind, r in page.get_bboxlog():
            rr = fitzmod.Rect(r)
            rect = rr if rect is None else (rect | rr)
    except Exception:
        rect = None
    if rect is None or rect.is_empty or rect.width <= 0 or rect.height <= 0:
        return page.rect
    return rect & page.rect


def apply_paper(out_pdf, paper, orientation, mono, lw_scale=1.0):
    """把内容 PDF 放到标准纸张上（等比缩放居中，AutoCAD 打印逻辑）。

    paper=None（自动）：按内容实际范围裁页（去掉 Letter 整页的大片白边）。
    paper 指定：输出精确 A0~A4 标准尺寸；orientation 为 None 时按内容宽高比
    自动选横向/纵向（旧版默认竖版，A1 图上内容只占 570×440mm，白边巨大）。
    mono：把矢量颜色算子改纯黑（不再 600dpi 光栅化，放大仍清晰）。
    lw_scale：线宽总倍率（1.0 = 保留 CAD 原线宽 0.25mm；0.7 ≈ 0.175mm）。
    缺 PyMuPDF 时原样保留（内容 PDF 即输出）。
    """
    fitzmod = fitz()
    if fitzmod is None:
        if paper or mono:
            emit("  ! 未装 PyMuPDF，跳过纸张/黑白后处理（输出为 CADCraft 原页）")
        return
    src = fitzmod.open(out_pdf)
    spage = src[0]
    bbox = _content_bbox(spage, fitzmod)
    # 给裁剪框留一点余量：bboxlog 的包围盒贴着最外圈图框线，直接当 clip
    # 可能把描边外缘切掉半个线宽。
    pad = 0.005 * max(bbox.width, bbox.height)
    bbox = fitzmod.Rect(bbox.x0 - pad, bbox.y0 - pad,
                        bbox.x1 + pad, bbox.y1 + pad) & spage.rect
    if paper:
        pw, ph = PAPER_MM[paper]
        if orientation is None:
            landscape = bbox.width >= bbox.height
        else:
            landscape = orientation == "landscape"
        if landscape:
            pw, ph = max(pw, ph), min(pw, ph)
        else:
            pw, ph = min(pw, ph), max(pw, ph)
        W, H = pw * MM_TO_PT, ph * MM_TO_PT
        margin = 0.02 * min(W, H)
    else:
        margin = 0.02 * min(bbox.width, bbox.height)
        W, H = bbox.width + 2 * margin, bbox.height + 2 * margin
    dst = fitzmod.open()
    page = dst.new_page(width=W, height=H)
    dest_rect = fitzmod.Rect(margin, margin, W - margin, H - margin)
    page.show_pdf_page(dest_rect, src, 0, clip=bbox)
    # 线宽不随纸张缩放（同 AutoCAD 的「线宽按图纸空间毫米」）：show_pdf_page
    # 会把内容按 scale 放大，线宽也一起放大，需要除回去。
    scale = min(dest_rect.width / bbox.width, dest_rect.height / bbox.height)
    lw_factor = (1.0 / scale) * lw_scale
    if abs(lw_factor - 1.0) > 0.02:
        scale_stroke_widths(dst, lw_factor)
    dst.set_metadata(src.metadata)
    if mono:
        mono_blacken(dst)
    # Windows 上不能覆盖仍被 src 打开的文件：PyMuPDF 保存到原路径时会先删旧文件
    # → Permission denied。先保存到临时文件，关闭 src/dst 后再替换。
    tmp_out = out_pdf + ".tmp"
    try:
        if os.path.exists(tmp_out):
            os.remove(tmp_out)
    except OSError:
        pass
    dst.save(tmp_out, garbage=3, deflate=True)
    dst.close()
    src.close()
    os.replace(tmp_out, out_pdf)
    ori = "横向" if (paper and landscape) else ("纵向" if paper else "")
    emit("    → %s%s %.0f×%.0fmm%s%s%s" % (
        (paper.upper() + " ") if paper else "自动页面 ",
        (" " + ori) if ori else "",
        W / MM_TO_PT, H / MM_TO_PT,
        " · 矢量黑白" if mono else "",
        (" · 线宽 %.2f×" % (1.0 / scale)) if abs(scale - 1.0) > 0.02 else "",
        (" · 线宽再×%.2f" % lw_scale) if abs(lw_scale - 1.0) > 0.01 else ""))


def detect_frames(doc):
    """识别模型空间图框（图纸边界），返回 [(bbox, title), ...]。

    与旧引擎一致：闭合大矩形、面积>=最大候选10%、去重、剔嵌套，
    用框内最大含"图"文字命名。
    """
    frames = []
    msp = doc.modelspace()
    for ent in msp.query("LWPOLYLINE"):
        try:
            if not ent.closed:
                continue
            pts = list(ent.get_points("xy"))
            if len(pts) < 4 or len(pts) > 64:
                continue
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            w, h = max(xs) - min(xs), max(ys) - min(ys)
            if w <= 0 or h <= 0:
                continue
            frames.append((w * h, min(xs), min(ys), max(xs), max(ys)))
        except Exception:
            continue
    # 图框也常是「整块插入」（匿名块 *Uxx）：块引用的包围盒本身就是图框，
    # 例如天正/天多的图框块在模型空间里没有对应的闭合多段线。
    try:
        from ezdxf import bbox as _ez_bbox
        for ent in msp.query("INSERT"):
            try:
                ext = _ez_bbox.extents([ent])
                if ext is None:
                    continue
                ix0, iy0 = ext.extmin.x, ext.extmin.y
                ix1, iy1 = ext.extmax.x, ext.extmax.y
                iw, ih = ix1 - ix0, iy1 - iy0
                if iw > 0 and ih > 0:
                    frames.append((iw * ih, ix0, iy0, ix1, iy1))
            except Exception:
                continue
    except Exception:
        pass
    if not frames:
        return []
    top_area = max(f[0] for f in frames)
    cands = [f for f in frames if f[0] >= top_area * 0.02]
    uniq = []
    for c in cands:
        if not any(abs(c[1] - u[1]) < 1 and abs(c[2] - u[2]) < 1
                   and abs(c[3] - u[3]) < 1 and abs(c[4] - u[4]) < 1 for u in uniq):
            uniq.append(c)

    def _contained(a, b):
        return (a[1] >= b[1] - 1 and a[2] >= b[2] - 1
                and a[3] <= b[3] + 1 and a[4] <= b[4] + 1
                and a[0] < b[0] * 0.98)

    final = [c for c in uniq if not any(_contained(c, o) for o in uniq if o is not c)]
    # 过滤两类误判图框：
    #  1) 细长条（长宽比 > 2.2）——如跨多张 A1 的竖直标注带/剖面索引条，
    #     实际不是图纸（实测 01-P平面图里被误收的一条 18179×92202）。
    #  2) 碎片小框（面积 < 中位面积 12%）——如会签栏、图例小方块（10600×11194）。
    # 真正的图框（A0~A4，含 A1+1/4 加长）长宽比都在 1.0~2.0 之间。
    def _aspect(c):
        w, h = c[3] - c[1], c[4] - c[2]
        return max(w, h) / max(min(w, h), 1e-6)
    final = [c for c in final if _aspect(c) <= 2.2]
    if final:
        areas = sorted(c[0] for c in final)
        med = areas[len(areas) // 2]
        final = [c for c in final if c[0] >= med * 0.12]
    final.sort(key=lambda c: (-c[2], c[1]))

    texts = []
    for ent in msp.query("TEXT MTEXT"):
        try:
            if ent.dxftype() == "TEXT":
                texts.append((ent.dxf.insert.x, ent.dxf.insert.y,
                              ent.dxf.height, ent.dxf.text))
            else:
                texts.append((ent.dxf.insert.x, ent.dxf.insert.y,
                              ent.dxf.char_height, ent.text))
        except Exception:
            continue
    result = []
    for c in final:
        x0, y0, x1, y1 = c[1], c[2], c[3], c[4]
        mx, my = (x1 - x0) * 0.10, (y1 - y0) * 0.10
        ex0, ey0, ex1, ey1 = x0 - mx, y0 - my, x1 + mx, y1 + my
        inside = [t for t in texts
                  if ex0 <= t[0] <= ex1 and ey0 <= t[1] <= ey1 and t[3].strip()]
        title = ""
        lables = {"图号", "图别", "图幅", "序号", "备注", "比例", "图纸名称",
                  "图名", "日期", "版本", "版次", "设计", "校对", "审核", "审定",
                  "批准", "制图", "项目负责", "项目名称", "子项名称", "阶段",
                  "工程号", "设 计", "建 筑", "结 构", "电 气", "总 图"}
        cands = []
        for t in inside:
            ns = "".join(t[3].split())
            if not ns or len(ns) > 20 or ns in lables:
                continue
            if ns.endswith("：") or ns.endswith(":") or ns.endswith("；") or ns.endswith(";") or "，" in ns or "。" in ns:
                continue
            if ns[0].isdigit() and ("、" in ns or ns.endswith(".")):
                continue
            if all(ch in "0-9.-_/()" for ch in ns):
                continue
            cands.append((t[2], ns))
        if cands:
            hmax = max(c[0] for c in cands)
            # 图框里常有超大装饰字（如「图」「例」单字 h=748）压过真正的图名
            # （「设计施工说明」h=600）。放宽到 0.5 再靠关键词加权选出图名。
            top = [c[1] for c in cands if c[0] >= hmax * 0.5]
            # 同一张图里常有同字高的多个标题型文字（如「二层给排水平面布置图」
            # 与「屋顶给排水平面布置图」并列，或图框角落的「图」「例」）。
            # 旧逻辑要求去重后恰好剩 1 个才取名，否则标题留空 → 命名失败。
            # 改为：先按图名关键词加权，再取出现次数最多者作为本图框标题。
            from collections import Counter
            keys = ("设计施工说明", "设备表", "系统图", "原理图", "平面布置图",
                    "平面图", "立面图", "剖面图", "大样图", "说明", "图例",
                    "深化", "大样", "结构图", "节点", "门窗", "图")
            def score(s):
                kw = sum(1 for k in keys if k in s)
                return (kw, Counter(top)[s])
            # 用 dict.fromkeys 保留首次出现顺序：set() 迭代顺序不稳定，两个
            # 同分标题（如不同楼层的系统图名）会导致每次导出文件名不一样。
            ranked = sorted(dict.fromkeys(top), key=score, reverse=True)
            if ranked:
                title = ranked[0].rstrip("：: ，,、.。-_")
        result.append(((x0, y0, x1, y1), title))
    return result


def safe_name(s):
    return "".join(c if c not in '\\/:*?"<>|' else "_" for c in s)


def sheet_tags(doc, frames):
    """按图纸目录给每个图框生成「户型_图号」标签（如 C070_E01）。

    旧版用框内最大字体当标题，得到的常是图幅/户型（A1、C070、A1+1/4），
    文件名看不出是哪张图。图纸目录（含 E00..E0n 的图框）里有图号，每个
    图框的标题栏里也有本图图号与户型号，用它们拼标签最稳。
    找不到目录/图号时返回 None，调用方回退到旧的标题命名。
    """
    import re as _re
    texts = []
    try:
        for ent in doc.modelspace().query("TEXT MTEXT"):
            try:
                p = ent.dxf.insert
                s = ent.dxf.text if ent.dxftype() == "TEXT" else ent.text
                texts.append((p.x, p.y, "".join(s.split())))
            except Exception:
                continue
    except Exception:
        return [None] * len(frames)
    if not frames:
        return []

    def inside(frame):
        x0, y0, x1, y1 = frame[0]
        return [(x, y, s) for (x, y, s) in texts
                if x0 <= x <= x1 and y0 <= y <= y1 and s]

    code_re = _re.compile(r"[A-Z]{1,2}\d{2,3}")
    unit_re = _re.compile(r"[A-Z]{1,3}\d{3,4}")
    catalog_codes = set()
    catalog_units = set()
    for fr in frames:
        ins = inside(fr)
        if any("图纸目录" in s for _, _, s in ins):
            for _, _, s in ins:
                if unit_re.fullmatch(s):
                    catalog_units.add(s)
                elif code_re.fullmatch(s):
                    catalog_codes.add(s)
    catalog_codes -= catalog_units  # C070 这类户型码与图号同形，要排除

    tags = []
    for fr in frames:
        ins = inside(fr)
        from collections import Counter
        units = Counter(s for _, _, s in ins if unit_re.fullmatch(s))
        codes = Counter(s for _, _, s in ins
                        if code_re.fullmatch(s) and s not in catalog_units
                        and (not catalog_codes or s in catalog_codes))
        code = codes.most_common(1)[0][0] if codes else ""
        unit = units.most_common(1)[0][0] if units else ""
        tags.append("_".join(p for p in (unit, code) if p) or None)
    return tags


def main():
    p = argparse.ArgumentParser(description="CAD 图纸批量导出引擎（CADCraft）")
    p.add_argument("--mode", default="batch",
                   choices=["batch", "split_layout", "split_frame"])
    p.add_argument("--outdir", required=True)
    p.add_argument("--mono", action="store_true")
    p.add_argument("--landscape", action="store_true")
    p.add_argument("--portrait", action="store_true")
    p.add_argument("--paper", default="自动")
    p.add_argument("--lineweight", default="细",
                   choices=["标准", "细", "特细"],
                   help="线宽：标准=按 CAD 原线宽(0.25mm)；细=×0.7；特细=×0.5")
    p.add_argument("--no-thin-text", action="store_true",
                   help="不压缩文字笔画（默认把文字线宽降到 0.13mm，小字更清楚）")
    p.add_argument("--json", action="store_true")
    p.add_argument("files", nargs="+")
    args = p.parse_args()

    if args.landscape and args.portrait:
        p.error("--landscape 与 --portrait 只能二选一")
    orientation = "landscape" if args.landscape else (
        "portrait" if args.portrait else None)  # None = 按内容方向自动

    paper_map = {"自动": None, "A0": "a0", "A1": "a1", "A2": "a2",
                 "A3": "a3", "A4": "a4"}
    paper = paper_map.get(str(args.paper).upper(), paper_map.get(args.paper))
    lw_scale = {"标准": 1.0, "细": 0.7, "特细": 0.5}.get(args.lineweight, 1.0)

    files = [os.path.expanduser(f) for f in args.files]
    total = len(files)
    ok_count = 0
    failed_count = 0

    from collections import Counter
    stem_counts = Counter(os.path.splitext(os.path.basename(f))[0].lower()
                          for f in files)

    workdir = tempfile.mkdtemp(prefix="cadx_")
    cli = find_cadcraft_cli()

    for idx, path in enumerate(files, 1):
        if _CANCEL[0]:
            emit("已取消。")
            break
        stem = os.path.splitext(os.path.basename(path))[0]
        ext = os.path.splitext(path)[1].lower().lstrip(".")
        name = stem if stem_counts[stem.lower()] == 1 else f"{stem}_{ext}"
        emit(f"@@PROGRESS {idx}|{total}|{os.path.basename(path)}")
        emit(f"[{idx}/{total}] {os.path.basename(path)}")
        try:
            clean = to_clean_dxf(path, workdir)
            import ezdxf
            doc = ezdxf.readfile(clean)
            frames = detect_frames(doc)
            # 文字笔画压细：字高 0.5mm 的小字用 0.25mm 笔画会糊成一团，
            # 降到 0.13mm 后字腔露出来。线条本身不受影响。
            render_src = clean
            if not args.no_thin_text:
                try:
                    thin = os.path.join(workdir, ".thin_" + os.path.basename(clean))
                    render_src = thin_text_strokes(doc, thin) or clean
                except Exception:
                    render_src = clean

            outputs = []
            # 天正整张图常把多张 A1 图框上下叠放在模型空间。整幅渲染时字高被
            # 压到 0.4pt，汉字糊成黑块、完全读不出（用户反馈的「识别不了天正
            # 文字及线条」）。batch 模式遇到多图框时，改为逐框渲染再合并成一份
            # PDF：保持「一个图纸 → 一个 PDF」契约，同时让文字/线条清晰可读。
            auto_batch_split = args.mode == "batch" and len(frames) >= 2
            if (args.mode in ("split_frame", "split_layout") or auto_batch_split) and frames:
                emit(f"  识别到 {len(frames)} 个图框" +
                     ("（整图字高过小，自动分框渲染后合并）" if auto_batch_split else ""))
                centers = entity_centers(doc)  # 各图框裁剪共用，只算一遍
                # 过滤「只有一行注记的小框」：真图纸至少几十个实体（本图最少 32），
                # 这种小框里只有 1 行字（实测 2~5 个实体），不是图纸。
                counts = [0] * len(frames)
                for cx, cy in centers.values():
                    for i, (b, _t) in enumerate(frames):
                        if b[0] <= cx <= b[2] and b[1] <= cy <= b[3]:
                            counts[i] += 1
                            break
                keep = [i for i, c in enumerate(counts) if c >= 10]
                if keep and len(keep) < len(frames):
                    emit("  · 跳过 %d 个只有注记的小框" % (len(frames) - len(keep)))
                    frames = [frames[i] for i in keep]
                tags = sheet_tags(doc, frames)
                usedtags = set()
                for i, (fr, title) in enumerate(frames, 1):
                    if _CANCEL[0]:
                        emit("已取消。")
                        break
                    tag = tags[i - 1] if i - 1 < len(tags) else None
                    # 天正图纸标题栏的图名（「一层给排水平面布置图」）比从图纸
                    # 目录正则捞出的管径/窗号（DN50、LC0615）更像文件名。
                    # 标题有效时优先用它，sheet_tags 作为兜底。
                    if title and len(title) >= 3:
                        base = safe_name(title)
                    elif tag:
                        base = safe_name(tag)
                    else:
                        base = f"图框{i}"
                    tag = base
                    k = 2
                    while tag in usedtags:
                        tag = f"{base}_{k}"
                        k += 1
                    usedtags.add(tag)
                    if auto_batch_split:
                        out = os.path.join(workdir, f".frame_{i:02d}_{tag}.pdf")
                    else:
                        out = os.path.join(args.outdir, f"{name}_{tag}.pdf")
                    cadcraft_convert(render_src, out, window=fr, centers=centers)
                    verify_pdf(out)
                    apply_paper(out, paper, orientation, args.mono, lw_scale)
                    outputs.append(out)
                if auto_batch_split:
                    merged = os.path.join(args.outdir, f"{name}.pdf")
                    if merge_pdfs(outputs, merged):
                        emit(f"  · 已合并 {len(frames)} 张图框为 1 份 PDF（文字按每框比例渲染）")
                        outputs = [merged]
                    else:
                        emit("  ! PDF 合并不可用，图框已分别输出为单独 PDF")
            else:
                out = os.path.join(args.outdir, f"{name}.pdf")
                cadcraft_convert(render_src, out)
                verify_pdf(out)
                apply_paper(out, paper, orientation, args.mono, lw_scale)
                outputs.append(out)

            for out in outputs:
                ok_count += 1
                emit(f"  ✓ {os.path.basename(out)}")
        except Exception as e:
            failed_count += 1
            emit(f"  ✗ 导出失败: {e}")
            emit(traceback.format_exc().strip())

    try:
        shutil.rmtree(workdir, ignore_errors=True)
    except Exception:
        pass
    emit(f"@@RESULT {ok_count}|{failed_count}")
    emit(f"完成！共导出 {ok_count} 个 PDF。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        emit(f"严重错误: {e}")
        emit(traceback.format_exc().strip())
        sys.exit(1)
