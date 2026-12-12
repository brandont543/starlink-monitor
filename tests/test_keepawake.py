import sys
import types

from app.keepawake import ES_CONTINUOUS, ES_DISPLAY_REQUIRED, ES_SYSTEM_REQUIRED, set_keep_awake


def test_keep_awake_is_a_noop_off_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert set_keep_awake(True) is False
    assert set_keep_awake(False) is False


def test_windows_keep_awake_does_not_force_the_display(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    calls = {}

    class Kernel:
        def SetThreadExecutionState(self, flags):
            calls["flags"] = flags
            return 1

    fake = types.SimpleNamespace(windll=types.SimpleNamespace(kernel32=Kernel()))
    monkeypatch.setitem(sys.modules, "ctypes", fake)
    assert set_keep_awake(True) is True
    assert calls["flags"] == ES_CONTINUOUS | ES_SYSTEM_REQUIRED
    assert calls["flags"] & ES_DISPLAY_REQUIRED == 0
    assert set_keep_awake(False) is True
    assert calls["flags"] == ES_CONTINUOUS
