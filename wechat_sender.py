"""
电脑版微信自动发送模块（纯 Win32 API ctypes 实现，零额外依赖）
- 进程名校验锁定 WeChat.exe / Weixin.exe，杜绝误匹配浏览器或文件夹
- 粘贴/回车前双重校验前台句柄，失焦立即安全中止
- 64 位安全 SendInput 原子按键，异常时确保释放 Ctrl
"""
import ctypes
import logging
import os
import struct
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Callable

import config

logger = logging.getLogger(__name__)

CF_HDROP = 15
GMEM_MOVEABLE = 0x0002
SW_RESTORE = 9
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
VK_CONTROL, VK_V, VK_RETURN, VK_ESCAPE = 0x11, 0x56, 0x0D, 0x1B
WECHAT_PROCS = {"wechat.exe", "weixin.exe"}
WECHAT_CLASSES = {"WeChatMainWndForPC", "Qt51514QWindowIcon", "mmui::MainWindow"}

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG), ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

_WIN32_SIGS = (
    (kernel32, "GlobalAlloc", [wintypes.UINT, ctypes.c_size_t], ctypes.c_void_p),
    (kernel32, "GlobalLock", [ctypes.c_void_p], ctypes.c_void_p),
    (kernel32, "GlobalUnlock", [ctypes.c_void_p], wintypes.BOOL),
    (kernel32, "GlobalFree", [ctypes.c_void_p], ctypes.c_void_p),
    (kernel32, "OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
    (kernel32, "CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
    (kernel32, "QueryFullProcessImageNameW", [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
    (user32, "OpenClipboard", [wintypes.HWND], wintypes.BOOL),
    (user32, "EmptyClipboard", [], wintypes.BOOL),
    (user32, "SetClipboardData", [wintypes.UINT, ctypes.c_void_p], ctypes.c_void_p),
    (user32, "CloseClipboard", [], wintypes.BOOL),
    (user32, "IsWindowVisible", [wintypes.HWND], wintypes.BOOL),
    (user32, "IsIconic", [wintypes.HWND], wintypes.BOOL),
    (user32, "ShowWindow", [wintypes.HWND, ctypes.c_int], wintypes.BOOL),
    (user32, "SetForegroundWindow", [wintypes.HWND], wintypes.BOOL),
    (user32, "GetForegroundWindow", [], wintypes.HWND),
    (user32, "GetWindowThreadProcessId", [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
    (user32, "GetWindowTextLengthW", [wintypes.HWND], ctypes.c_int),
    (user32, "GetWindowTextW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
    (user32, "GetClassNameW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
    (user32, "GetAsyncKeyState", [ctypes.c_int], ctypes.c_short),
    (user32, "SendInput", [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int], wintypes.UINT),
)
for _lib, _name, _args, _res in _WIN32_SIGS:
    _fn = getattr(_lib, _name)
    _fn.argtypes, _fn.restype = _args, _res


def _get_window_text(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _get_class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _get_process_basename(hwnd: int) -> str:
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h_proc:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        kernel32.CloseHandle(h_proc)


def find_wechat_window() -> int | None:
    """查找进程名为 WeChat.exe / Weixin.exe 的可见微信主窗口"""
    exact: list[int] = []
    fallback: list[int] = []
    ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd) or not _get_window_text(hwnd):
            return True
        if _get_process_basename(hwnd) not in WECHAT_PROCS:
            return True
        (exact if _get_class_name(hwnd) in WECHAT_CLASSES else fallback).append(hwnd)
        return True

    user32.EnumWindows(ENUMPROC(_callback), 0)
    return exact[0] if exact else (fallback[0] if fallback else None)


def focus_wechat_window(hwnd: int) -> bool:
    """还原并置顶微信窗口，返回其是否真实处于前台"""
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
            time.sleep(0.15)
        user32.SetForegroundWindow(hwnd)
        if user32.GetForegroundWindow() == hwnd:
            return True
        time.sleep(0.05)
        user32.SetForegroundWindow(hwnd)
        return user32.GetForegroundWindow() == hwnd
    except Exception:
        return False


def _build_hdrop_bytes(file_path: Path) -> bytes:
    header = struct.pack("<IiiII", 20, 0, 0, 0, 1)
    return header + str(file_path.resolve()).encode("utf-16-le") + b"\x00\x00\x00\x00"


def copy_file_to_clipboard(file_path: Path) -> None:
    """通过 CF_HDROP 将本地 GIF 文件写入系统剪贴板"""
    data = _build_hdrop_bytes(file_path)
    h_global = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not h_global:
        raise RuntimeError("GlobalAlloc 分配剪贴板内存失败")
    ptr = kernel32.GlobalLock(h_global)
    if not ptr:
        kernel32.GlobalFree(h_global)
        raise RuntimeError("GlobalLock 锁定剪贴板内存失败")
    try:
        ctypes.memmove(ptr, data, len(data))
    finally:
        kernel32.GlobalUnlock(h_global)

    for _ in range(5):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.04)
    else:
        kernel32.GlobalFree(h_global)
        raise RuntimeError("无法打开系统剪贴板（可能正被其他程序占用）")

    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_HDROP, h_global):
            kernel32.GlobalFree(h_global)
            raise RuntimeError("SetClipboardData 写入 CF_HDROP 失败")
    finally:
        user32.CloseClipboard()


def _send_keys(events: list[tuple[int, int]]) -> None:
    arr = (INPUT * len(events))()
    for i, (vk, flags) in enumerate(events):
        arr[i].type = INPUT_KEYBOARD
        arr[i].u.ki = KEYBDINPUT(vk, 0, flags, 0, 0)
    sent = user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))
    if sent != len(events):
        raise RuntimeError(f"SendInput 发送按键不完整 ({sent}/{len(events)})")


def _press_ctrl_v() -> None:
    try:
        _send_keys([
            (VK_CONTROL, 0),
            (VK_V, 0),
            (VK_V, KEYEVENTF_KEYUP),
            (VK_CONTROL, KEYEVENTF_KEYUP),
        ])
    except BaseException:
        try:
            _send_keys([(VK_CONTROL, KEYEVENTF_KEYUP)])
        except Exception:
            pass
        raise


def _press_enter() -> None:
    _send_keys([(VK_RETURN, 0), (VK_RETURN, KEYEVENTF_KEYUP)])


def _is_esc_pressed() -> bool:
    return bool(user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000)


def _sleep_interruptible(seconds: float, cancel_event: threading.Event | None) -> bool:
    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end:
        if (cancel_event and cancel_event.is_set()) or _is_esc_pressed():
            return True
        time.sleep(min(0.1, max(0.01, end - time.monotonic())))
    return bool((cancel_event and cancel_event.is_set()) or _is_esc_pressed())


def send_stickers_to_wechat(
    paths: list[Path],
    send_delay: float = config.WECHAT_SEND_DELAY,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[str], None] | None = None,
    on_progress_pct: Callable[[int, int], None] | None = None,
    on_countdown: Callable[[int], None] | None = None,
    on_sent: Callable[[Path], None] | None = None,
) -> int:
    """依次将转换后的表情包粘贴发送到电脑版微信聊天窗口，返回成功数量"""
    emit = on_progress or (lambda msg: logger.info(msg))
    valid_paths = [p for p in paths if p.exists() and p.stat().st_size > 0]
    if not valid_paths:
        emit("没有可发送的有效表情文件")
        return 0

    hwnd = find_wechat_window()
    if not hwnd:
        raise RuntimeError("未找到电脑版微信窗口！请先打开电脑微信并进入目标聊天窗口。")

    focus_wechat_window(hwnd)
    emit("已聚焦电脑版微信，请确认当前停在目标聊天窗口（推荐「文件传输助手」）")
    emit("提示：发送期间可随时点击「停止」按钮或按 ESC 键立即中断")

    for remaining in (3, 2, 1):
        if on_countdown:
            on_countdown(remaining)
        emit(f"倒计时 {remaining} 秒后开始发送，请勿操作鼠标和键盘")
        if _sleep_interruptible(1.0, cancel_event):
            emit("发送已取消")
            return 0

    total = len(valid_paths)
    sent_count = 0
    stopped = False

    def _check_focus() -> bool:
        if user32.GetForegroundWindow() != hwnd:
            emit("微信窗口失去焦点，已安全中止发送，避免误发到其他窗口")
            return False
        return True

    for idx, path in enumerate(valid_paths, start=1):
        if (cancel_event and cancel_event.is_set()) or _is_esc_pressed():
            emit(f"发送已停止（已发送 {sent_count}/{total}）")
            stopped = True
            break

        if not focus_wechat_window(hwnd):
            emit("微信窗口失去焦点，已安全中止发送，避免误发到其他窗口")
            stopped = True
            break

        try:
            copy_file_to_clipboard(path)
            if _sleep_interruptible(0.12, cancel_event):
                emit(f"发送已停止（已发送 {sent_count}/{total}）")
                stopped = True
                break
            if not _check_focus():
                stopped = True
                break

            _press_ctrl_v()
            if _sleep_interruptible(0.25, cancel_event):
                emit(f"发送已停止（已发送 {sent_count}/{total}）")
                stopped = True
                break
            if not _check_focus():
                stopped = True
                break

            _press_enter()
            sent_count += 1
            if on_sent:
                on_sent(path)
            emit(f"[{idx}/{total}] 已发送: {path.name}")
        except Exception as e:
            emit(f"[{idx}/{total}] 发送失败 {path.name}: {e}")

        if on_progress_pct:
            on_progress_pct(idx, total)

        if idx < total and _sleep_interruptible(send_delay, cancel_event):
            emit(f"发送已停止（已发送 {sent_count}/{total}）")
            stopped = True
            break

    if not stopped:
        emit(f"发送完成: 共 {sent_count}/{total} 个表情包！请在电脑微信聊天窗口右键表情 →「添加到表情」")
    return sent_count
