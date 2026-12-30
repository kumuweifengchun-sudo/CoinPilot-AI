import ctypes
from ctypes import wintypes

import pytest
from PyQt6.QtTest import QTest

from coinpilot_ai.core.config import normalize_hotkey, validate_config
from coinpilot_ai.desktop.hotkey import GlobalHotkey


class FakeAPI:
    def __init__(self):
        self.registrations = {}
        self.fail = False

    def RegisterHotKey(self, hwnd, identifier, modifiers, key):
        if self.fail:
            return False
        self.registrations[identifier] = (modifiers, key)
        return True

    def UnregisterHotKey(self, hwnd, identifier):
        self.registrations.pop(identifier, None)
        return True


@pytest.mark.parametrize("value", ["", "Z", "Shift+Z", "Alt+", "Alt+Alt+Z", "Alt+F25", "Alt+Z, Alt+X"])
def test_invalid_hotkeys(value):
    with pytest.raises(ValueError):
        normalize_hotkey(value)


def test_legacy_hotkey_default_and_normalization():
    assert validate_config({})[0]["hide_hotkey"] == "Alt+Z"
    assert normalize_hotkey(" shift + ctrl + h ") == "Ctrl+Shift+H"
    assert validate_config({"hide_hotkey": "bad"})[0]["hide_hotkey"] == "Alt+Z"


def test_registration_conflict_and_save_failure_keep_old_hotkey(app):
    api = FakeAPI()
    hotkey = GlobalHotkey(lambda: None, api=api)
    try:
        hotkey.change("Alt+Z")
        original = api.registrations.copy()
        api.fail = True
        with pytest.raises(ValueError, match="占用"):
            hotkey.change("Ctrl+H")
        assert api.registrations == original
        api.fail = False
        def fail_save():
            raise PermissionError("保存失败")
        with pytest.raises(PermissionError):
            hotkey.change("Ctrl+H", fail_save)
        assert api.registrations == original
        assert hotkey.shortcut == "Alt+Z"
        hotkey.change("Ctrl+Shift+H")
        assert len(api.registrations) == 1
        assert api.registrations[hotkey.active_id] == (0x4000 | 2 | 4, ord("H"))
    finally:
        hotkey.close()
    assert not api.registrations


def test_native_message_dispatch_and_closed_callbacks(app):
    results = []
    hotkey = GlobalHotkey(lambda: results.append(True), api=FakeAPI())
    hotkey.change("Alt+Z")
    message = wintypes.MSG()
    assert hotkey.active_id is not None
    message.message, message.wParam = 0x0312, hotkey.active_id
    assert hotkey.nativeEventFilter(b"windows_dispatcher_MSG", ctypes.addressof(message)) == (True, 0)
    QTest.qWait(10)
    assert results == [True]
    hotkey.nativeEventFilter(b"windows_dispatcher_MSG", ctypes.addressof(message))
    hotkey.close()
    QTest.qWait(10)
    assert results == [True]


def test_extra_arrow_hotkeys_register_dispatch_and_release(app):
    steps = []
    api = FakeAPI()
    hotkey = GlobalHotkey(lambda: None, api=api)
    try:
        left_id = hotkey.register_extra("Alt+Left", lambda: steps.append(-1))
        right_id = hotkey.register_extra("Alt+Right", lambda: steps.append(1))
        assert api.registrations[left_id] == (0x4000 | 1, 0x25)
        assert api.registrations[right_id] == (0x4000 | 1, 0x27)
        message = wintypes.MSG()
        message.message = 0x0312
        message.wParam = right_id
        assert hotkey.nativeEventFilter(b"windows_dispatcher_MSG", ctypes.addressof(message)) == (True, 0)
        message.wParam = left_id
        assert hotkey.nativeEventFilter(b"windows_dispatcher_MSG", ctypes.addressof(message)) == (True, 0)
        QTest.qWait(10)
        assert steps == [1, -1]
    finally:
        hotkey.close()
    assert not api.registrations
