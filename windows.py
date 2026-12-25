"""Match Windows exclusion rules against a top-level window."""

import ctypes
import os
from ctypes import wintypes

user32 = ctypes.WinDLL("user32")
kernel32 = ctypes.WinDLL("kernel32")
user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
user32.AttachThreadInput.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = (
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)


class GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
        ("active", wintypes.HWND), ("focus", wintypes.HWND),
        ("capture", wintypes.HWND), ("menu_owner", wintypes.HWND),
        ("move_size", wintypes.HWND), ("caret", wintypes.HWND),
        ("caret_rect", wintypes.RECT),
    ]


user32.GetGUIThreadInfo.argtypes = (wintypes.DWORD, ctypes.POINTER(GuiThreadInfo))
user32.ClientToScreen.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))


def native_caret_position():
    info = GuiThreadInfo()
    info.cbSize = ctypes.sizeof(info)
    if user32.GetGUIThreadInfo(0, ctypes.byref(info)) and info.caret:
        point = wintypes.POINT(info.caret_rect.left, info.caret_rect.bottom)
        if user32.ClientToScreen(info.caret, ctypes.byref(point)):
            return point.x, point.y
    return None


def activate_window(window, source):
    if user32.GetForegroundWindow() == window or user32.SetForegroundWindow(window):
        return
    current_thread = kernel32.GetCurrentThreadId()
    source_thread = user32.GetWindowThreadProcessId(source, None)
    if not source_thread or source_thread == current_thread:
        return
    if user32.AttachThreadInput(current_thread, source_thread, True):
        try:
            user32.SetForegroundWindow(window)
        finally:
            user32.AttachThreadInput(current_thread, source_thread, False)


def process_name(window):
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
    handle = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        path = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(path))
        if kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
            return os.path.basename(path.value).casefold()
        return ""
    finally:
        kernel32.CloseHandle(handle)


def matches_window(window, rules, read_focus):
    if not window or not rules:
        return False
    name = process_name(window) if any(rule[0] for rule in rules) else ""
    title = ctypes.create_unicode_buffer(user32.GetWindowTextLengthW(window) + 1)
    user32.GetWindowTextW(window, title, len(title))
    path = None
    for process, title_pattern, focus, ancestors in rules:
        if process and process != name:
            continue
        if title_pattern and not title_pattern.search(title.value):
            continue
        if not focus and not ancestors:
            if process or title_pattern:
                return True
            continue
        if path is None:
            path = read_focus()
        if not path or not matches_fields(path[0], focus):
            continue
        parents = iter(path[1:])
        if all(any(matches_fields(parent, fields) for parent in parents)
               for fields in ancestors):
            return True
    return False


def matches_fields(element, fields):
    return all(pattern.search(str(element.get(field, "")))
               for field, pattern in fields.items())
