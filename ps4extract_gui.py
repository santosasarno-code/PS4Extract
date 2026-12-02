#!/usr/bin/env python3
"""PS4Extract - extracts PlayStation 4 FAKE (FPKG) packages to a game folder (shadPS4 layout).

Native engine (see ps4pkg.py): no temp files, multi-core, optional base + update merge.
Requires Python 3.8+ and:  python -m pip install cryptography
Run:  python ps4extract_gui.py   (or double-click PS4Extract.bat)
"""
import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    import ps4pkg
    HAVE_ENGINE, ENGINE_ERR = True, ""
except Exception as _e:  # cryptography missing
    ps4pkg, HAVE_ENGINE, ENGINE_ERR = None, False, str(_e)

APP_NAME = "PS4Extract v1"
AUTO_THREADS = max(1, min(4, os.cpu_count() or 1))
CONFIG = Path.home() / ".ps4extract_gui.json"

PALETTES = {
    "light": dict(bg="#f3f3f3", fg="#1f1f1f", field="#ffffff", btn="#e6e6e6", btn_active="#d6d6d6",
                  border="#b5b5b5", accent="#0f6cbd", ok="#1a7f37", bad="#c01c28", muted="#666666",
                  info="#0f6cbd", logbg="#ffffff", logfg="#1f1f1f", trough="#dcdcdc"),
    "dark": dict(bg="#1e1e1e", fg="#e6e6e6", field="#2b2b2b", btn="#3a3a3a", btn_active="#4a4a4a",
                 border="#555555", accent="#4aa3ff", ok="#4cc38a", bad="#ff6b6b", muted="#9a9a9a",
                 info="#6cb6ff", logbg="#161616", logfg="#d4d4d4", trough="#2f2f2f"),
}


def fmt_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024


def fmt_time(sec):
    sec = int(sec)
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def load_config():
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(cfg):
    try:
        CONFIG.write_text(json.dumps(cfg), encoding="utf-8")
    except Exception:
        pass


def system_theme():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return "light" if winreg.QueryValueEx(k, "AppsUseLightTheme")[0] else "dark"
    except Exception:
        return "light"


def main():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    if not HAVE_ENGINE:
        root.withdraw()
        messagebox.showerror(APP_NAME, "The 'cryptography' library is missing:\n" + ENGINE_ERR +
                             "\n\nInstall it with:\n    python -m pip install cryptography\nthen start the app again.")
        return
    root.title(f"{APP_NAME} - PS4 fake PKG extractor")
    root.geometry("820x720")
    root.minsize(720, 660)
    cfg = load_config()

    v_files, v_update, v_out = tk.StringVar(), tk.StringVar(), tk.StringVar()
    v_sub = tk.BooleanVar(value=True)
    v_mode = tk.StringVar(value="both")
    v_verify = tk.BooleanVar(value=False)
    v_sizes = tk.StringVar(value="No file selected.")
    v_space = tk.StringVar(value="Choose an output folder to see the free space.")
    v_timer = tk.StringVar(value="Time: 00:00:00")
    v_stage = tk.StringVar(value="Ready.")
    v_fpct, v_tpct, v_detail = tk.StringVar(value="0%"), tk.StringVar(value="0%"), tk.StringVar(value="")
    v_theme_btn = tk.StringVar(value="Dark mode")
    state = {"extractors": [], "cancel": False, "busy": False, "t0": 0.0, "items": [], "theme": "light",
             "use_sub": True}

    frm = ttk.Frame(root, padding=12)
    frm.pack(fill="both", expand=True)
    frm.columnconfigure(0, weight=1)

    def row(r, label, var, btn_text, cmd):
        ttk.Label(frm, text=label).grid(row=r, column=0, columnspan=3, sticky="w", pady=(8, 0))
        ttk.Entry(frm, textvariable=var).grid(row=r + 1, column=0, sticky="ew")
        ttk.Button(frm, text=btn_text, command=cmd, width=10).grid(row=r + 1, column=1, padx=(6, 0))
        ttk.Button(frm, text="Clear", width=7, command=lambda: var.set("")).grid(row=r + 1, column=2, padx=(4, 0))

    def file_list():
        return [x.strip().strip('"') for x in v_files.get().split("|") if x.strip()]

    def get_free(path):
        p = Path(path)
        while not p.exists():
            if p == p.parent:
                return None
            p = p.parent
        try:
            return shutil.disk_usage(str(p)).free, p
        except OSError:
            return None

    info_cache = {}

    def info_of(path):
        try:
            key = (path, os.path.getmtime(path))
        except OSError:
            return dict(err="file not found")
        if key not in info_cache:
            info_cache[key] = ps4pkg.quick_info(path)
        return info_cache[key]

    def need_for(mode):
        if mode == "meta":
            return 0
        total = 0
        for path, raw in state["items"]:
            est = info_of(path).get("est")
            total += est if est else raw
        upd = v_update.get().strip().strip('"')
        if upd and Path(upd).exists():
            est = info_of(upd).get("est")
            total += est if est else Path(upd).stat().st_size
        return total

    def update_space(*_):
        out = v_out.get().strip().strip('"')
        if not out:
            v_space.set("Choose an output folder to see the free space.")
            lbl_space.configure(style="Muted.TLabel")
            return True, ""
        info = get_free(out)
        if not info:
            v_space.set("Free space: cannot be read (drive not found).")
            lbl_space.configure(style="Bad.TLabel")
            return True, ""
        free, anchor = info
        txt = f"Free space on output drive ({anchor.anchor or anchor}): {fmt_size(free)}"
        ok, msg = True, ""
        if state["items"]:
            need = need_for(v_mode.get())
            ok = need <= free
            txt += f"  |  estimated needed: {fmt_size(need)}" if need else "  |  estimated needed: small (metadata only)"
            txt += "   OK" if ok else "   WARNING: NOT ENOUGH SPACE!"
            txt += "\n(estimate = uncompressed size of the game files read from the package; no temp folder is used)"
            if not ok:
                msg = f"Estimated need {fmt_size(need)} exceeds the free space {fmt_size(free)} (short by {fmt_size(need - free)})."
        v_space.set(txt)
        lbl_space.configure(style="Ok.TLabel" if ok else "Bad.TLabel")
        return ok, msg

    def describe(path, sz):
        p = Path(path)
        i = info_of(path)
        if i.get("err") and not i.get("kind"):
            return f"{p.name}  -  {fmt_size(sz)}  -  {i['err']}"
        s = f"{p.name}  -  {fmt_size(sz)}  -  {i['kind']} {i['title_id']}  [{i.get('region', '?')}]"
        if i.get("title"):
            s += f' "{i["title"]}"'
        if i.get("ver"):
            s += f" v{i['ver']}"
        if i.get("est"):
            s += f"  (unpacks to ~{fmt_size(i['est'])})"
        elif i.get("err"):
            s += "  (cannot read: " + ("retail/PSN package?" if "RETAIL" in i["err"] else i["err"][:60]) + ")"
        return s

    def refresh_sizes(*_):
        files = file_list()
        state["items"] = []
        if not files:
            v_sizes.set("No file selected.")
            update_space()
            return
        lines, total, missing = [], 0, 0
        for f in files:
            try:
                sz = os.path.getsize(f)
                total += sz
                state["items"].append((f, sz))
                lines.append(describe(f, sz))
            except OSError:
                missing += 1
                lines.append(f"{Path(f).name}  -  (not found)")
        shown = lines[:6] + ([f"... +{len(lines) - 6} more"] if len(lines) > 6 else [])
        v_sizes.set(f"{len(files)} file(s) - total {fmt_size(total)}" + (f" ({missing} not found)" if missing else "")
                    + "\n" + "\n".join(shown))
        update_space()

    def match_problem():
        """Message if base and update differ in region / title, else ''."""
        u = v_update.get().strip().strip('"')
        files = file_list()
        if not u or len(files) != 1 or not Path(u).exists() or not Path(files[0]).exists():
            return ""
        b, i = info_of(files[0]), info_of(u)
        if not b.get("region_code") or not i.get("region_code"):
            return ""
        if b["region_code"] != i["region_code"]:
            return f"REGION MISMATCH: base = {b['region']} ({b['content_id']}), update = {i['region']} ({i['content_id']})"
        if b["title_id"] != i["title_id"]:
            return f"TITLE MISMATCH: base = {b['title_id']}, update = {i['title_id']}"
        return ""

    def refresh_update(*_):
        u = v_update.get().strip().strip('"')
        if u and Path(u).exists():
            txt = describe(u, os.path.getsize(u))
            prob = match_problem()
            if prob:
                txt += "\n" + prob
            elif len(file_list()) == 1 and info_of(u).get("region_code"):
                txt += "\nRegion / title match the base game: OK"
            v_usize.set(txt)
            lbl_usize.configure(style="Bad.TLabel" if prob else "Info.TLabel")
        else:
            v_usize.set("")
        update_space()

    v_usize = tk.StringVar(value="")
    v_files.trace_add("write", refresh_sizes)
    v_files.trace_add("write", refresh_update)
    v_update.trace_add("write", refresh_update)
    for _v in (v_out, v_mode):
        _v.trace_add("write", update_space)

    def pick_files():
        r = filedialog.askopenfilenames(title="Select PS4 package(s)", filetypes=[("PS4 package", "*.pkg"), ("All files", "*.*")])
        if r:
            v_files.set("|".join(r))

    def pick_update():
        r = filedialog.askopenfilename(title="Select the UPDATE package (.pkg)", filetypes=[("PS4 package", "*.pkg"), ("All files", "*.*")])
        if r:
            v_update.set(r)

    def pick_out():
        d = filedialog.askdirectory(title="Select output folder", initialdir=v_out.get() or None)
        if d:
            v_out.set(d)

    # ---------------------------------------------------------------- layout
    row(0, "PS4 package (.pkg) - multiple files allowed:", v_files, "Browse...", pick_files)
    lbl_sizes = ttk.Label(frm, textvariable=v_sizes, style="Info.TLabel", justify="left")
    lbl_sizes.grid(row=2, column=0, columnspan=3, sticky="w", pady=(2, 0))
    row(3, "Update package (optional): output = base game with the update files laid over it:", v_update, "Browse...", pick_update)
    lbl_usize = ttk.Label(frm, textvariable=v_usize, style="Info.TLabel", justify="left")
    lbl_usize.grid(row=5, column=0, columnspan=3, sticky="w")
    row(6, "Output folder:", v_out, "Browse...", pick_out)
    ttk.Checkbutton(frm, text="Create a subfolder named after the Title ID (like shadPS4: CUSAxxxxx; updates alone: CUSAxxxxx-patch)",
                    variable=v_sub).grid(row=8, column=0, columnspan=3, sticky="w", pady=(4, 0))
    lbl_space = ttk.Label(frm, textvariable=v_space, style="Muted.TLabel", justify="left")
    lbl_space.grid(row=9, column=0, columnspan=3, sticky="w", pady=(2, 0))

    gb = ttk.LabelFrame(frm, text="Extraction options", padding=8)
    gb.grid(row=10, column=0, columnspan=3, sticky="ew", pady=(8, 0))
    for i, (txt, val) in enumerate([("Game files + sce_sys metadata", "both"), ("Game files only", "game"),
                                    ("sce_sys metadata only", "meta")]):
        ttk.Radiobutton(gb, text=txt, value=val, variable=v_mode).grid(row=0, column=i, padx=14, sticky="w")
    ttk.Checkbutton(gb, text="Verify after extraction: output vs file table (every compressed block is always checked by zlib)",
                    variable=v_verify).grid(row=1, column=0, columnspan=3, padx=14, sticky="w", pady=(6, 0))

    btns = ttk.Frame(frm)
    btns.grid(row=11, column=0, columnspan=3, sticky="ew", pady=(12, 4))
    b_start = ttk.Button(btns, text="Start extraction")
    b_cancel = ttk.Button(btns, text="Cancel", state="disabled")
    b_reset = ttk.Button(btns, text="Reset")
    b_open = ttk.Button(btns, text="Open output folder")
    for b in (b_start, b_cancel, b_reset, b_open):
        b.pack(side="left", padx=(0, 6))
    ttk.Label(btns, textvariable=v_timer, style="Bold.TLabel").pack(side="right")
    b_theme = ttk.Button(btns, textvariable=v_theme_btn, width=11)
    b_theme.pack(side="right", padx=(0, 14))

    pf = ttk.LabelFrame(frm, text="Progress", padding=8)
    pf.grid(row=12, column=0, columnspan=3, sticky="ew")
    pf.columnconfigure(1, weight=1)
    ttk.Label(pf, textvariable=v_stage).grid(row=0, column=0, columnspan=3, sticky="w")
    ttk.Label(pf, text="File").grid(row=1, column=0, sticky="w", pady=(6, 0))
    bar_f = ttk.Progressbar(pf, mode="determinate", maximum=100)
    bar_f.grid(row=1, column=1, sticky="ew", padx=8, pady=(6, 0))
    ttk.Label(pf, textvariable=v_fpct, width=6).grid(row=1, column=2, pady=(6, 0))
    ttk.Label(pf, text="Total").grid(row=2, column=0, sticky="w", pady=(6, 0))
    bar_t = ttk.Progressbar(pf, mode="determinate", maximum=100)
    bar_t.grid(row=2, column=1, sticky="ew", padx=8, pady=(6, 0))
    ttk.Label(pf, textvariable=v_tpct, width=6).grid(row=2, column=2, pady=(6, 0))
    ttk.Label(pf, textvariable=v_detail, style="Muted.TLabel").grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))

    logf = ttk.Frame(frm)
    logf.grid(row=13, column=0, columnspan=3, sticky="nsew", pady=(8, 0))
    logf.columnconfigure(0, weight=1)
    logf.rowconfigure(0, weight=1)
    frm.rowconfigure(13, weight=1)
    logbox = tk.Text(logf, height=8, font=("Consolas", 9), state="disabled", wrap="word",
                     relief="flat", highlightthickness=1, borderwidth=0)
    logbox.grid(row=0, column=0, sticky="nsew")
    sb = ttk.Scrollbar(logf, orient="vertical", command=logbox.yview)
    sb.grid(row=0, column=1, sticky="ns")
    logbox.configure(yscrollcommand=sb.set)

    # ---------------------------------------------------------------- theme
    def apply_theme(mode):
        c = PALETTES[mode]
        state["theme"] = mode
        st = ttk.Style(root)
        st.theme_use("clam")
        root.configure(bg=c["bg"])
        st.configure(".", background=c["bg"], foreground=c["fg"], fieldbackground=c["field"],
                     bordercolor=c["border"], lightcolor=c["bg"], darkcolor=c["bg"], troughcolor=c["trough"],
                     focuscolor=c["bg"], insertcolor=c["fg"], selectbackground=c["accent"], selectforeground="#ffffff")
        st.configure("TButton", background=c["btn"], foreground=c["fg"], bordercolor=c["border"],
                     lightcolor=c["btn"], darkcolor=c["btn"], padding=(8, 4))
        st.map("TButton", background=[("disabled", c["bg"]), ("pressed", c["btn_active"]), ("active", c["btn_active"])],
               foreground=[("disabled", c["muted"])])
        st.configure("TEntry", fieldbackground=c["field"], foreground=c["fg"], insertcolor=c["fg"],
                     bordercolor=c["border"], lightcolor=c["field"], darkcolor=c["field"])
        for w in ("TCheckbutton", "TRadiobutton"):
            st.configure(w, background=c["bg"], foreground=c["fg"], indicatorbackground=c["field"],
                         indicatorforeground=c["fg"])
            st.map(w, background=[("active", c["bg"])], foreground=[("disabled", c["muted"])],
                   indicatorcolor=[("selected", c["accent"]), ("!selected", c["field"])])
        st.configure("TLabelframe", background=c["bg"], bordercolor=c["border"], lightcolor=c["bg"], darkcolor=c["bg"])
        st.configure("TLabelframe.Label", background=c["bg"], foreground=c["fg"])
        st.configure("Horizontal.TProgressbar", background=c["accent"], troughcolor=c["trough"],
                     bordercolor=c["border"], lightcolor=c["accent"], darkcolor=c["accent"])
        st.configure("TScrollbar", background=c["btn"], troughcolor=c["trough"], bordercolor=c["border"],
                     arrowcolor=c["fg"], lightcolor=c["btn"], darkcolor=c["btn"])
        st.map("TScrollbar", background=[("active", c["btn_active"])])
        st.configure("Muted.TLabel", foreground=c["muted"])
        st.configure("Info.TLabel", foreground=c["info"])
        st.configure("Ok.TLabel", foreground=c["ok"])
        st.configure("Bad.TLabel", foreground=c["bad"])
        st.configure("Bold.TLabel", font=("Segoe UI", 10, "bold"))
        logbox.configure(bg=c["logbg"], fg=c["logfg"], insertbackground=c["fg"], highlightbackground=c["border"],
                         highlightcolor=c["accent"], selectbackground=c["accent"], selectforeground="#ffffff")
        v_theme_btn.set("Light mode" if mode == "dark" else "Dark mode")

    def toggle_theme():
        new = "dark" if state["theme"] == "light" else "light"
        apply_theme(new)
        cfg["theme"] = new
        save_config(cfg)

    b_theme.configure(command=toggle_theme)

    # ---------------------------------------------------------------- runtime
    def log(msg):
        def _w():
            logbox.configure(state="normal")
            logbox.insert("end", msg + "\n")
            logbox.see("end")
            logbox.configure(state="disabled")
        root.after(0, _w)

    def set_bars(ff, tf, detail=None):
        def _w():
            bar_f["value"] = ff * 100
            bar_t["value"] = tf * 100
            v_fpct.set(f"{ff * 100:.0f}%")
            v_tpct.set(f"{tf * 100:.0f}%")
            if detail is not None:
                v_detail.set(detail)
        root.after(0, _w)

    def tick():
        if state["busy"]:
            v_timer.set("Time: " + fmt_time(time.time() - state["t0"]))
            root.after(200, tick)

    def set_busy(b):
        state["busy"] = b
        b_start.configure(state="disabled" if b else "normal")
        b_reset.configure(state="disabled" if b else "normal")
        b_cancel.configure(state="normal" if b else "disabled")
        if b:
            state["t0"] = time.time()
            tick()
        else:
            v_timer.set("Time: " + fmt_time(time.time() - state["t0"]) + " (done)")

    def worker(files, out_root, mode, verify, update=""):
        n = len(files)
        use_sub = state["use_sub"]
        fracs, started, finished = [0.0] * n, [False] * n, [False] * n
        lock = threading.Lock()
        state["extractors"] = []
        state["cancel"] = False

        def push(detail=""):
            with lock:
                total = sum(fracs) / n
                active = [fracs[i] for i in range(n) if started[i] and not finished[i]]
                ffrac = sum(active) / len(active) if active else 1.0
            set_bars(ffrac, total, detail)

        def run_one(idx):
            f = files[idx]
            if state["cancel"]:
                return False
            prefix = f"[{idx + 1}/{n}] " if n > 1 else ""
            lg = (lambda m: log(prefix + m)) if n > 1 else log
            started[idx] = True
            log(f"\n=== [{idx + 1}/{n}] {f}  [{mode}] ===")
            t_file = time.time()

            def on_progress(frac, detail=""):
                fracs[idx] = frac
                push(detail)

            def on_stage(sg):
                root.after(0, lambda: v_stage.set(f"[{idx + 1}/{n}] {sg}"))

            root.after(0, lambda: v_stage.set(f"[{idx + 1}/{n}] {Path(f).name}"))
            ex = ps4pkg.Ps4Extractor(lg, stage=on_stage, progress=on_progress, threads=AUTO_THREADS, verify=verify)
            state["extractors"].append(ex)
            try:
                pk = ps4pkg.Pkg(f)
                folder = Path(out_root) / (pk.folder_name() if use_sub else "")
                if update:
                    log(f"Update file: {update}")
                ex.extract(f, folder, mode, update=update or None)
                lg(f"[OK] ({fmt_time(time.time() - t_file)})  ->  {folder}")
                return True
            except ps4pkg.Cancelled:
                lg("[CANCELLED]")
                return False
            except Exception as e:
                lg(f"[FAILED] {e}")
                return False
            finally:
                fracs[idx] = 1.0
                finished[idx] = True
                push("")

        try:
            with ThreadPoolExecutor(1) as pool:
                ok = sum(1 for r in pool.map(run_one, range(n)) if r)
            msg = "Cancelled." if state["cancel"] else f"Done: {ok}/{n} succeeded."
            root.after(0, lambda: v_stage.set(msg))
            log(f"\n=== {msg} Time {fmt_time(time.time() - state['t0'])} ===")
        finally:
            root.after(0, lambda: set_busy(False))

    def start():
        files = file_list()
        if not files:
            return messagebox.showwarning(APP_NAME, "Select a PS4 package first.")
        for f in files:
            if not Path(f).exists():
                return messagebox.showwarning(APP_NAME, f"File not found:\n{f}")
        if not v_out.get().strip():
            return messagebox.showwarning(APP_NAME, "Choose an output folder.")
        if len(files) > 1 and not v_sub.get():
            return messagebox.showwarning(APP_NAME, "Several packages would be extracted into the SAME folder and "
                                                    "get mixed. Tick 'Create a subfolder named after the Title ID' "
                                                    "or select one package at a time.")
        upd = v_update.get().strip().strip('"')
        if upd:
            if not Path(upd).exists():
                return messagebox.showwarning(APP_NAME, f"Update file not found:\n{upd}")
            if len(files) != 1:
                return messagebox.showwarning(APP_NAME, "An update can only be merged with exactly ONE base package. "
                                                        "Select a single base file, or clear the update field.")
            if Path(files[0]).resolve() == Path(upd).resolve():
                return messagebox.showwarning(APP_NAME, "Base and update are the same file.")
        if upd and match_problem():
            return messagebox.showerror(APP_NAME, match_problem() + "\n\nBase game and update must be from the same "
                                                  "region (and the same title). Select a matching update.")
        ok_space, msg_space = update_space()
        if not ok_space and not messagebox.askyesno(
                "Disk space may be insufficient", msg_space + "\n\nContinue anyway?", icon="warning"):
            return
        logbox.configure(state="normal")
        logbox.delete("1.0", "end")
        logbox.configure(state="disabled")
        set_bars(0, 0, "")
        state["use_sub"] = v_sub.get()
        set_busy(True)
        threading.Thread(target=worker, daemon=True, args=(
            files, v_out.get().strip().strip('"'), v_mode.get(), v_verify.get(), upd)).start()

    def cancel():
        state["cancel"] = True
        for ex in list(state["extractors"]):
            ex.cancel()

    def reset():
        if state["busy"]:
            return
        v_files.set("")
        v_update.set("")
        v_out.set("")
        v_timer.set("Time: 00:00:00")
        v_stage.set("Ready.")
        set_bars(0, 0, "")
        logbox.configure(state="normal")
        logbox.delete("1.0", "end")
        logbox.configure(state="disabled")

    def open_out():
        p = v_out.get().strip().strip('"')
        if not p or not Path(p).exists():
            return messagebox.showinfo(APP_NAME, "The output folder does not exist yet.")
        if os.name == "nt":
            os.startfile(p)  # noqa
        else:
            subprocess.Popen(["xdg-open", p])

    def on_close():
        cancel()
        root.destroy()

    b_start.configure(command=start)
    b_cancel.configure(command=cancel)
    b_reset.configure(command=reset)
    b_open.configure(command=open_out)
    root.protocol("WM_DELETE_WINDOW", on_close)
    apply_theme(cfg.get("theme") if cfg.get("theme") in PALETTES else system_theme())
    update_space()
    root.mainloop()


if __name__ == "__main__":
    main()
