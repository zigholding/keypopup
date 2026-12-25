#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""GTK3 悬浮选择弹窗辅助进程（用系统 python3.8 + gi 运行，原生支持 fcitx 中文输入）。

主程序（conda python，Tk 无法接输入法）通过 stdin/stdout 行协议控制本进程：
  show <json>   显示弹窗。json: {items: [[label, insert], ...], x, y,
                font_size, max_visible, trigger}
  place x y     移动弹窗
  hide          隐藏弹窗（Esc/失焦/主程序取消）
  quit          退出

输出：
  ready                     启动完成
  shown                     弹窗已显示
  choose <index>            用户选中第 index 项（对应本次 show 的 items）
  cancel                    用户 Esc 取消
  unfocused                 弹窗失去焦点（主程序据此取消）
  error <msg>               出错
"""
import json
import os
import select
import sys

# Tk 主程序环境里 GTK_IM_MODULE 可能没传对，这里强制 fcitx（X11 会话）
os.environ.setdefault("GTK_IM_MODULE", "fcitx")
os.environ.setdefault("QT_IM_MODULE", "fcitx")
os.environ.setdefault("XMODIFIERS", "@im=fcitx")

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkX11", "3.0")
from gi.repository import Gtk, Gdk, GdkX11, GLib

CSS = b"""
window { background-color: #89b4fa; }
.box { background-color: #1e1e2e; }
entry {
  background-color: #1e1e2e; color: #cdd6f4;
  border: none; box-shadow: none; outline: none;
  caret-color: #89b4fa; padding: 4px 6px;
}
entry selection { background-color: #45475a; color: #cdd6f4; }
treeview {
  background-color: #1e1e2e; color: #cdd6f4;
  border: none; padding: 2px;
}
treeview:selected { background-color: #45475a; color: #89b4fa; }
.hint { color: #6c7086; padding: 2px 8px 6px 8px; }
"""


class PopupWindow:
    def __init__(self):
        self.items = []
        self.filtered = []
        self.visible = False
        self.closing = False
        self.max_visible = 10
        self.max_results = 10

        self.win = Gtk.Window(type=Gtk.WindowType.POPUP)
        self.win.set_decorated(False)
        self.win.set_skip_taskbar_hint(True)
        self.win.set_skip_pager_hint(True)
        self.win.set_keep_above(True)
        self.win.set_accept_focus(True)
        self.win.set_can_focus(True)
        self.win.set_type_hint(Gdk.WindowTypeHint.POPUP_MENU)

        style = Gtk.CssProvider()
        style.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), style,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.get_style_context().add_class("box")
        outer.set_border_width(1)
        self.win.add(outer)

        self.entry = Gtk.Entry()
        self.entry.set_has_frame(False)
        # 系统 gtk-im-module 设置可能被 gsettings 覆盖为 ibus，逐控件强制 fcitx
        try:
            self.entry.set_property("im-module", "fcitx")
        except TypeError:
            pass
        self.entry.connect("changed", self.on_changed)
        self.entry.connect("key-press-event", self.on_key)
        self.entry.connect("activate", lambda *_: self.choose())
        outer.pack_start(self.entry, False, False, 6)

        self.store = Gtk.ListStore(str)
        self.view = Gtk.TreeView(model=self.store)
        self.view.set_headers_visible(False)
        self.view.set_activate_on_single_click(True)
        col = Gtk.TreeViewColumn("", Gtk.CellRendererText(), text=0)
        self.view.append_column(col)
        self.view.connect("row-activated", lambda *_: self.choose())
        self.view.connect("key-press-event", self.on_key)
        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroll.add(self.view)
        outer.pack_start(self.scroll, True, True, 0)

        self.hint = Gtk.Label(label="")
        self.hint.set_xalign(0.0)
        self.hint.get_style_context().add_class("hint")
        outer.pack_start(self.hint, False, False, 0)

        self.win.connect("focus-out-event", self.on_focus_out)
        self.win.connect("key-press-event", self.on_key)
        self.win.connect("realize", self.on_realize)

        # gsettings 可能把 gtk-im-module 覆盖成 ibus，强制改回 fcitx
        try:
            settings = Gtk.Settings.get_default()
            if settings.get_property("gtk-im-module") != "fcitx":
                settings.set_property("gtk-im-module", "fcitx")
        except Exception:
            pass

    def on_realize(self, *_):
        w = self.win.get_window()
        if isinstance(w, GdkX11.X11Window):
            w.set_override_redirect(True)

    # ---- 协议命令

    def show(self, cfg):
        self.items = cfg.get("items", [])
        size = int(cfg.get("font_size", 13))
        self.max_visible = int(cfg.get("max_visible", 10))
        self.max_results = int(cfg.get("max_results", 10))
        css = Gtk.CssProvider()
        css.load_from_data(
            ("entry, treeview { font-size: %dpx; } .hint { font-size: %dpx; }"
             % (size, max(9, size - 3))).encode())
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), css,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self.closing = False
        self.entry.set_text("")
        self.refilter()
        x, y = int(cfg.get("x", 100)), int(cfg.get("y", 100))
        self.place(x, y)
        self.win.show_all()
        self.entry.grab_focus()
        self.visible = True
        # 焦点由主程序 SetInputFocus 控制；这里不要 present()，
        # 否则 GDK 的异步焦点请求会覆盖主程序设置，把焦点还给原窗口
        emit("shown")
        emit("xid %d" % self._xid())

    def _xid(self):
        w = self.win.get_window()
        if isinstance(w, GdkX11.X11Window):
            return w.get_xid()
        return 0

    def place(self, x, y):
        self.win.move(x, y)
        # 屏幕边界修正
        GLib.idle_add(self._clamp, x, y)

    def _clamp(self, x, y):
        if not self.visible:
            return False
        screen = Gdk.Screen.get_default()
        sw, sh = screen.get_width(), screen.get_height()
        req = self.win.get_preferred_size()[1]
        w, h = req.width, req.height
        if y + h > sh:
            y = max(0, y - h - 28)
        x = max(0, min(x, sw - w - 4))
        y = max(0, min(y, sh - h - 4))
        self.win.move(x, y)
        return False

    def hide(self):
        self.closing = True
        self.visible = False
        self.win.hide()

    # ---- 过滤 / 选择

    def refilter(self):
        q = self.entry.get_text().strip().lower()
        tokens = q.split()
        if tokens:
            matched = [
                (i, lb, ins) for i, (lb, ins) in enumerate(self.items)
                if all(t in lb.lower() or t in ins.lower() for t in tokens)]
        else:
            matched = [(i, lb, ins) for i, (lb, ins) in enumerate(self.items)]
        cap = max(1, getattr(self, "max_results", 10))
        self.filtered = matched[:cap]
        self.store.clear()
        for _, lb, _ins in self.filtered:
            self.store.append([" " + lb.replace("\n", "⏎ ")])
        n = min(len(self.filtered), self.max_visible) or 1
        # 行高估算
        layout = self.view.create_pango_layout("Ag")
        _, th = layout.get_pixel_size()
        self.scroll.set_min_content_height(n * (th + 6) + 4)
        self.scroll.set_max_content_height(n * (th + 6) + 4)
        if self.filtered:
            self.view.set_cursor(0)
            extra = "，显示前 %d 条" % cap if len(matched) > cap else ""
            self.hint.set_text(
                "%d/%d 项%s · ↑↓ 选择 · Enter 确认 · Esc 取消"
                % (len(matched), len(self.items), extra))
        else:
            self.hint.set_text("无匹配项 · Esc 取消")
        self.win.resize(1, 1)  # 让 GTK 重新计算尺寸
        if self.visible:
            x, y = self.win.get_position()
            GLib.idle_add(self._clamp, x, y)

    def move_sel(self, delta):
        if not self.filtered:
            return
        path, _ = self.view.get_cursor()
        i = path.get_indices()[0] if path else 0
        i = max(0, min(len(self.filtered) - 1, i + delta))
        self.view.set_cursor(i)

    def choose(self):
        if not self.filtered:
            return
        path, _ = self.view.get_cursor()
        i = path.get_indices()[0] if path else 0
        idx = self.filtered[i][0]
        self.hide()
        emit("choose %d" % idx)

    def cancel(self):
        self.hide()
        emit("cancel")

    # ---- 事件

    def on_changed(self, *_):
        self.refilter()

    def on_key(self, widget, event):
        key = event.keyval
        if key == Gdk.KEY_Escape:
            self.cancel()
            return True
        if key in (Gdk.KEY_Down, Gdk.KEY_Tab):
            self.move_sel(1)
            return True
        if key == Gdk.KEY_Up or (key == Gdk.KEY_ISO_Left_Tab):
            self.move_sel(-1)
            return True
        if key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.choose()
            return True
        # 列表有焦点时把可打印字符转回输入框（含输入法组合中的按键）
        if widget is self.view and event.is_modifier == 0:
            ch = event.string
            if ch and ch.isprintable():
                self.entry.grab_focus()
                pos = self.entry.get_position()
                self.entry.insert_text(ch, len(ch.encode()), pos)
                self.entry.set_position(pos + len(ch))
                return True
        return False

    def on_focus_out(self, *_):
        if self.closing or not self.visible:
            return False
        GLib.timeout_add(80, self._check_focus)
        return False

    def _check_focus(self):
        if self.closing or not self.visible:
            return False
        # override-redirect 窗口 is_active() 不可靠，直接查控件焦点
        if not self.entry.has_focus() and not self.view.has_focus():
            self.hide()
            emit("unfocused")
        return False


def emit(line):
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def main():
    popup = PopupWindow()

    def on_stdin(fd, cond):
        line = sys.stdin.readline()
        if not line:
            Gtk.main_quit()
            return False
        line = line.strip()
        try:
            if line.startswith("show "):
                popup.show(json.loads(line[5:]))
            elif line.startswith("place "):
                _, x, y = line.split()
                popup.place(int(x), int(y))
            elif line == "hide":
                popup.hide()
            elif line == "quit":
                Gtk.main_quit()
                return False
        except Exception as e:
            emit("error %s" % e)
        return True

    GLib.io_add_watch(sys.stdin, GLib.IO_IN | GLib.IO_HUP, on_stdin)
    emit("ready")
    Gtk.main()


if __name__ == "__main__":
    main()
