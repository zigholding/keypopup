#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""AT-SPI 光标定位辅助进程（用系统 python3.8 + gi/pyatspi 运行）。

stdin 每收到一行 "query"，输出一行：
  ok x y w h   — 当前焦点文本控件的光标屏幕坐标（桌面坐标系）
  none         — 找不到可用的光标信息（Electron 未启用无障碍等）

用事件监听维护焦点缓存（window:activate / object:state-changed:focused），
查询时 O(1)，不做全树扫描（gnome-shell 树很大，遍历一次要数秒）。
"""
import select
import sys
import threading
import time

import pyatspi

_lock = threading.Lock()
_focused = None          # 最近获得焦点的可编辑文本控件
_focused_app = None      # 该控件所属应用名


def _app_name(acc):
    try:
        app = acc.getApplication()
        return app.name or ""
    except Exception:
        return ""


def _is_text(acc):
    # 注意: VTE 终端等控件没有 STATE_EDITABLE，只要有 Text 接口即可
    try:
        acc.queryText()
        return True
    except Exception:
        return False


def on_focus(event):
    global _focused, _focused_app
    try:
        if not event.detail1:  # 失去焦点
            return
        acc = event.source
        if acc is None or not _is_text(acc):
            return
        name = _app_name(acc)
        if "keypopup" in name.lower():
            return
        with _lock:
            _focused, _focused_app = acc, name
    except Exception:
        pass


def on_activate(event):
    """窗口切换时，在新活动窗口内浅层查找焦点文本控件（带重试，事件时序有竞态）。"""
    try:
        win = event.source
        if win is None:
            return
        name = _app_name(win)
        if name in ("gnome-shell",) or name.startswith("gsd-"):
            return  # shell 树巨大，跳过
        threading.Thread(target=_scan_window, args=(win,), daemon=True).start()
    except Exception:
        pass


def _scan_window(win):
    global _focused, _focused_app
    for attempt in range(15):  # 最多 ~1.5s，等目标应用上报 focused 状态
        try:
            found = _find_focused(win, 0, [300])
        except Exception:
            return
        if found is not None:
            name = _app_name(found)
            if "keypopup" not in name.lower():
                with _lock:
                    _focused, _focused_app = found, name
            return
        time.sleep(0.1)


def _find_focused(acc, depth, budget):
    if budget[0] <= 0:
        return None
    budget[0] -= 1
    try:
        st = acc.getState()
        if st.contains(pyatspi.STATE_FOCUSED) and _is_text(acc):
            return acc
    except Exception:
        return None
    if depth < 20:
        try:
            n = acc.childCount
        except Exception:
            return None
        for i in range(n):
            try:
                c = acc.getChildAtIndex(i)
            except Exception:
                continue
            if c is None:
                continue
            r = _find_focused(c, depth + 1, budget)
            if r is not None:
                return r
    return None


def query():
    with _lock:
        acc = _focused
    if acc is None:
        return "none"
    try:
        if not acc.getState().contains(pyatspi.STATE_FOCUSED):
            return "none"
        it = acc.queryText()
        caret = it.caretOffset
        x, y, w, h = it.getCharacterExtents(caret, pyatspi.DESKTOP_COORDS)
        if x >= 0 and y >= 0 and h > 0:
            return f"ok {x} {y} {max(w, 1)} {h}"
        if caret > 0:  # 行尾空位拿不到范围时退回前一个字符
            x, y, w, h = it.getCharacterExtents(caret - 1, pyatspi.DESKTOP_COORDS)
            if x >= 0 and y >= 0 and h > 0:
                return f"ok {x + w} {y} 1 {h}"
    except Exception:
        pass
    return "none"


def main():
    pyatspi.Registry.registerEventListener(on_focus, "object:state-changed:focused")
    pyatspi.Registry.registerEventListener(on_activate, "window:activate")

    def pump():
        try:
            pyatspi.Registry.start()
        except Exception:
            pass

    t = threading.Thread(target=pump, daemon=True)
    t.start()

    while True:
        r, _, _ = select.select([sys.stdin], [], [], 0.05)
        if not r:
            continue
        line = sys.stdin.readline()
        if not line:
            break
        if line.strip() != "query":
            continue
        try:
            print(query(), flush=True)
        except Exception:
            print("none", flush=True)


if __name__ == "__main__":
    main()
