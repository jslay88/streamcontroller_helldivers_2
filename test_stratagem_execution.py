import importlib
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call, patch

from evdev import ecodes


def load_actions():
    """Load this checkout with stand-ins for StreamController's UI imports."""
    package = ModuleType("net_jslay_helldivers_2")
    package.__path__ = [str(Path(__file__).resolve().parent)]
    modules = {
        package.__name__: package,
        "src.backend.PluginManager.ActionHolder": SimpleNamespace(ActionHolder=object),
        "src.backend.PluginManager.PluginBase": SimpleNamespace(PluginBase=object),
        "src.backend.PluginManager.InputBases": SimpleNamespace(KeyAction=object),
        "gi": Mock(),
        "gi.repository": SimpleNamespace(Gtk=Mock(), Adw=Mock(PreferencesRow=object)),
        "loguru": SimpleNamespace(logger=Mock()),
    }
    with patch.dict(sys.modules, modules):
        main = importlib.import_module(f"{package.__name__}.main")
        execution = importlib.import_module(f"{package.__name__}.stratagem_execution")
    return main, execution


main, execution = load_actions()


class RecordingInput:
    def __init__(self):
        self.events = []

    def write(self, kind, code, value):
        if kind != ecodes.EV_KEY:
            raise AssertionError(f"unexpected event type {kind}")
        self.events.append((code, value))

    def syn(self):
        self.events.append("sync")


CTRL, UP, DOWN = ecodes.KEY_LEFTCTRL, ecodes.KEY_UP, ecodes.KEY_DOWN


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.plugin = main.HellDiversPlugin.__new__(main.HellDiversPlugin)
        self.device = self.plugin.ui = RecordingInput()
        self.plugin.input_lock = threading.Lock()
        self.plugin.executing = self.plugin.hero_mode = False
        self.settings = {}
        self.plugin.get_settings = lambda: self.settings
        self.sleep = self.enterContext(patch.object(execution, "sleep"))

    def run_sequence(self, sequence):
        result = execution.execute_stratagem(self.plugin, "Test", sequence)
        self.assertFalse(self.plugin.executing)
        self.assertFalse(self.plugin.input_lock.locked())
        return result

    def assert_events(self, *keys):
        self.assertEqual(self.device.events, [item for key in keys for item in (key, "sync")])

    def test_arrows_with_held_modifier(self):
        self.assertTrue(self.run_sequence(("UP", "DOWN", "LEFT", "RIGHT")))
        self.assert_events((CTRL, 1), (UP, 1), (UP, 0), (DOWN, 1), (DOWN, 0),
                           (105, 1), (105, 0), (106, 1), (106, 0), (CTRL, 0))
        self.assertEqual(self.sleep.call_args_list, [call(0.03)] * 10)

    def test_wasd_with_tapped_modifier(self):
        self.settings.update(direction_key_layout="wasd", hold_modifier=False,
                             modifier_key="KEY_RIGHTALT", key_delay=0.12)
        self.assertTrue(self.run_sequence(["UP", "DOWN", "LEFT", "RIGHT"]))
        self.assert_events((100, 1), (100, 0), (17, 1), (17, 0), (31, 1), (31, 0),
                           (30, 1), (30, 0), (32, 1), (32, 0))
        self.assertEqual(self.sleep.call_args_list, [call(0.12)] * 10)

    def test_mid_press_changes_apply_on_next_press(self):
        sequence = ["UP", "DOWN"]
        next_device = RecordingInput()

        def change_settings(_):
            sequence[:] = ["LEFT"]
            self.plugin.ui = next_device
            self.plugin.hero_mode = True
            self.settings.update(direction_key_layout="wasd", key_delay=0.17)

        self.sleep.side_effect = change_settings
        self.assertTrue(self.run_sequence(sequence))
        self.assert_events((CTRL, 1), (UP, 1), (UP, 0), (DOWN, 1), (DOWN, 0), (CTRL, 0))
        self.assertEqual(self.sleep.call_args_list, [call(0.03)] * 6)
        self.assertEqual(next_device.events, [])
        self.assertTrue(self.run_sequence(sequence))
        self.assertEqual(next_device.events, [(30, 1), "sync", (30, 0), "sync"])
        self.assertEqual(self.sleep.call_args_list[-2:], [call(0.17)] * 2)

    def test_invalid_sequences_emit_nothing(self):
        for sequence in ([], None, "UP", ["UP", "INVALID"], ["up"], [["UP"]]):
            with self.subTest(sequence=sequence):
                self.assertFalse(self.run_sequence(sequence))
                self.assert_events()
        self.assertTrue(self.run_sequence(["UP"]))

    def test_missing_device_and_failing_settings_allow_retry(self):
        self.plugin.ui = None
        self.assertFalse(self.run_sequence(["UP"]))
        self.plugin.ui = self.device
        with patch.object(self.plugin, "get_key_delay", side_effect=ValueError("settings")):
            self.assertFalse(self.run_sequence(["UP"]))
        self.assert_events()
        self.assertTrue(self.run_sequence(["UP"]))

    def test_failed_writes_and_syncs_release_every_outstanding_key(self):
        # Fail before a write/sync returns. A write may already have reached the device.
        sequence = [(CTRL, 1), (UP, 1), (UP, 0), (CTRL, 0)]
        cleanup = [[(CTRL, 0)], [(UP, 0), (CTRL, 0)], [(UP, 0), (CTRL, 0)], [(CTRL, 0)]]
        for index, releases in enumerate(cleanup):
            for method in ("write", "syn"):
                with self.subTest(index=index, method=method):
                    self.device.events.clear()
                    original = getattr(self.device, method)
                    attempts = 0

                    def fail_once(*args):
                        nonlocal attempts
                        original(*args)
                        attempts += 1
                        if attempts == index + 1:
                            raise OSError("device failure")

                    with patch.object(self.device, method, fail_once):
                        self.assertFalse(self.run_sequence(["UP"]))
                    expected = [item for key in sequence[:index] for item in (key, "sync")]
                    expected.append(sequence[index])
                    if method == "syn":
                        expected.append("sync")
                    expected.extend(item for key in releases for item in (key, "sync"))
                    self.assertEqual(self.device.events, expected)
                    self.assertTrue(self.run_sequence(["UP"]))

    def test_persistent_direction_release_failure_still_releases_modifier(self):
        write = self.device.write

        def broken_release(kind, code, value):
            write(kind, code, value)
            if (code, value) == (UP, 0):
                raise OSError("device unavailable")

        with patch.object(self.device, "write", broken_release):
            self.assertFalse(self.run_sequence(["UP"]))
        self.assertEqual(self.device.events, [
            (CTRL, 1), "sync", (UP, 1), "sync", (UP, 0), (UP, 0), (CTRL, 0), "sync",
        ])
        self.assertTrue(self.run_sequence(["UP"]))

    def test_busy_helper_returns_false_and_preserves_owner(self):
        with self.plugin.input_lock:
            self.plugin.executing = True
            self.assertFalse(execution.execute_stratagem(self.plugin, "Test", ["UP"]))
            self.assertTrue(self.plugin.executing)
            self.assertTrue(self.plugin.input_lock.locked())
            self.assert_events()

    def test_overlapping_ordinary_and_custom_callbacks(self):
        ordinary = main.StratagemButton.__new__(main.StratagemButton)
        ordinary.stratagem_key, ordinary.stratagem = "Test", ["UP"]
        custom = main.CustomStratagemButton.__new__(main.CustomStratagemButton)
        custom.get_settings = lambda: {"name": "Custom", "sequence": ["DOWN"]}
        ordinary.plugin_base = custom.plugin_base = self.plugin
        self.plugin.hero_mode = True
        entered, resume = threading.Event(), threading.Event()

        def pause(_):
            entered.set()
            if not resume.wait(3):
                raise TimeoutError("owner did not resume")

        self.sleep.side_effect = pause
        with ThreadPoolExecutor(1) as pool:
            owner = pool.submit(ordinary.on_key_down)
            try:
                self.assertTrue(entered.wait(3))
                self.assertIsNone(custom.on_key_down())
                self.assertTrue(self.plugin.executing)
                self.assertTrue(self.plugin.input_lock.locked())
                self.assert_events((UP, 1))
            finally:
                resume.set()
            self.assertIsNone(owner.result(timeout=3))
        self.assertIsNone(custom.on_key_down())
        self.assert_events((UP, 1), (UP, 0), (DOWN, 1), (DOWN, 0))

    def test_custom_settings_error_emits_nothing_and_allows_retry(self):
        custom = main.CustomStratagemButton.__new__(main.CustomStratagemButton)
        custom.plugin_base = self.plugin
        custom.get_settings = Mock(side_effect=ValueError("settings"))
        self.assertIsNone(custom.on_key_down())
        self.assert_events()
        custom.get_settings = lambda: {"sequence": ["UP"]}
        self.assertIsNone(custom.on_key_down())
        self.assert_events((CTRL, 1), (UP, 1), (UP, 0), (CTRL, 0))
