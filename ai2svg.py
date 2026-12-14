#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ai2svg.py -- Adobe Illustrator (.ai / .eps / .pdf) を SVG に変換するツール

エンジン:
  1. PyMuPDF (pip install pymupdf)  ... 主エンジン。外部バイナリ不要
  2. Inkscape CLI (任意)           ... 高忠実度。テキスト保持やEPS系に強い

GUI:  python ai2svg.py
CLI:  python ai2svg.py --cli input.ai [more.ai ...] -o outdir [--engine auto|pymupdf|inkscape]

Author: (東川) / MIT License
"""

from __future__ import annotations

import argparse
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import traceback
from dataclasses import dataclass, field
from pathlib import Path

# --------------------------------------------------------------------------
# PyMuPDF (1.24 以降は pymupdf、旧版は fitz)
# --------------------------------------------------------------------------
try:
    import pymupdf  # type: ignore
except ImportError:  # pragma: no cover
    try:
        import fitz as pymupdf  # type: ignore
    except ImportError:
        pymupdf = None


SUPPORTED_SUFFIXES = {".ai", ".pdf", ".eps", ".ps"}

# Windows でコンソールを出さないフラグ
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


# ==========================================================================
# ファイル種別の判定
# ==========================================================================
@dataclass
class AiInfo:
    """入力ファイルの中身を事前診断した結果"""

    path: Path
    kind: str = "unknown"          # 'pdf' | 'postscript' | 'unknown'
    pages: int = 0                 # アートボード数
    has_vector: bool = False       # ベクター要素が存在するか
    preview_only: bool = False     # プレビュー画像のみ (= PDF互換OFF の疑い)
    note: str = ""


def inspect_input(path: Path) -> AiInfo:
    """ヘッダとページ内容から変換可能性を診断する。"""
    info = AiInfo(path=path)

    try:
        with open(path, "rb") as f:
            head = f.read(1024)
    except OSError as e:
        info.note = f"読み込み失敗: {e}"
        return info

    if head.startswith(b"%PDF-"):
        info.kind = "pdf"
    elif head.startswith(b"%!PS"):
        info.kind = "postscript"
        info.note = ("PostScript/EPS 形式です（Illustrator 8 以前、または "
                     "EPS として保存されたファイル）。Ghostscript または "
                     "Inkscape が必要です。")
        return info
    else:
        info.note = "既知のヘッダではありません。PDF として読み込みを試みます。"
        info.kind = "pdf"

    if pymupdf is None:
        info.note = "PyMuPDF 未導入のため詳細診断をスキップしました。"
        return info

    # PDF互換OFF の .ai は「ページ内容がプレビュー画像1枚だけ」になる
    try:
        with pymupdf.open(path) as doc:
            info.pages = doc.page_count
            if doc.page_count:
                page = doc[0]
                n_draw = len(page.get_drawings())
                n_text = len(page.get_text("text").strip())
                n_img = len(page.get_images(full=True))
                info.has_vector = bool(n_draw or n_text)
                if not info.has_vector and n_img:
                    info.preview_only = True
                    info.note = (
                        "ベクターデータが見つかりません。Illustrator の保存時に"
                        "「PDF互換ファイルを作成」がOFFだった可能性が高いです。"
                    )
    except Exception as e:  # 破損・暗号化など
        info.note = f"PDF として開けません: {e}"

    return info


# ==========================================================================
# SVG の後処理
# ==========================================================================
_SVG_TAG_RE = re.compile(r"<svg\b[^>]*>", re.IGNORECASE)
_DRAW_RE = re.compile(r"<(path|text|rect|circle|ellipse|line|polyline|polygon|use)\b")


def count_drawables(svg: str) -> int:
    return len(_DRAW_RE.findall(svg))


def ensure_viewbox(svg: str) -> str:
    """viewBox が無い場合に width/height から補う（レスポンシブ表示のため）。"""
    m = _SVG_TAG_RE.search(svg)
    if not m:
        return svg
    tag = m.group(0)
    if "viewBox" in tag or "viewbox" in tag:
        return svg

    def _num(attr: str) -> float | None:
        mm = re.search(rf'{attr}\s*=\s*"([\d.]+)', tag)
        return float(mm.group(1)) if mm else None

    w, h = _num("width"), _num("height")
    if not (w and h):
        return svg
    new_tag = tag[:-1] + f' viewBox="0 0 {w:g} {h:g}">'
    return svg[: m.start()] + new_tag + svg[m.end():]


# ==========================================================================
# エンジン: PyMuPDF
# ==========================================================================
def convert_with_pymupdf(
    src: Path,
    outdir: Path,
    *,
    text_as_path: bool = True,
    all_pages: bool = True,
    scale: float = 1.0,
) -> list[Path]:
    if pymupdf is None:
        raise RuntimeError("PyMuPDF が未導入です:  pip install pymupdf")

    outputs: list[Path] = []
    matrix = pymupdf.Matrix(scale, scale) if scale != 1.0 else None

    with pymupdf.open(src) as doc:
        indices = range(doc.page_count) if all_pages else [0]
        multi = len(list(indices)) > 1
        for i in indices:
            svg = doc[i].get_svg_image(
                matrix=matrix, text_as_path=1 if text_as_path else 0
            )
            svg = ensure_viewbox(svg)
            stem = f"{src.stem}_artboard{i + 1}" if multi else src.stem
            dest = outdir / f"{stem}.svg"
            dest.write_text(svg, encoding="utf-8")
            outputs.append(dest)
    return outputs


# ==========================================================================
# エンジン: Ghostscript (EPS/PS → PDF の前処理)
# ==========================================================================
_GS_NAMES = ["gs", "gswin64c", "gswin32c"]
_GS_GLOBS = [
    r"C:\Program Files\gs\*\bin\gswin64c.exe",
    r"C:\Program Files\gs\*\bin\gswin32c.exe",
    r"C:\Program Files (x86)\gs\*\bin\gswin32c.exe",
]


def find_ghostscript() -> str | None:
    for name in _GS_NAMES:
        exe = shutil.which(name)
        if exe:
            return exe
    import glob
    for pat in _GS_GLOBS:
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]          # 最新バージョンを採用
    return None


def ps_to_pdf(src: Path, dest: Path, gs: str | None = None) -> Path:
    """EPS/PS を Ghostscript で PDF 化する（-dEPSCrop で余白を詰める）。"""
    exe = gs or find_ghostscript()
    if not exe:
        raise RuntimeError(
            "Ghostscript が見つかりません。EPS形式の .ai には必須です。")
    cmd = [
        exe, "-dNOPAUSE", "-dBATCH", "-dSAFER", "-dQUIET",
        "-sDEVICE=pdfwrite", "-dEPSCrop",
        f"-sOutputFile={dest}", str(src),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                         creationflags=_NO_WINDOW)
    if not dest.exists() or dest.stat().st_size == 0:
        raise RuntimeError(
            f"Ghostscript 失敗 (code={res.returncode}): "
            f"{(res.stderr or res.stdout or '').strip()[:300]}")
    return dest


def convert_with_ghostscript(
    src: Path,
    outdir: Path,
    *,
    text_as_path: bool = True,
    all_pages: bool = True,
    scale: float = 1.0,
) -> list[Path]:
    """EPS/PS を一旦 PDF 化してから PyMuPDF で SVG 化する。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        mid = ps_to_pdf(src, Path(td) / f"{src.stem}.pdf")
        outs = convert_with_pymupdf(
            mid, outdir, text_as_path=text_as_path,
            all_pages=all_pages, scale=scale)

    # 中間PDFの名前（=元ファイル名）で出るので、そのままで問題なし
    return outs


# ==========================================================================
# エンジン: Inkscape CLI
# ==========================================================================
_INKSCAPE_CANDIDATES = [
    r"C:\Program Files\Inkscape\bin\inkscape.exe",
    r"C:\Program Files\Inkscape\inkscape.exe",
    r"C:\Program Files (x86)\Inkscape\bin\inkscape.exe",
    "/usr/bin/inkscape",
    "/usr/local/bin/inkscape",
    "/snap/bin/inkscape",
]


def find_inkscape() -> str | None:
    exe = shutil.which("inkscape")
    if exe:
        return exe
    for cand in _INKSCAPE_CANDIDATES:
        if Path(cand).exists():
            return cand
    return None


_inkscape_opts_cache: dict[str, set[str]] = {}


def inkscape_options(exe: str) -> set[str]:
    """`--help-all` を実際に読み、利用可能な長オプション名を集める。

    Inkscape は 1.0 → 1.1 → 1.2 でオプションが入れ替わっている
    （例: --pdf-page は 1.2 で廃止され --pages に統合）。
    バージョン番号で分岐すると将来また壊れるので、実物に問い合わせる。
    """
    if exe in _inkscape_opts_cache:
        return _inkscape_opts_cache[exe]

    text = ""
    for flag in ("--help-all", "--help"):
        try:
            res = subprocess.run([exe, flag], capture_output=True, text=True,
                                 timeout=60, creationflags=_NO_WINDOW)
            text += (res.stdout or "") + (res.stderr or "")
        except Exception:
            pass

    opts = set(re.findall(r"--[a-zA-Z0-9][a-zA-Z0-9-]*", text))
    _inkscape_opts_cache[exe] = opts
    return opts


def convert_with_inkscape(
    src: Path,
    outdir: Path,
    *,
    text_as_path: bool = True,
    all_pages: bool = True,
    is_pdf: bool = True,
    inkscape: str | None = None,
    log=lambda m: None,
) -> list[Path]:
    exe = inkscape or find_inkscape()
    if not exe:
        raise RuntimeError("Inkscape が見つかりません。")

    opts = inkscape_options(exe)

    # ページ指定オプション名はバージョンで異なる。PDF系のときだけ使う
    page_opt: str | None = None
    if is_pdf:
        if "--pdf-page" in opts:
            page_opt = "--pdf-page"
        elif "--pages" in opts:
            page_opt = "--pages"

    pages = [1]
    if is_pdf and all_pages and page_opt and pymupdf is not None:
        try:
            with pymupdf.open(src) as doc:
                pages = list(range(1, doc.page_count + 1))
        except Exception:
            pass

    outputs: list[Path] = []
    multi = len(pages) > 1
    for p in pages:
        stem = f"{src.stem}_artboard{p}" if multi else src.stem
        dest = outdir / f"{stem}.svg"
        cmd = [exe, str(src), "--export-type=svg",
               f"--export-filename={dest}"]
        if "--export-plain-svg" in opts:
            cmd.append("--export-plain-svg")
        if page_opt:
            cmd.append(f"{page_opt}={p}")
        if text_as_path and "--export-text-to-path" in opts:
            cmd.append("--export-text-to-path")
        elif not text_as_path and is_pdf and "--pdf-poppler" in opts:
            cmd.append("--pdf-poppler")

        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                             creationflags=_NO_WINDOW)
        if not dest.exists():
            detail = (res.stderr or res.stdout or "").strip()[:300]
            raise RuntimeError(
                f"Inkscape 失敗 (code={res.returncode}): {detail}\n"
                f"    コマンド: {' '.join(cmd)}")
        outputs.append(dest)
    return outputs


# ==========================================================================
# 変換オーケストレーション
# ==========================================================================
@dataclass
class Options:
    outdir: Path
    engine: str = "auto"            # 'auto' | 'pymupdf' | 'inkscape'
    text_as_path: bool = True
    all_pages: bool = True
    scale: float = 1.0
    overwrite: bool = True


@dataclass
class Result:
    src: Path
    ok: bool
    engine: str = ""
    outputs: list[Path] = field(default_factory=list)
    message: str = ""


def convert_one(src: Path, opt: Options, log=print) -> Result:
    opt.outdir.mkdir(parents=True, exist_ok=True)
    info = inspect_input(src)

    if info.note:
        log(f"  診断: {info.note}")
    if info.preview_only:
        return Result(src, False, message="ベクターデータなし（PDF互換OFFの可能性）")

    is_ps = info.kind == "postscript"

    order: list[str]
    if opt.engine in ("pymupdf", "inkscape", "ghostscript"):
        order = [opt.engine]
        # PyMuPDF は PostScript を読めないので自動で前処理を挟む
        if opt.engine == "pymupdf" and is_ps:
            order = ["ghostscript"]
    elif is_ps:
        order = ["ghostscript", "inkscape"]
    else:
        order = ["pymupdf", "inkscape"]

    last_err = ""
    for eng in order:
        try:
            if eng == "pymupdf":
                outs = convert_with_pymupdf(
                    src, opt.outdir,
                    text_as_path=opt.text_as_path,
                    all_pages=opt.all_pages,
                    scale=opt.scale,
                )
            elif eng == "ghostscript":
                outs = convert_with_ghostscript(
                    src, opt.outdir,
                    text_as_path=opt.text_as_path,
                    all_pages=opt.all_pages,
                    scale=opt.scale,
                )
            else:
                outs = convert_with_inkscape(
                    src, opt.outdir,
                    text_as_path=opt.text_as_path,
                    all_pages=opt.all_pages,
                    is_pdf=not is_ps,
                    log=log,
                )

            # 中身が空でないか検証
            total = sum(count_drawables(p.read_text(encoding="utf-8")) for p in outs)
            if total == 0:
                last_err = "生成SVGに描画要素がありません"
                for p in outs:
                    p.unlink(missing_ok=True)
                continue

            return Result(src, True, eng, outs,
                          f"{len(outs)}ファイル / 描画要素 {total}")
        except Exception as e:
            last_err = str(e)
            log(f"  {eng} で失敗: {e}")

    return Result(src, False, message=last_err or "変換できませんでした")


def convert_batch(files: list[Path], opt: Options, log=print) -> list[Result]:
    results = []
    for i, f in enumerate(files, 1):
        log(f"[{i}/{len(files)}] {f.name}")
        try:
            r = convert_one(f, opt, log=log)
        except Exception as e:
            log(traceback.format_exc(limit=3))
            r = Result(f, False, message=str(e))
        log(("  OK: " + r.message + f" ({r.engine})") if r.ok
            else ("  NG: " + r.message))
        results.append(r)
    return results


# ==========================================================================
# GUI
# ==========================================================================
def run_gui() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter.scrolledtext import ScrolledText

    class App(ttk.Frame):
        def __init__(self, master: tk.Tk):
            super().__init__(master, padding=10)
            self.pack(fill="both", expand=True)
            self.files: list[Path] = []
            self.log_q: queue.Queue[str | None] = queue.Queue()
            self.worker: threading.Thread | None = None

            self._build()
            self._poll_log()
            self._check_env()

        # ---------------- レイアウト ----------------
        def _build(self) -> None:
            # 入力ファイル
            box = ttk.LabelFrame(self, text="入力ファイル", padding=8)
            box.pack(fill="both", expand=True)
            self.listbox = tk.Listbox(box, height=7, selectmode="extended",
                                      activestyle="none")
            self.listbox.pack(side="left", fill="both", expand=True)
            sb = ttk.Scrollbar(box, orient="vertical",
                               command=self.listbox.yview)
            sb.pack(side="left", fill="y")
            self.listbox.config(yscrollcommand=sb.set)

            btns = ttk.Frame(box)
            btns.pack(side="left", fill="y", padx=(8, 0))
            ttk.Button(btns, text="ファイル追加", width=14,
                       command=self.add_files).pack(pady=2)
            ttk.Button(btns, text="フォルダ追加", width=14,
                       command=self.add_folder).pack(pady=2)
            ttk.Button(btns, text="選択を削除", width=14,
                       command=self.remove_selected).pack(pady=2)
            ttk.Button(btns, text="すべて消去", width=14,
                       command=self.clear_files).pack(pady=2)

            # 出力先
            out = ttk.LabelFrame(self, text="出力先", padding=8)
            out.pack(fill="x", pady=(8, 0))
            self.var_out = tk.StringVar(value=str(Path.home() / "svg_out"))
            ttk.Entry(out, textvariable=self.var_out).pack(
                side="left", fill="x", expand=True)
            ttk.Button(out, text="参照...", command=self.pick_outdir).pack(
                side="left", padx=(6, 0))

            # オプション
            op = ttk.LabelFrame(self, text="オプション", padding=8)
            op.pack(fill="x", pady=(8, 0))

            r1 = ttk.Frame(op)
            r1.pack(fill="x")
            ttk.Label(r1, text="エンジン:").pack(side="left")
            self.var_engine = tk.StringVar(value="auto")
            ttk.Combobox(r1, textvariable=self.var_engine, width=13,
                         state="readonly",
                         values=["auto", "pymupdf", "ghostscript",
                                 "inkscape"]).pack(
                side="left", padx=(4, 16))
            ttk.Label(r1, text="倍率:").pack(side="left")
            self.var_scale = tk.StringVar(value="1.0")
            ttk.Spinbox(r1, textvariable=self.var_scale, width=6,
                        from_=0.1, to=10.0, increment=0.1).pack(
                side="left", padx=(4, 0))

            r2 = ttk.Frame(op)
            r2.pack(fill="x", pady=(6, 0))
            self.var_textpath = tk.BooleanVar(value=True)
            ttk.Checkbutton(
                r2, text="テキストをパス化（フォント環境に依存せず崩れない）",
                variable=self.var_textpath).pack(anchor="w")
            self.var_allpages = tk.BooleanVar(value=True)
            ttk.Checkbutton(
                r2, text="全アートボードを個別SVGとして出力",
                variable=self.var_allpages).pack(anchor="w")

            # 実行
            run = ttk.Frame(self)
            run.pack(fill="x", pady=(10, 0))
            self.btn_run = ttk.Button(run, text="変換を実行",
                                      command=self.start)
            self.btn_run.pack(side="left")
            self.bar = ttk.Progressbar(run, mode="determinate")
            self.bar.pack(side="left", fill="x", expand=True, padx=(10, 0))

            # ログ
            lg = ttk.LabelFrame(self, text="ログ", padding=6)
            lg.pack(fill="both", expand=True, pady=(8, 0))
            self.log = ScrolledText(lg, height=10, wrap="word",
                                    state="disabled", font=("Consolas", 9))
            self.log.pack(fill="both", expand=True)

        # ---------------- ユーティリティ ----------------
        def write(self, msg: str) -> None:
            self.log_q.put(msg)

        def _poll_log(self) -> None:
            try:
                while True:
                    msg = self.log_q.get_nowait()
                    if msg is None:
                        self.btn_run.config(state="normal")
                        self.bar.config(value=0)
                        continue
                    self.log.config(state="normal")
                    self.log.insert("end", msg + "\n")
                    self.log.see("end")
                    self.log.config(state="disabled")
            except queue.Empty:
                pass
            self.after(120, self._poll_log)

        def _check_env(self) -> None:
            if pymupdf is None:
                self.write("[警告] PyMuPDF 未導入: pip install pymupdf")
            else:
                self.write(f"[OK] PyMuPDF {pymupdf.__version__}")
            gs = find_ghostscript()
            self.write(f"[OK] Ghostscript: {gs}" if gs
                       else "[情報] Ghostscript 未検出（EPS形式の .ai に必要）")
            exe = find_inkscape()
            self.write(f"[OK] Inkscape: {exe}" if exe
                       else "[情報] Inkscape 未検出")

        def _refresh(self) -> None:
            self.listbox.delete(0, "end")
            for f in self.files:
                self.listbox.insert("end", str(f))

        # ---------------- イベント ----------------
        def add_files(self) -> None:
            paths = filedialog.askopenfilenames(
                title="Illustrator ファイルを選択",
                filetypes=[("Illustrator / PDF / EPS",
                            "*.ai *.pdf *.eps *.ps"),
                           ("すべて", "*.*")])
            for p in paths:
                pp = Path(p)
                if pp not in self.files:
                    self.files.append(pp)
            self._refresh()

        def add_folder(self) -> None:
            d = filedialog.askdirectory(title="フォルダを選択")
            if not d:
                return
            for pp in sorted(Path(d).rglob("*")):
                if pp.suffix.lower() in SUPPORTED_SUFFIXES \
                        and pp not in self.files:
                    self.files.append(pp)
            self._refresh()

        def remove_selected(self) -> None:
            for i in reversed(self.listbox.curselection()):
                del self.files[i]
            self._refresh()

        def clear_files(self) -> None:
            self.files.clear()
            self._refresh()

        def pick_outdir(self) -> None:
            d = filedialog.askdirectory(title="出力先フォルダ")
            if d:
                self.var_out.set(d)

        def start(self) -> None:
            if not self.files:
                messagebox.showwarning("確認", "入力ファイルを追加してください。")
                return
            try:
                scale = float(self.var_scale.get())
            except ValueError:
                messagebox.showerror("エラー", "倍率が数値ではありません。")
                return

            opt = Options(
                outdir=Path(self.var_out.get()).expanduser(),
                engine=self.var_engine.get(),
                text_as_path=self.var_textpath.get(),
                all_pages=self.var_allpages.get(),
                scale=scale,
            )
            self.btn_run.config(state="disabled")
            self.bar.config(maximum=len(self.files), value=0)
            files = list(self.files)

            def job() -> None:
                done = 0

                def log(m: str) -> None:
                    self.write(m)

                for f in files:
                    log(f"--- {f.name}")
                    try:
                        r = convert_one(f, opt, log=log)
                        log(f"  {'OK' if r.ok else 'NG'}: "
                            f"{r.message}"
                            f"{' [' + r.engine + ']' if r.engine else ''}")
                        for o in r.outputs:
                            log(f"    → {o}")
                    except Exception as e:
                        log(f"  NG: {e}")
                    done += 1
                    self.bar.config(value=done)
                log(f"完了: {opt.outdir}")
                self.log_q.put(None)

            self.worker = threading.Thread(target=job, daemon=True)
            self.worker.start()

    root = tk.Tk()
    root.title("AI → SVG コンバータ")
    root.geometry("760x700")
    root.minsize(640, 560)
    App(root)
    root.mainloop()


# ==========================================================================
# CLI
# ==========================================================================
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Illustrator (.ai) を SVG に変換")
    ap.add_argument("inputs", nargs="*", help="入力ファイル / フォルダ")
    ap.add_argument("-o", "--outdir", default="./svg_out", help="出力先")
    ap.add_argument("--engine", default="auto",
                    choices=["auto", "pymupdf", "ghostscript", "inkscape"])
    ap.add_argument("--keep-text", action="store_true",
                    help="テキストをパス化せず維持する")
    ap.add_argument("--first-page-only", action="store_true",
                    help="1枚目のアートボードのみ")
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--cli", action="store_true", help="GUIを起動しない")
    args = ap.parse_args(argv)

    if not args.inputs and not args.cli:
        run_gui()
        return 0

    files: list[Path] = []
    for raw in args.inputs:
        p = Path(raw).expanduser()
        if p.is_dir():
            files += [q for q in sorted(p.rglob("*"))
                      if q.suffix.lower() in SUPPORTED_SUFFIXES]
        elif p.exists():
            files.append(p)
        else:
            print(f"見つかりません: {p}", file=sys.stderr)

    if not files:
        print("入力ファイルがありません。", file=sys.stderr)
        return 1

    opt = Options(
        outdir=Path(args.outdir).expanduser(),
        engine=args.engine,
        text_as_path=not args.keep_text,
        all_pages=not args.first_page_only,
        scale=args.scale,
    )
    results = convert_batch(files, opt)
    ng = [r for r in results if not r.ok]
    print(f"\n成功 {len(results) - len(ng)} / {len(results)}  → {opt.outdir}")
    return 1 if ng else 0


if __name__ == "__main__":
    sys.exit(main())
