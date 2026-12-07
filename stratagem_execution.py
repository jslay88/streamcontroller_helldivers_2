"""Serialized keyboard execution shared by stratagem actions."""

from time import sleep

from evdev import ecodes
from loguru import logger as log

from .key_mapping import get_direction_key


def execute_stratagem(plugin, key, sequence) -> bool:
    """Emit a complete sequence and release outstanding keys after a device error."""
    if not plugin.input_lock.acquire(blocking=False):
        log.debug("Currently executing another stratagem, ignoring {}", key)
        return False

    pressed = []
    success = False
    ui = None
    try:
        plugin.executing = True
        ui = plugin.ui
        if ui is None:
            log.error("UInput unavailable for {}. Check /dev/uinput permissions.", key)
            return False
        if not isinstance(sequence, (list, tuple)) or not sequence:
            log.warning("No valid sequence for stratagem {}", key)
            return False

        # Resolve all directions before opening the menu or sending any input.
        layout = plugin.get_direction_key_layout()
        codes = [
            ecodes.ecodes[get_direction_key(direction, layout)] for direction in tuple(sequence)
        ]
        hero_mode = plugin.hero_mode
        modifier = ecodes.ecodes.get(plugin.get_modifier_key(), ecodes.KEY_LEFTCTRL)
        hold_modifier = plugin.get_hold_modifier()
        delay = plugin.get_key_delay()

        def press(code):
            # A failing write can still have reached the device.
            pressed.append(code)
            ui.write(ecodes.EV_KEY, code, 1)
            ui.syn()
            sleep(delay)

        def release(code):
            ui.write(ecodes.EV_KEY, code, 0)
            ui.syn()
            pressed.remove(code)
            sleep(delay)

        log.info("Execute stratagem {}: {}", key, sequence)
        if not hero_mode:
            press(modifier)
            if not hold_modifier:
                release(modifier)
        for code in codes:
            press(code)
            release(code)
        if not hero_mode and hold_modifier:
            release(modifier)
        success = True
    except Exception:
        log.exception("Error executing stratagem {}", key)
    finally:
        try:
            for code in reversed(pressed):
                try:
                    ui.write(ecodes.EV_KEY, code, 0)
                    ui.syn()
                except Exception:
                    success = False
                    log.exception("Error releasing stratagem key {}", code)
        finally:
            plugin.executing = False
            plugin.input_lock.release()
    return success
