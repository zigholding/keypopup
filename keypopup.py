#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
keypopup — 全局键盘监听 + 悬浮选择弹窗（X11）

在任意应用中输入触发串（默认 [[），弹出悬浮列表：
  关键字过滤 · ↑↓ 选择 · Enter/单击/双击 确认 · Esc 取消
确认后自动退格删除已输入的触发串，并把所选文本粘贴到原光标处（支持中文）。

条目来源：
  1. YAML 配置 items（字符串或 {label, insert}）
  2. watch 目录：watchdog 监听文件变化，正则匹配文件名，变化后自动刷新

依赖：pynput PyYAML watchdog python-xlib tkinter（本机 python3.10 已具备）
光标定位（可选，position: caret）：/usr/bin/python3 + gi/pyatspi，
  终端/GTK 应用可精确跟随文本光标；其他应用（Electron 等）回退到鼠标位置。

用法：python3 keypopup.py [--config /path/to/config.yaml]
退出：Ctrl+C（前台运行时）
"""

import argparse
import json
import os
import queue
import re
import select
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

import yaml
from pynput import keyboard, mouse
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
WINDOWS = sys.platform == "win32"
if WINDOWS:
    import ctypes
    from ctypes import wintypes
    from comtypes import COMError
    from windows_text import WindowsText
    from windows import activate_window, matches_window, native_caret_position, process_name

    user32 = ctypes.WinDLL("user32")
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.SetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_long)
else:
    from Xlib import X, display as xdisplay

HERE = os.path.dirname(os.path.abspath(__file__))

MOD_KEYS = {
    keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r,
    keyboard.Key.alt, keyboard.Key.alt_l, keyboard.Key.alt_r,
    keyboard.Key.alt_gr, keyboard.Key.cmd, keyboard.Key.cmd_l,
    keyboard.Key.cmd_r,
}
SHIFT_KEYS = {keyboard.Key.shift, keyboard.Key.shift_l, keyboard.Key.shift_r}

CJK_FONTS = ["Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Micro Hei",
             "AR PL UMing CN", "DejaVu Sans"]


# ---------------------------------------------------------------- 配置与条目

class Config:
    def __init__(self, path):
        self.path = os.path.abspath(os.path.expanduser(path))
        with open(self.path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        self.trigger = str(raw.get("trigger", "[["))
        self.interval = float(raw.get("interval", 1.5))
        self.position = str(raw.get("position", "caret"))
        self.paste_keys = [str(k) for k in raw.get("paste_keys", ["ctrl", "v"])]
        self.font_size = int(raw.get("font_size", 13))
        self.max_visible = int(raw.get("max_visible", 10))
        self.max_results = int(raw.get("max_results", 10))
        self.popup_initial_width = int(raw.get("popup_initial_width", 340))
        self.popup_max_width = int(raw.get("popup_max_width", 720))
        if self.popup_initial_width < 120:
            raise ValueError("popup_initial_width 不能小于 120")
        if self.popup_max_width < 120:
            raise ValueError("popup_max_width 不能小于 120")
        self.items = raw.get("items") or []
        self.watch = raw.get("watch") or []
        hotkey = raw.get("copy_rule_hotkey", "<ctrl>+<alt>+<shift>+<f8>")
        self.copy_rule_hotkey = set(keyboard.HotKey.parse(hotkey)) if hotkey else set()
        self.window_mode = raw.get("window_mode", "blacklist")
        if self.window_mode not in ("blacklist", "whitelist"):
            raise ValueError("window_mode 必须是 blacklist 或 whitelist")
        self.window_rules = {}
        for field in ("include_windows", "exclude_windows"):
            self.window_rules[field] = [
                (str(rule.get("process", "")).casefold(),
                 re.compile(rule["title"], re.IGNORECASE) if rule.get("title") else None,
                 {key: re.compile(str(pattern), re.IGNORECASE)
                  for key, pattern in (rule.get("focus") or {}).items()},
                 [{key: re.compile(str(pattern), re.IGNORECASE)
                   for key, pattern in parent.items()}
                  for parent in (rule.get("ancestors") or []) if parent])
                for rule in (raw.get(field) or [])
            ]


class ItemStore:
    """YAML 静态条目 + watchdog 监听目录正则扫描，脏标记惰性重建。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._dirty = True
        self._items = []
        self._lock = threading.Lock()
        self._observer = Observer(timeout=0.5)
        handler = _DirtyHandler(self)
        for w in self.cfg.watch:
            d = os.path.abspath(os.path.expanduser(str(w.get("dir", ""))))
            if os.path.isdir(d):
                self._observer.schedule(handler, d, recursive=bool(w.get("recursive", True)))
        if self.cfg.watch:
            self._observer.daemon = True
            self._observer.start()

    def mark_dirty(self, _event=None):
        self._dirty = True

    def items(self):
        with self._lock:
            if self._dirty:
                self._items = self._rebuild()
                self._dirty = False
            return list(self._items)

    def _rebuild(self):
        out, seen = [], set()

        def add(label, insert):
            label, insert = str(label), str(insert)
            if insert and insert not in seen:
                seen.add(insert)
                out.append((label, insert))

        for it in self.cfg.items:
            if isinstance(it, dict):
                label = it.get("label") or it.get("insert") or ""
                add(label, it.get("insert", label))
            else:
                add(it, it)

        candidates = []
        paths_by_name = {}
        for w in self.cfg.watch:
            d = os.path.abspath(os.path.expanduser(str(w.get("dir", ""))))
            if not os.path.isdir(d):
                continue
            try:
                pat = re.compile(str(w.get("pattern", r".*")))
            except re.error as e:
                print(f"[keypopup] 正则无效 {w.get('pattern')!r}: {e}", file=sys.stderr)
                continue
            group = w.get("group")
            template = str(w.get("insert_template", "{text}"))
            recursive = bool(w.get("recursive", True))
            found = []
            for root, dirs, files in os.walk(d):
                dirs[:] = [x for x in dirs if not x.startswith(".")]
                for name in files:
                    if name.startswith("."):
                        continue
                    m = pat.search(name)
                    if not m:
                        continue
                    if group is not None:
                        try:
                            text = m.group(int(group))
                        except (IndexError, ValueError):
                            text = os.path.splitext(name)[0]
                    elif m.lastindex:
                        text = m.group(1)
                    else:
                        text = os.path.splitext(name)[0]
                    if text:
                        path = os.path.join(root, name)
                        relative = os.path.relpath(path, d).replace(os.sep, "/")
                        found.append((os.path.getmtime(path), text, relative, path))
                        paths_by_name.setdefault(text.casefold(), set()).add(os.path.normcase(path))
                if not recursive:
                    break
            for _, text, relative, path in sorted(found, key=lambda x: -x[0]):
                candidates.append((template, text, relative, path))

        paths_by_relative = {}
        for _, text, relative, path in candidates:
            if len(paths_by_name[text.casefold()]) > 1:
                paths_by_relative.setdefault(relative.casefold(), set()).add(os.path.normcase(path))
        for template, text, relative, path in candidates:
            if len(paths_by_name[text.casefold()]) > 1:
                text = relative
                if len(paths_by_relative[relative.casefold()]) > 1:
                    text = path.replace(os.sep, "/")
            add(text, template.replace("{text}", text))
        return out

    def stop(self):
        try:
            self._observer.stop()
        except Exception:
            pass


class _DirtyHandler(FileSystemEventHandler):
    def __init__(self, store):
        self.store = store

    def on_any_event(self, event):
        self.store.mark_dirty()


# ---------------------------------------------------------------- 光标定位

class CaretLocator:
    """常驻 /usr/bin/python3 + pyatspi 辅助进程，按行请求光标屏幕坐标。"""

    def __init__(self):
        self.helper = os.path.join(HERE, "caret_helper.py")
        self.proc = None
        self.lock = threading.Lock()

    def request(self, timeout=1.2):
        if not os.path.exists(self.helper):
            return None
        if not self.lock.acquire(blocking=False):
            return None
        try:
            if self.proc is None or self.proc.poll() is not None:
                self.proc = subprocess.Popen(
                    ["/usr/bin/python3", "-u", self.helper],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, text=True)
            self.proc.stdin.write("query\n")
            self.proc.stdin.flush()
            r, _, _ = select.select([self.proc.stdout], [], [], timeout)
            if not r:
                self._kill()
                return None
            line = self.proc.stdout.readline().strip()
            if line.startswith("ok"):
                x, y, w, h = map(int, line.split()[1:5])
                if x >= 0 and y >= 0 and h > 0:
                    return x, y, w, h
            return None
        except Exception:
            self._kill()
            return None
        finally:
            self.lock.release()

    def _kill(self):
        try:
            if self.proc:
                self.proc.kill()
        except Exception:
            pass
        self.proc = None

    def stop(self):
        self._kill()


# ---------------------------------------------------------------- GTK 弹窗（支持中文输入法）

class GtkPopup:
    """通过系统 python3 + GTK3 辅助进程显示弹窗。

    Tk 不接 XIM/fcitx，中文过滤输入必须用原生 GTK 控件。
    协议见 gtk_popup.py；本类只做进程管理与行协议转发。
    """

    def __init__(self, app):
        self.app = app
        self.helper = os.path.join(HERE, "gtk_popup.py")
        self.proc = None
        self.visible = False
        self.seq = 0
        self.xid = 0
        self.items = []
        self.ready = False
        self._lock = threading.Lock()

    def available(self):
        return os.path.exists(self.helper) and os.path.exists("/usr/bin/python3")

    def _ensure(self):
        if self.proc is not None and self.proc.poll() is None:
            return True
        try:
            self.proc = subprocess.Popen(
                ["/usr/bin/python3", "-u", self.helper],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL)  # 二进制: TextIOWrapper 预读会吞掉后续行
        except Exception:
            self.proc = None
            return False
        # 等 ready（GTK 初始化首次可能较慢）
        line = self._readline(timeout=10)
        self.ready = line == "ready"
        if not self.ready:
            self._kill()
        return self.ready

    def _readline(self, timeout=2.0):
        try:
            r, _, _ = select.select([self.proc.stdout], [], [], timeout)
            if r:
                return self.proc.stdout.readline().decode("utf-8", "replace").strip()
        except Exception:
            pass
        return ""

    def _send(self, line):
        try:
            self.proc.stdin.write((line + "\n").encode("utf-8"))
            self.proc.stdin.flush()
            return True
        except Exception:
            self._kill()
            return False

    def _kill(self):
        try:
            if self.proc:
                self.proc.kill()
        except Exception:
            pass
        self.proc = None
        self.ready = False

    # ---- 与 Tk Popup 相同的接口

    def show(self, items):
        if self.visible:
            return False
        if not self._ensure():
            return False
        self.items = items
        self.seq += 1
        self.app.save_focus()
        x, y = self.app.root.winfo_pointerxy()
        cfg = {
            "items": items, "x": x + 12, "y": y + 16,
            "font_size": self.app.cfg.font_size,
            "max_visible": self.app.cfg.max_visible,
            "max_results": self.app.cfg.max_results,
        }
        if not self._send("show " + json.dumps(cfg, ensure_ascii=False)):
            return False
        # 等 shown + xid
        self.xid = 0
        deadline = time.monotonic() + 3
        shown = False
        while time.monotonic() < deadline:
            line = self._readline(timeout=deadline - time.monotonic())
            if line == "shown":
                shown = True
            elif line.startswith("xid "):
                self.xid = int(line.split()[1])
            elif line.startswith("error"):
                break
            if shown and self.xid:
                break
        if not shown:
            self._kill()
            return False
        self.visible = True
        # 焦点交给 GTK 弹窗，并启动协议读取线程
        self._focus_popup()
        threading.Thread(target=self._reader, daemon=True).start()
        return True

    def _focus_popup(self, attempt=0):
        if not self.visible or not self.xid:
            return
        try:
            w = self.app.xd.create_resource_object("window", self.xid)
            w.set_input_focus(X.RevertToParent, X.CurrentTime)
            self.app.xd.sync()
        except Exception:
            pass
        if attempt < 5:
            self.app.root.after(100, lambda: self._focus_popup(attempt + 1))

    def _reader(self):
        seq = self.seq
        while self.visible and self.seq == seq and self.proc:
            line = self._readline(timeout=0.5)
            if not line:
                if self.proc and self.proc.poll() is not None:
                    self.app.q.put(("gtk-dead", seq))
                    return
                continue
            if line.startswith("choose "):
                idx = int(line.split()[1])
                self.app.q.put(("gtk-choose", seq, idx))
                return
            if line in ("cancel", "unfocused"):
                self.app.q.put(("gtk-cancel", seq))
                return

    def place(self, x, y):
        if self.visible:
            self._send(f"place {x} {y}")

    def close(self):
        if self.proc and self.proc.poll() is None:
            self._send("hide")
        self.visible = False
        self.app.restore_focus()

    def cancel(self):
        self.close()

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self._send("quit")
        self._kill()


# ---------------------------------------------------------------- 悬浮弹窗（Tk 回退）

class Popup:
    BG, FG, SEL, ACCENT, DIM = "#20252d", "#edf1f6", "#344c61", "#a9ddf8", "#a1afbe"
    BORDER, INPUT = "#495665", "#2a323d"

    def __init__(self, app):
        self.app = app
        self.root = app.root
        self.top = None
        self.visible = False
        self.closing = False
        self.all_items = []
        self.filtered = []
        self.seq = 0
        self.choice_width = 0
        families = set(tkfont.families(self.root))
        preferred = ["Microsoft YaHei UI", "Segoe UI"] if WINDOWS else CJK_FONTS
        fam = next((f for f in preferred if f in families),
                   tkfont.nametofont("TkDefaultFont").actual("family"))
        self.font = tkfont.Font(family=fam, size=app.cfg.font_size)
        self.small = tkfont.Font(family=fam, size=max(9, app.cfg.font_size - 3))
        self.style = ttk.Style(self.root)
        self.style.theme_use("clam")

    # ---- 显示 / 关闭

    def show(self, items, *, inline=False, anchor=None):
        if self.visible:
            return
        self.all_items = items
        self.choice_width = 0
        self.inline = inline
        self.seq += 1
        self.closing = False
        self.activating = False
        if not WINDOWS:
            self.app.save_focus()

        top = tk.Toplevel(self.root)
        self.top = top
        top.withdraw()
        top.overrideredirect(True)
        top.attributes("-topmost", True)
        top.configure(bg=self.BORDER, padx=1, pady=1)

        body = tk.Frame(top, bg=self.BG, padx=8, pady=7)
        body.pack(fill="both", expand=True)

        self.var = tk.StringVar()
        search = tk.Frame(body, bg=self.INPUT, padx=10, pady=7)
        self.entry = tk.Entry(
            search, textvariable=self.var, font=self.font,
            bg=self.INPUT, fg=self.FG, insertbackground=self.ACCENT,
            relief="flat", highlightthickness=0)
        if not self.inline:
            search.pack(fill="x", pady=(1, 7))
            self.entry.pack(fill="x")
        self.var.trace_add("write", lambda *_: self.refilter())

        self.style.configure("Choice.Treeview", background=self.BG, fieldbackground=self.BG,
                             foreground=self.FG, font=self.font, borderwidth=0,
                             relief="flat", rowheight=self.font.metrics("linespace") + 10)
        self.style.map("Choice.Treeview", background=[("selected", self.SEL)],
                       foreground=[("selected", self.FG)])
        self.list = ttk.Treeview(body, style="Choice.Treeview", show="tree",
                                 selectmode="browse", takefocus=False, padding=0)
        self.list.pack(fill="both", expand=True)

        tk.Frame(body, bg=self.BORDER, height=1).pack(fill="x", pady=(6, 0))
        self.hint = tk.Label(
            body,
            font=self.small, bg=self.BG, fg=self.DIM, anchor="w")
        self.hint.pack(fill="x", padx=5, pady=(5, 0))

        self.entry.bind("<Return>", lambda e: self.choose())
        self.entry.bind("<Escape>", lambda e: self.cancel())
        self.entry.bind("<Up>", lambda e: self.move(-1))
        self.entry.bind("<Down>", lambda e: self.move(1))
        self.entry.bind("<Tab>", lambda e: self.move(1))
        self.list.bind("<ButtonRelease-1>", self._click)
        self.list.bind("<Motion>", lambda event: self._fit_choice(self.list.identify_row(event.y)))
        self.list.bind("<<TreeviewSelect>>", lambda _event: self._fit_choice())
        self.list.bind("<Button-4>", lambda e: self.list.yview_scroll(-1, "units"))
        self.list.bind("<Button-5>", lambda e: self.list.yview_scroll(1, "units"))
        top.bind("<FocusOut>", lambda e: self._focus_out())

        self.refilter()
        if anchor is None:
            x, y = self.root.winfo_pointerxy()
            anchor = x + 12, y + 16
        self.place(*anchor)
        if self.inline:
            wrapper = user32.GetAncestor(top.winfo_id(), 2)  # GA_ROOT
            style = user32.GetWindowLongW(wrapper, -20)  # GWL_EXSTYLE
            user32.SetWindowLongW(wrapper, -20, style | 0x08000000)  # WS_EX_NOACTIVATE
        top.deiconify()
        self.visible = True
        if self.inline:
            return
        if WINDOWS:
            self.activating = True
            self._activate_entry(self.seq, self.app._prev_focus)
            return
        self.entry.focus_force()
        # override-redirect 窗口 WM 不给焦点，必须显式 SetInputFocus
        self.root.after(30, self._grab_focus)

    def _activate_entry(self, seq, source, attempt=0):
        if not self.visible or self.seq != seq:
            return
        window = user32.GetAncestor(self.top.winfo_id(), 2)
        foreground = user32.GetForegroundWindow()
        if foreground not in (window, source):
            self.close(restore=False)
            return
        activate_window(window, source)
        self.entry.focus_force()
        if user32.GetForegroundWindow() == window and self.top.focus_get() == self.entry:
            self.activating = False
        elif attempt < 7:
            self.root.after(30, self._activate_entry, seq, source, attempt + 1)
        else:
            self.close(restore=False)

    def _grab_focus(self, attempt=0):
        if not self.visible or self.top is None:
            return
        try:
            xwin = self.app.xd.create_resource_object("window", self.top.winfo_id())
            xwin.set_input_focus(X.RevertToParent, X.CurrentTime)
            self.app.xd.sync()
        except Exception:
            pass
        if attempt < 5:
            self.root.after(100, lambda: self._grab_focus(attempt + 1))

    def place(self, x, y):
        top = self.top
        if top is None:
            return
        top.update_idletasks()
        w, h = self.choice_width + 24, top.winfo_reqheight()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        if y + h > sh:
            y = max(0, y - h - 28)
        x = max(0, min(x, sw - w - 4))
        y = max(0, min(y, sh - h - 4))
        top.geometry(f"{w}x{h}+{x}+{y}")

    def close(self, *, restore=True):
        self.closing = True
        self.visible = False
        if self.top is not None:
            try:
                self.top.destroy()
            except tk.TclError:
                pass
            self.top = None
        if restore and not self.inline:
            self.app.restore_focus()

    def cancel(self):
        self.close()

    def choose(self):
        sel = self.list.selection()
        if not sel or not self.filtered:
            return
        item = self.filtered[int(sel[0])]
        self.close()
        self.app.insert_item(item)

    # ---- 过滤 / 导航

    def refilter(self):
        q = self.var.get().strip().lower()
        tokens = q.split()
        if tokens:
            matched = [
                (lb, ins) for lb, ins in self.all_items
                if all(t in lb.lower() or t in ins.lower() for t in tokens)]
        else:
            matched = list(self.all_items)
        cap = max(1, self.app.cfg.max_results)
        self.filtered = matched[:cap]
        self.list.delete(*self.list.get_children())
        self.labels = [lb.replace("\n", " ⏎ ") for lb, _ in self.filtered]
        n = min(len(self.filtered), max(1, self.app.cfg.max_visible)) or 1
        self.list.configure(height=n)
        self.width_limit = min(max(1, self.root.winfo_screenwidth() - 48),
                               self.app.cfg.popup_max_width)
        visible_width = max((self.font.measure(label) + 48
                             for label in self.labels[:n]), default=0)
        self.choice_width = min(self.width_limit,
                                max(self.choice_width, self.app.cfg.popup_initial_width, visible_width))
        self.list.column("#0", width=self.choice_width, stretch=True)
        for index in range(len(self.labels)):
            row = str(index)
            self.list.insert("", "end", iid=row, text=self._choice_text(row))
        if self.filtered:
            self.list.selection_set("0")
            self.list.see("0")
            count = f"{len(self.filtered):,} / {len(matched):,} 项"
            action = "单击插入" if self.inline else "↑↓ 选择   Enter 插入"
            self.hint.configure(text=f"{count}   ·   {action}")
        else:
            self.hint.configure(text="无匹配项")
        if self.visible:
            x, y = self.top.winfo_x(), self.top.winfo_y()
            self.place(x, y)

    def move(self, delta):
        if not self.filtered:
            return
        sel = self.list.selection()
        i = (int(sel[0]) if sel else 0) + delta
        i = max(0, min(len(self.filtered) - 1, i))
        self.list.selection_set(str(i))
        self.list.see(str(i))
        self._fit_choice(str(i))
        return "break"

    def _click(self, event):
        row = self.list.identify_row(event.y)
        if row:
            self.list.selection_set(row)
            self.choose()
            return "break"

    def _choice_text(self, row):
        remaining = self.labels[int(row)]
        limit = max(1, self.choice_width - 28)
        if self.font.measure("  " + remaining) <= limit:
            return "  " + remaining
        low, high = 0, len(remaining)
        while low < high:
            middle = (low + high + 1) // 2
            if self.font.measure("  " + remaining[:middle] + "…") <= limit:
                low = middle
            else:
                high = middle - 1
        return "  " + remaining[:low] + "…"

    def _fit_choice(self, row=""):
        selection = self.list.selection()
        row = row or (selection[0] if selection else "")
        if not row:
            return
        width = min(self.width_limit, self.font.measure(self.labels[int(row)]) + 48)
        if width <= self.choice_width:
            return
        self.choice_width = width
        self.list.column("#0", width=width)
        for item in self.list.get_children():
            self.list.item(item, text=self._choice_text(item))
        if self.visible:
            self.place(self.top.winfo_x(), self.top.winfo_y())

    def _focus_out(self):
        if self.closing or not self.visible or self.inline or self.activating:
            return
        self.root.after(80, self._check_focus)

    def _check_focus(self):
        if self.closing or not self.visible or self.top is None:
            return
        if WINDOWS:
            window = user32.GetAncestor(self.top.winfo_id(), 2)  # GA_ROOT
            if user32.GetForegroundWindow() != window:
                self.close(restore=False)
            return
        # 用 X11 输入焦点判断（Tk 的 focus_get 在焦点落到同窗口其他控件时会误报 None）
        try:
            fw = self.app.xd.get_input_focus().focus
            fid = fw.id if hasattr(fw, "id") else 0
        except Exception:
            return
        try:
            top_id = self.top.winfo_id()
        except tk.TclError:
            return
        if fid != top_id:
            self.cancel()


# ---------------------------------------------------------------- 主应用

class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.root = tk.Tk()
        self.root.withdraw()
        self.q = queue.Queue()
        self.store = ItemStore(cfg)
        self.locator = CaretLocator() if not WINDOWS and cfg.position == "caret" else None
        self.controller = keyboard.Controller()
        self.gtk_popup = None if WINDOWS else GtkPopup(self)
        self.popup = Popup(self)          # Tk 回退（无中文输入法支持）
        self.active_popup = self.popup    # 当前使用的弹窗后端
        self.xd = None if WINDOWS else xdisplay.Display()
        self.windows_text = WindowsText() if WINDOWS else None
        self._prev_focus = None
        self._buf = ""
        self._last_t = 0.0
        self._mods = set()
        self._old_clip = None
        self._listener = None
        self._mouse_listener = None
        self._config_mtime = os.stat(cfg.path).st_mtime_ns
        self._next_config_check = 0.0

    # ---- 焦点保存 / 恢复（X11）

    def save_focus(self):
        if WINDOWS:
            self._prev_focus = user32.GetForegroundWindow()
            return
        try:
            w = self.xd.get_input_focus().focus
            self._prev_focus = w if hasattr(w, "set_input_focus") else None
        except Exception:
            self._prev_focus = None

    def restore_focus(self):
        if WINDOWS:
            if self._prev_focus:
                user32.SetForegroundWindow(self._prev_focus)
            return
        try:
            if self._prev_focus is not None:
                self._prev_focus.set_input_focus(X.RevertToParent, X.CurrentTime)
                self.xd.sync()
        except Exception:
            pass

    # ---- 键盘监听（pynput 线程）

    def start_listener(self):
        self._listener = keyboard.Listener(
            on_press=self._on_press, on_release=self._on_release)
        self._listener.daemon = True
        self._listener.start()
        if WINDOWS:
            self._mouse_listener = mouse.Listener(on_click=self._on_click)
            self._mouse_listener.daemon = True
            self._mouse_listener.start()

    def _on_click(self, x, y, _button, pressed):
        if pressed and self.popup.visible:
            self.q.put(("outside-click", self.popup.seq, x, y))

    def _dismiss_outside_click(self, seq, x, y):
        popup = self.popup
        if not popup.visible or popup.seq != seq or popup.top is None:
            return
        left, top = popup.top.winfo_rootx(), popup.top.winfo_rooty()
        if not (left <= x < left + popup.top.winfo_width()
                and top <= y < top + popup.top.winfo_height()):
            popup.close(restore=False)

    def _on_press(self, key):
        if WINDOWS and self.cfg.copy_rule_hotkey:
            current = self._listener.canonical(key)
            modifiers = {self._listener.canonical(modifier) for modifier in self._mods}
            if self.cfg.copy_rule_hotkey == modifiers | {current}:
                self.q.put(("copy-rule",))
                return
        if WINDOWS and key in SHIFT_KEYS:
            self._mods.add(key)
            return
        if key in MOD_KEYS:
            self._mods.add(key)
            return
        if self.active_popup.visible:
            if WINDOWS and self.popup.inline and key == keyboard.Key.esc:
                self.q.put(("cancel",))
            return
        ch = getattr(key, "char", None)
        now = time.monotonic()
        if now - self._last_t > self.cfg.interval:
            self._buf = ""
        self._last_t = now
        if not ch or self._mods - SHIFT_KEYS:
            if key not in SHIFT_KEYS:
                self._buf = ""
            return
        self._buf = (self._buf + ch)[-(len(self.cfg.trigger) + 1):]
        if self._buf.endswith(self.cfg.trigger):
            escaped = self._buf == "`" + self.cfg.trigger
            self._buf = ""
            if not escaped:
                self.q.put(("trigger",))

    def _on_release(self, key):
        self._mods.discard(key)

    # ---- 主循环事件

    def poll(self):
        now = time.monotonic()
        if now >= self._next_config_check:
            self._next_config_check = now + 0.5
            self.reload_config()
        try:
            while True:
                msg = self.q.get_nowait()
                if msg[0] == "trigger":
                    self.on_trigger()
                elif msg[0] == "cancel":
                    self.popup.close()
                elif msg[0] == "copy-rule":
                    self.copy_focus_rule()
                elif msg[0] == "outside-click":
                    self._dismiss_outside_click(*msg[1:])
                elif msg[0] == "caret":
                    _, seq, pos = msg
                    if self.active_popup.visible and self.active_popup.seq == seq and pos:
                        x, y, _w, h = pos
                        self.active_popup.place(x, y + h + 6)
                elif msg[0] == "gtk-choose":
                    _, seq, idx = msg
                    gp = self.gtk_popup
                    if gp.visible and gp.seq == seq and 0 <= idx < len(gp.items):
                        item = gp.items[idx]
                        gp.close()
                        self.insert_item(item)
                elif msg[0] in ("gtk-cancel", "gtk-dead"):
                    _, seq = msg
                    gp = self.gtk_popup
                    if gp.seq == seq:
                        gp.close()
                        if msg[0] == "gtk-dead":
                            gp._kill()
        except queue.Empty:
            pass
        self.root.after(25, self.poll)

    def reload_config(self):
        try:
            mtime = os.stat(self.cfg.path).st_mtime_ns
        except OSError:
            return
        if mtime == self._config_mtime or self.active_popup.visible:
            return
        self._config_mtime = mtime
        try:
            cfg = Config(self.cfg.path)
            store = ItemStore(cfg)
        except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError, re.error) as error:
            print(f"[keypopup] 配置读取失败，继续使用上一次配置：{error}", file=sys.stderr)
            return
        self.store.stop()
        self.cfg = cfg
        self.store = store
        self._buf = ""
        self.popup.font.configure(size=cfg.font_size)
        self.popup.small.configure(size=max(9, cfg.font_size - 3))
        if not WINDOWS and (self.locator is not None) != (cfg.position == "caret"):
            if self.locator:
                self.locator.stop()
                self.locator = None
            else:
                self.locator = CaretLocator()
        print(f"[keypopup] 已重新读取配置：{cfg.path}")

    def copy_focus_rule(self):
        process = process_name(user32.GetForegroundWindow())
        path = self.windows_text.focus_path()
        if not process or not path:
            return
        def exact_fields(element):
            fields = {}
            for field, value in element.items():
                if not value:
                    continue
                if field == "name" and (
                    element.get("control_type") == 50033  # UIA_DocumentControlTypeId
                    or element.get("class_name", "").casefold() == "scintilla"
                    or len(value) > 160 or not value.isprintable()
                ):
                    continue
                fields[field] = "^" + re.escape(str(value)) + "$"
            return fields

        focus = exact_fields(path[0])
        if not focus:
            return
        rule = {"process": process, "focus": focus}
        parents = [exact_fields(element) for element in path[1:]]
        copied = yaml.safe_dump([rule], allow_unicode=True, sort_keys=False)
        if any(parents):
            parent_yaml = yaml.safe_dump(
                {"ancestors": [fields for fields in parents if fields]},
                allow_unicode=True, sort_keys=False)
            copied += "  # 父级从近到远排列。取消所需项的注释即可启用父级匹配。\n"
            copied += "".join("  # " + line + "\n" for line in parent_yaml.splitlines())
        self.root.clipboard_clear()
        self.root.clipboard_append(copied)
        self.root.update_idletasks()

    def on_trigger(self):
        if WINDOWS:
            self.save_focus()
            whitelist = self.cfg.window_mode == "whitelist"
            field = "include_windows" if whitelist else "exclude_windows"
            matched = matches_window(self._prev_focus, self.cfg.window_rules[field],
                                     self.windows_text.focus_path)
            if matched != whitelist:
                return
        items = self.store.items()
        if WINDOWS:
            self._refresh_windows_query(items, time.monotonic() + 0.15)
            return
        # 优先 GTK 弹窗（支持 fcitx 中文输入），失败回退 Tk
        if self.gtk_popup and self.gtk_popup.available() and self.gtk_popup.show(items):
            self.active_popup = self.gtk_popup
        else:
            self.popup.show(items)
            self.active_popup = self.popup
        if self.locator:
            seq = self.active_popup.seq
            threading.Thread(target=self._locate_caret, args=(seq,), daemon=True).start()

    def _locate_caret(self, seq):
        pos = self.locator.request()
        self.q.put(("caret", seq, pos))

    def _windows_query(self):
        if user32.GetForegroundWindow() != self._prev_focus:
            return None
        try:
            return self.windows_text.query(self.cfg.trigger)
        except COMError:
            return None

    def _refresh_windows_query(self, items, deadline):
        result = self._windows_query()
        if result is not None and result[2]:
            if self.popup.visible:
                self.popup.close()
            return
        if result is None:
            if self.popup.visible:
                self.popup.close()
            elif time.monotonic() < deadline:
                self.root.after(50, self._refresh_windows_query, items, deadline)
            elif deadline and user32.GetForegroundWindow() == self._prev_focus:
                self.popup.show(items, anchor=self._windows_anchor())
            return
        if not self.popup.visible:
            self.popup.show(items, inline=True, anchor=self._windows_anchor(result[3]))
        query = result[0]
        if self.popup.var.get() != query:
            self.popup.var.set(query)
        seq = self.popup.seq
        self.root.after(100, lambda: self._refresh_windows_query(items, 0)
                        if self.popup.visible and self.popup.seq == seq else None)

    def _windows_anchor(self, automation_position=None):
        if self.cfg.position != "caret":
            return None
        position = native_caret_position() or automation_position
        if position is None:
            return None
        x, y = position
        return x, y + 4

    # ---- 文本注入：退格删触发串 + 剪贴板粘贴

    def insert_item(self, item):
        if WINDOWS and self.popup.inline:
            result = self._windows_query()
            if result is None or result[2] or result[0] != self.popup.var.get():
                return
            try:
                result[1].Select()
            except COMError:
                return
            self._set_clipboard(item[1])
            self._paste_chord(self.cfg.paste_keys)
            self.root.after(800, self._restore_clipboard)
            return
        threading.Thread(target=self._insert_worker, args=(item[1], self._prev_focus),
                         daemon=True).start()

    def _insert_worker(self, text, target):
        time.sleep(0.12)  # 等焦点回到原窗口
        if WINDOWS and (not target or user32.GetForegroundWindow() != target):
            return
        for _ in range(len(self.cfg.trigger)):
            self._tap_key(keyboard.Key.backspace)
            time.sleep(0.02)
        self.root.after(0, lambda: self._set_clipboard(text))
        time.sleep(0.10)
        keys = list(self.cfg.paste_keys)
        if not WINDOWS and self._target_is_terminal(target) and "shift" not in keys and keys[:1] == ["ctrl"]:
            keys.insert(-1, "shift")  # VTE 终端粘贴是 Ctrl+Shift+V
        if not WINDOWS or user32.GetForegroundWindow() == target:
            self._paste_chord(keys)
        self.root.after(800, self._restore_clipboard)

    def _target_is_terminal(self, win):
        try:
            if win is None:
                return False
            # 焦点可能在子窗口上，向上找带 WM_CLASS 的 toplevel
            for _ in range(6):
                try:
                    cls = win.get_wm_class()
                    if cls:
                        return any("term" in str(c).lower() for c in cls)
                except Exception:
                    pass
                parent = win.query_tree().parent
                if parent is None or parent.id == win.id:
                    break
                win = parent
            return False
        except Exception:
            return False

    # XTEST 直发按键（pynput Controller 的合成事件部分应用不认修饰键状态）
    _KEYSYM_NAMES = {
        "ctrl": "Control_L", "ctrl_l": "Control_L", "ctrl_r": "Control_R",
        "shift": "Shift_L", "shift_l": "Shift_L", "shift_r": "Shift_R",
        "alt": "Alt_L", "alt_l": "Alt_L", "alt_r": "Alt_R", "alt_gr": "ISO_Level3_Shift",
        "cmd": "Super_L", "cmd_l": "Super_L", "cmd_r": "Super_R",
        "backspace": "BackSpace", "enter": "Return", "tab": "Tab", "esc": "Escape",
        "space": "space", "delete": "Delete", "home": "Home", "end": "End",
        "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    }

    def _x_keycode(self, key):
        from Xlib import XK
        if isinstance(key, str):
            sym = XK.string_to_keysym(self._KEYSYM_NAMES.get(key, key))
        else:
            vk = getattr(key, "vk", None)
            if vk is not None:
                sym = vk  # pynput X11 的 Key.vk 就是 keysym
            else:
                ch = getattr(key, "char", None)
                sym = XK.string_to_keysym(ch) if ch else 0
        if not sym:
            return None
        return self.xd.keysym_to_keycode(sym) or None

    def _tap_key(self, key):
        if WINDOWS:
            self.controller.tap(key)
            return
        from Xlib.ext import xtest
        kc = self._x_keycode(key)
        if kc:
            xtest.fake_input(self.xd, X.KeyPress, kc)
            self.xd.sync()
            time.sleep(0.02)
            xtest.fake_input(self.xd, X.KeyRelease, kc)
            self.xd.sync()
        else:
            self.controller.press(key)
            self.controller.release(key)

    def _paste_chord(self, names):
        if WINDOWS:
            with self.controller.pressed(*(self._parse_key(name) for name in names[:-1])):
                self.controller.tap(self._parse_key(names[-1]))
            return
        from Xlib.ext import xtest
        kcs = []
        for name in names:
            key = self._parse_key(name)
            kc = self._x_keycode(key)
            if not kc:
                # 回退 pynput
                for k in [self._parse_key(n) for n in names[:-1]]:
                    self.controller.press(k)
                last = self._parse_key(names[-1])
                self.controller.press(last); self.controller.release(last)
                for k in reversed([self._parse_key(n) for n in names[:-1]]):
                    self.controller.release(k)
                return
            kcs.append(kc)
        for kc in kcs:
            xtest.fake_input(self.xd, X.KeyPress, kc)
            self.xd.sync()
            time.sleep(0.03)
        for kc in reversed(kcs):
            xtest.fake_input(self.xd, X.KeyRelease, kc)
            self.xd.sync()
            time.sleep(0.03)

    @staticmethod
    def _parse_key(name):
        return name if len(name) == 1 else getattr(keyboard.Key, name)

    def _set_clipboard(self, text):
        try:
            self._old_clip = self.root.clipboard_get()
        except tk.TclError:
            self._old_clip = None
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update()
        except tk.TclError:
            pass

    def _restore_clipboard(self):
        try:
            self.root.clipboard_clear()
            if self._old_clip is not None:
                self.root.clipboard_append(self._old_clip)
            self.root.update()
        except tk.TclError:
            pass

    # ---- 运行

    def run(self):
        signal.signal(signal.SIGINT, lambda *_: self.root.quit())
        signal.signal(signal.SIGTERM, lambda *_: self.root.quit())
        self.start_listener()
        if self.locator:
            threading.Thread(target=lambda: self.locator.request(timeout=10),
                             daemon=True).start()  # 预热 AT-SPI 连接
        self.root.after(25, self.poll)
        print(f"[keypopup] 已启动：在任意窗口输入 {self.cfg.trigger!r} 弹出选择列表，Ctrl+C 退出")
        print(f"[keypopup] 配置：{self.cfg.path}（{len(self.store.items())} 个条目）")
        try:
            self.root.mainloop()
        finally:
            self.shutdown()

    def shutdown(self):
        if self._mouse_listener:
            self._mouse_listener.stop()
        try:
            if self._listener:
                self._listener.stop()
        except Exception:
            pass
        self.store.stop()
        if self.locator:
            self.locator.stop()
        if self.gtk_popup:
            self.gtk_popup.stop()
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def main():
    if WINDOWS:
        user32.SetProcessDPIAware()
    ap = argparse.ArgumentParser(description="全局 [[ 触发悬浮选择弹窗")
    ap.add_argument("--config", default=os.path.join(HERE, "config.yaml"))
    args = ap.parse_args()
    App(Config(args.config)).run()


if __name__ == "__main__":
    main()
