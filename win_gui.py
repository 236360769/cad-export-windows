#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CAD 图纸批量导出 PDF —— Windows 图形界面（tkinter）。

在进程内加载 export_engine.py 并在后台线程运行（PyInstaller 单文件模式下
sys.executable 是 EXE 自身，不能靠再启动 EXE 来跑脚本；进程内调用最稳）。
"""
import os
import sys
import threading
import queue
import importlib.util
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

APP_TITLE = "CAD 图纸批量导出 PDF · Windows 版"


def res_dir():
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


def engine_script():
    p = os.path.join(res_dir(), "export_engine.py")
    if os.path.isfile(p):
        return p
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "export_engine.py")


def load_engine():
    """从数据文件动态加载导出引擎模块。"""
    path = engine_script()
    spec = importlib.util.spec_from_file_location("cad_export_engine", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _QueueWriter:
    """把引擎 print / emit 的输出送进队列（主线程定时读取）。"""

    def __init__(self, q):
        self.q = q
        self._buf = ""

    def write(self, s):
        if not s:
            return 0
        self.q.put(("text", s))
        return len(s)

    def flush(self):
        pass

    def isatty(self):
        return False


class App:
    def __init__(self, root):
        self.root = root
        root.title(APP_TITLE)
        root.geometry("760x620")
        root.minsize(680, 540)

        self.files = []
        self.running = False
        self.proc = None
        self.engine = None
        self.q = queue.Queue()

        self.mode = tk.StringVar(value="batch")
        self.paper = tk.StringVar(value="A1")
        self.lineweight = tk.StringVar(value="细")
        self.mono = tk.BooleanVar(value=False)
        self.orientation = tk.StringVar(value="auto")
        self.outdir = tk.StringVar(value=os.path.join(os.path.expanduser("~"), "CAD导出"))

        self._build()
        self.root.after(120, self._drain)

    # ---------- UI ----------
    def _build(self):
        r = ttk.Frame(self.root, padding=12)
        r.pack(fill=tk.BOTH, expand=True)

        head = ttk.Frame(r)
        head.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(head, text="CAD 图纸批量导出 PDF", font=("Microsoft YaHei", 15, "bold")).pack(anchor=tk.W)
        ttk.Label(head, text="把 DWG / DXF 图纸批量导出为 PDF · 本机运行", foreground="#666").pack(anchor=tk.W)

        fbox = ttk.LabelFrame(r, text=" 图纸文件 ", padding=8)
        fbox.pack(fill=tk.BOTH, pady=(0, 8))
        self.listbox = tk.Listbox(fbox, height=6, selectmode=tk.EXTENDED, font=("Consolas", 10))
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb = ttk.Scrollbar(fbox, command=self.listbox.yview)
        sb.pack(side=tk.LEFT, fill=tk.Y)
        self.listbox.config(yscrollcommand=sb.set)

        fbtn = ttk.Frame(fbox)
        fbtn.pack(side=tk.LEFT, fill=tk.Y, padx=(8, 0))
        ttk.Button(fbtn, text="选择文件…", command=self.add_files, width=12).pack(pady=2)
        ttk.Button(fbtn, text="选择文件夹…", command=self.add_folder, width=12).pack(pady=2)
        ttk.Button(fbtn, text="清空", command=self.clear_files, width=12).pack(pady=2)

        obox = ttk.LabelFrame(r, text=" 导出选项 ", padding=8)
        obox.pack(fill=tk.X, pady=(0, 8))

        row1 = ttk.Frame(obox); row1.pack(fill=tk.X, pady=3)
        ttk.Label(row1, text="导出方式", width=10).pack(side=tk.LEFT)
        ttk.Radiobutton(row1, text="批量导出（每图一个 PDF）", variable=self.mode, value="batch").pack(side=tk.LEFT)
        ttk.Radiobutton(row1, text="自动识别图框拆分", variable=self.mode, value="split_frame").pack(side=tk.LEFT)
        ttk.Radiobutton(row1, text="按布局拆分", variable=self.mode, value="split_layout").pack(side=tk.LEFT)

        row2 = ttk.Frame(obox); row2.pack(fill=tk.X, pady=3)
        ttk.Label(row2, text="纸张", width=10).pack(side=tk.LEFT)
        ttk.Combobox(row2, textvariable=self.paper, values=["自动", "A0", "A1", "A2", "A3", "A4"],
                     state="readonly", width=8).pack(side=tk.LEFT)
        ttk.Label(row2, text="  方向", width=6).pack(side=tk.LEFT)
        ttk.Combobox(row2, textvariable=self.orientation, values=["auto", "横向", "纵向"],
                     state="readonly", width=8).pack(side=tk.LEFT)
        ttk.Label(row2, text="  线宽", width=6).pack(side=tk.LEFT)
        ttk.Combobox(row2, textvariable=self.lineweight, values=["标准", "细", "特细"],
                     state="readonly", width=8).pack(side=tk.LEFT)
        ttk.Checkbutton(row2, text="黑白线条", variable=self.mono).pack(side=tk.LEFT, padx=(12, 0))

        row3 = ttk.Frame(obox); row3.pack(fill=tk.X, pady=3)
        ttk.Label(row3, text="输出到", width=10).pack(side=tk.LEFT)
        ttk.Entry(row3, textvariable=self.outdir).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(row3, text="浏览…", command=self.choose_outdir, width=8).pack(side=tk.LEFT, padx=(4, 0))

        abar = ttk.Frame(r); abar.pack(fill=tk.X, pady=(0, 8))
        self.start_btn = ttk.Button(abar, text="开始导出", command=self.start)
        self.start_btn.pack(side=tk.LEFT)
        self.cancel_btn = ttk.Button(abar, text="取消", command=self.cancel, state=tk.DISABLED)
        self.cancel_btn.pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(abar, text="打开输出目录", command=self.open_outdir).pack(side=tk.LEFT, padx=(6, 0))
        self.progress = ttk.Progressbar(abar, mode="determinate", length=220)
        self.progress.pack(side=tk.RIGHT)
        self.status = ttk.Label(abar, text="就绪")
        self.status.pack(side=tk.RIGHT, padx=(0, 10))

        lbox = ttk.LabelFrame(r, text=" 日志 ", padding=6)
        lbox.pack(fill=tk.BOTH, expand=True)
        self.log = tk.Text(lbox, height=10, font=("Consolas", 9), wrap=tk.NONE)
        self.log.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        lsb = ttk.Scrollbar(lbox, command=self.log.yview)
        lsb.pack(side=tk.LEFT, fill=tk.Y)
        self.log.config(yscrollcommand=lsb.set)

    # ---------- actions ----------
    def add_files(self):
        paths = filedialog.askopenfilenames(
            title="选择图纸", filetypes=[("CAD 图纸", "*.dwg *.dxf *.DWG *.DXF"),
                                       ("DWG", "*.dwg"), ("DXF", "*.dxf"), ("所有文件", "*.*")])
        for p in paths:
            if p not in self.files:
                self.files.append(p)
        self._refresh_list()

    def add_folder(self):
        d = filedialog.askdirectory(title="选择文件夹")
        if not d:
            return
        n = 0
        for name in os.listdir(d):
            if name.lower().endswith((".dwg", ".dxf")):
                p = os.path.join(d, name)
                if p not in self.files:
                    self.files.append(p); n += 1
        self._refresh_list()
        messagebox.showinfo("已添加", "添加 %d 个图纸" % n)

    def clear_files(self):
        self.files = []
        self._refresh_list()

    def _refresh_list(self):
        self.listbox.delete(0, tk.END)
        for p in self.files:
            self.listbox.insert(tk.END, os.path.basename(p))

    def choose_outdir(self):
        d = filedialog.askdirectory(title="输出目录", initialdir=self.outdir.get())
        if d:
            self.outdir.set(d)

    def open_outdir(self):
        d = self.outdir.get()
        if os.path.isdir(d):
            try:
                os.startfile(d)
            except Exception:
                pass
        else:
            messagebox.showwarning("提示", "输出目录不存在")

    def start(self):
        if self.running:
            return
        if not self.files:
            messagebox.showwarning("提示", "请先选择图纸文件")
            return
        os.makedirs(self.outdir.get(), exist_ok=True)

        argv = ["--mode", self.mode.get(),
                "--outdir", self.outdir.get(), "--lineweight", self.lineweight.get()]
        if self.mono.get():
            argv.append("--mono")
        ori = self.orientation.get()
        if ori == "横向":
            argv.append("--landscape")
        elif ori == "纵向":
            argv.append("--portrait")
        if self.paper.get() != "自动":
            argv += ["--paper", self.paper.get()]
        argv += self.files

        self.log.delete("1.0", tk.END)
        self._log("开始导出…\n")
        self.running = True
        self.start_btn.config(state=tk.DISABLED)
        self.cancel_btn.config(state=tk.NORMAL)
        self.progress["value"] = 0
        self.progress["maximum"] = max(len(self.files), 1)
        self.status.config(text="导出中…")

        threading.Thread(target=self._run_engine, args=(argv,), daemon=True).start()

    def _run_engine(self, argv):
        """后台线程：进程内运行引擎，标准输出重定向到队列。"""
        old_stdout = sys.stdout
        old_argv = list(sys.argv)
        rc = 0
        try:
            sys.stdout = _QueueWriter(self.q)
            sys.argv = ["export_engine.py"] + argv
            if self.engine is None:
                self.engine = load_engine()
            # 重置取消标志
            if hasattr(self.engine, "_CANCEL"):
                self.engine._CANCEL[0] = False
            rc = self.engine.main()
            if rc is None:
                rc = 0
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 1
        except Exception as e:
            self.q.put(("text", "\n错误: %s\n" % e))
            rc = 1
        finally:
            sys.stdout = old_stdout
            sys.argv = old_argv
            self.q.put(("done", rc))

    def _drain(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "text":
                    self._log(val)
                    if val.startswith("@@PROGRESS"):
                        try:
                            parts = val.strip().split()
                            cur, total = parts[1].split("|")[:2]
                            self.progress["maximum"] = int(total)
                            self.progress["value"] = int(cur)
                            self.status.config(text="%s/%s" % (cur, total))
                        except Exception:
                            pass
                elif kind == "done":
                    self._done(val)
        except queue.Empty:
            pass
        if self.running or True:
            self.root.after(120, self._drain)

    def _log(self, s):
        self.log.insert(tk.END, s)
        self.log.see(tk.END)

    def _done(self, code=0):
        self.running = False
        self.start_btn.config(state=tk.NORMAL)
        self.cancel_btn.config(state=tk.DISABLED)
        if code == 0:
            self.status.config(text="完成")
        else:
            self.status.config(text="结束（代码 %s）" % code)
        self.progress["value"] = self.progress["maximum"]
        self._log("\n导出进程结束。\n")

    def cancel(self):
        if self.running and self.engine is not None and hasattr(self.engine, "_CANCEL"):
            self.engine._CANCEL[0] = True
            self._log("\n正在取消（当前图纸完成后停止）…\n")


def run_cli(argv):
    """命令行模式（无界面）：--cli 之后的参数交给引擎。
    日志写到 --log 指定的文件，或环境变量 CADEXPORT_LOG 指定的文件。
    用于在 CI 上冒烟测试，也方便命令行批处理。"""
    logpath = None
    rest = []
    i = 0
    while i < len(argv):
        if argv[i] == "--log" and i + 1 < len(argv):
            logpath = argv[i + 1]
            i += 2
            continue
        rest.append(argv[i])
        i += 1
    if not logpath:
        logpath = os.environ.get("CADEXPORT_LOG")
    f = None
    if logpath:
        try:
            f = open(logpath, "w", encoding="utf-8")
            sys.stdout = f
            sys.stderr = f
        except Exception:
            f = None

    def _log(msg):
        try:
            if f:
                f.write(msg + "\n"); f.flush()
        except Exception:
            pass

    _log("res_dir=%s" % res_dir())
    _log("engine_script=%s" % engine_script())
    try:
        _log("files in res_dir: %s" % ", ".join(sorted(os.listdir(res_dir()))[:40]))
    except Exception:
        pass
    sys.argv = ["export_engine.py"] + rest
    rc = 1
    try:
        mod = load_engine()
        try:
            _log("cadcraft=%s" % mod.find_cadcraft_cli())
        except Exception as e:
            _log("find_cadcraft_cli ERR: %r" % e)
        try:
            _log("oda=%s" % mod.find_oda())
        except Exception as e:
            _log("find_oda ERR: %r" % e)
        try:
            _log("shx=%s" % mod.find_shx_dir())
        except Exception as e:
            _log("find_shx_dir ERR: %r" % e)
        rc = mod.main()
        if rc is None:
            rc = 0
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else 1
    except Exception:
        import traceback
        _log(traceback.format_exc())
        rc = 1
    finally:
        try:
            if f:
                f.flush(); f.close()
        except Exception:
            pass
    return rc if isinstance(rc, int) else 0


def main():
    root = tk.Tk()
    try:
        root.iconbitmap(default=os.path.join(res_dir(), "app.ico"))
    except Exception:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    if "--cli" in sys.argv:
        _i = sys.argv.index("--cli")
        sys.exit(run_cli(sys.argv[_i + 1:]))
    main()
