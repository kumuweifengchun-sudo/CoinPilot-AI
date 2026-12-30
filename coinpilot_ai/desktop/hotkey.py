"""Windows 全局快捷键；切换失败时保留原注册，退出时释放。"""

from collections.abc import Callable
import ctypes
from ctypes import wintypes
import sys
from PyQt6.sip import voidptr
from PyQt6.QtCore import QByteArray

from PyQt6.QtCore import QAbstractNativeEventFilter, QCoreApplication, QTimer

from coinpilot_ai.ui.qt import require
from coinpilot_ai.core.config import normalize_hotkey

_MODIFIER_MAP: dict[str, int] = {"Alt": 1, "Ctrl": 2, "Shift": 4, "Win": 8}
_SPECIAL_VK: dict[str, int] = {"Left": 0x25, "Up": 0x26, "Right": 0x27, "Down": 0x28}


class GlobalHotkey(QAbstractNativeEventFilter):
    WM_HOTKEY = 0x0312
    MOD_NOREPEAT = 0x4000

    def __init__(self, callback, api=None):
        super().__init__()
        if api is None:
            if sys.platform != "win32":
                raise ValueError("全局快捷键目前仅支持 Windows。")
            api = ctypes.WinDLL("user32", use_last_error=True)
            api.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
            api.RegisterHotKey.restype = wintypes.BOOL
            api.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
            api.UnregisterHotKey.restype = wintypes.BOOL
        self.api = api
        self.callback = callback
        self.shortcut = None
        self.active_id: int | None = None
        self.extra_bindings: dict[int, Callable[[], None]] = {}
        self._next_extra_id = 0x4360
        self.closed = False
        require(QCoreApplication.instance()).installNativeEventFilter(self)

    @classmethod
    def _parse_parts(cls, parts: list[str]) -> tuple[int, int]:
        if len(parts) < 2:
            raise ValueError("全局快捷键需包含修饰键与主键。")
        modifiers = cls.MOD_NOREPEAT
        for modifier in parts[:-1]:
            if modifier not in _MODIFIER_MAP:
                raise ValueError(f"不支持的修饰键：{modifier}")
            modifiers |= _MODIFIER_MAP[modifier]
        key = parts[-1]
        if key in _SPECIAL_VK:
            virtual_key = _SPECIAL_VK[key]
        elif key.startswith("F") and len(key) > 1 and key[1:].isdigit():
            virtual_key = 0x70 + int(key[1:]) - 1
        elif len(key) == 1:
            virtual_key = ord(key)
        else:
            raise ValueError(f"不支持的快捷键主键：{key}")
        return modifiers, virtual_key

    def change(self, shortcut, persist=lambda: None):
        shortcut = normalize_hotkey(shortcut)
        if shortcut == self.shortcut:
            persist()
            return
        modifiers, virtual_key = self._parse_parts(shortcut.split("+"))
        # 先注册新组合，成功保存后才释放旧组合，避免冲突时失去恢复入口。
        new_id = 0x4357 if self.active_id != 0x4357 else 0x4358
        if not self.api.RegisterHotKey(None, new_id, modifiers, virtual_key):
            raise ValueError(f"快捷键 {shortcut} 无法注册，可能已被其他程序占用，请换一个组合。")
        try:
            persist()
        except Exception:
            self.api.UnregisterHotKey(None, new_id)
            raise
        previous_id = self.active_id
        self.active_id, self.shortcut = new_id, shortcut
        if previous_id is not None:
            self.api.UnregisterHotKey(None, previous_id)

    def register_extra(self, shortcut: str, callback: Callable[[], None]) -> int:
        """注册附加全局快捷键（如 Alt+Left / Alt+Right），退出时随主热键统一释放。"""
        raw_parts = [part.strip().capitalize() for part in shortcut.split("+") if part.strip()]
        modifiers, virtual_key = self._parse_parts(raw_parts)
        binding_id = self._next_extra_id
        self._next_extra_id += 1
        if not self.api.RegisterHotKey(None, binding_id, modifiers, virtual_key):
            raise ValueError(f"快捷键 {shortcut} 无法注册，可能已被其他程序占用。")
        self.extra_bindings[binding_id] = callback
        return binding_id

    # SIP 声明返回 voidptr，Qt 的 Windows 消息处理实际接收整数 LRESULT。
    def nativeEventFilter(self, eventType, message: int | voidptr) -> tuple[bool, int]:  # pyright: ignore[reportIncompatibleMethodOverride]
        event_type = eventType
        if not self.closed and (event_type.data() if isinstance(event_type, QByteArray) else bytes(event_type)) in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == self.WM_HOTKEY:
                if msg.wParam == self.active_id:
                    current_id = self.active_id
                    QTimer.singleShot(0, lambda: self.callback()
                                     if not self.closed and self.active_id == current_id else None)
                    return True, 0
                extra_cb = self.extra_bindings.get(int(msg.wParam))
                if extra_cb is not None:
                    QTimer.singleShot(0, lambda cb=extra_cb: cb() if not self.closed else None)
                    return True, 0
        return False, 0

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.active_id is not None:
            self.api.UnregisterHotKey(None, self.active_id)
            self.active_id = None
        for binding_id in list(self.extra_bindings):
            self.api.UnregisterHotKey(None, binding_id)
        self.extra_bindings.clear()
        require(QCoreApplication.instance()).removeNativeEventFilter(self)
