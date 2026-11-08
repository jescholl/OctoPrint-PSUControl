"""Refreshing stale temperatures while no print is active, with stubs (no OctoPrint server needed)."""

import logging
import time

import pytest
from octoprint.events import Events

import octoprint_psucontrol
from octoprint_psucontrol import PSUControl, REFRESH_TEMPERATURE_TAG

STALE = 5 * 60  # the default staleTemperatureTimeout, in seconds


class StubPrinter:
    def __init__(self, ready=True):
        self.ready = ready
        self.sent = []

    def is_ready(self):
        return self.ready

    def commands(self, command, tags=None):
        self.sent.append((command, tags))


class StubSettings:
    """Answers global_get from a flat {path tuple: value} map, like OctoPrint's merged settings."""

    def __init__(self, values):
        self.values = values

    def global_get(self, path):
        value = self.values[tuple(path)]
        if isinstance(value, Exception):
            raise value
        return value


def serial_path(*path):
    if octoprint_psucontrol.OCTOPRINT_MAJOR >= 2:
        return ("plugins", "serial_connector") + path
    return ("serial",) + path


def make_plugin(interval=7, autoreport_allowed=True, firmware_autoreports=True, ready=True, age=STALE + 1):
    plugin = PSUControl()
    plugin._logger = logging.getLogger("test")
    plugin._printer = StubPrinter(ready)
    plugin._settings = StubSettings({
        serial_path("timeout", "temperatureAutoreport"): interval,
        serial_path("capabilities", "autoreport_temp"): autoreport_allowed,
    })
    plugin.config = dict(staleTemperatureTimeout=5.0)
    if firmware_autoreports:
        plugin.hook_firmware_capability(None, "AUTOREPORT_TEMP", True, {})
    plugin._last_temperature_report = time.monotonic() - age
    return plugin


def sent(plugin):
    return [command for command, _ in plugin._printer.sent]


def test_stale_idle_printer_gets_a_reading_and_autoreport_at_octoprints_interval():
    plugin = make_plugin(interval=7)

    assert plugin._refresh_stale_temperatures() is True
    assert sent(plugin) == ["M105", "M155 S7"]
    assert all(REFRESH_TEMPERATURE_TAG in tags for _, tags in plugin._printer.sent)


def test_interval_is_converted_the_way_octoprint_does():
    plugin = make_plugin(interval="3.0")  # OctoPrint stores it as a float; M155 takes an integer

    plugin._refresh_stale_temperatures()
    assert sent(plugin) == ["M105", "M155 S3"]


@pytest.mark.parametrize("interval", [None, "not a number", -1, KeyError("no such setting")])
def test_interval_falls_back_to_10s_when_it_cannot_be_read(interval):
    plugin = make_plugin(interval=interval)

    plugin._refresh_stale_temperatures()
    assert sent(plugin) == ["M105", "M155 S10"]


def test_temperatures_younger_than_the_timeout_are_left_alone():
    plugin = make_plugin(age=STALE - 10)

    assert plugin._refresh_stale_temperatures() is False
    assert sent(plugin) == []


def test_nothing_is_sent_while_a_print_is_active():
    plugin = make_plugin(ready=False)  # printing, paused, pausing, cancelling or disconnected

    assert plugin._refresh_stale_temperatures() is False
    assert sent(plugin) == []


def test_a_timeout_of_zero_disables_the_refresh():
    plugin = make_plugin()
    plugin.config["staleTemperatureTimeout"] = 0

    assert plugin._refresh_stale_temperatures() is False
    assert sent(plugin) == []


def test_no_m155_when_the_firmware_did_not_report_autoreport_support():
    plugin = make_plugin(firmware_autoreports=False)

    plugin._refresh_stale_temperatures()
    assert sent(plugin) == ["M105"]


def test_no_m155_when_octoprint_is_set_not_to_use_autoreport():
    plugin = make_plugin(autoreport_allowed=False)

    plugin._refresh_stale_temperatures()
    assert sent(plugin) == ["M105"]


def test_a_disconnect_forgets_the_firmware_capability():
    plugin = make_plugin()
    plugin.on_event(Events.DISCONNECTED, {})
    plugin.on_event(Events.CONNECTED, {})
    plugin._last_temperature_report = time.monotonic() - STALE - 1

    plugin._refresh_stale_temperatures()
    assert sent(plugin) == ["M105"]


def test_a_refresh_is_sent_at_most_once_per_timeout():
    plugin = make_plugin()

    assert plugin._refresh_stale_temperatures() is True
    assert plugin._refresh_stale_temperatures() is False
    assert len(plugin._printer.sent) == 2

    # Still no report a whole timeout later: try again.
    plugin._last_temperature_refresh -= STALE + 1
    assert plugin._refresh_stale_temperatures() is True
    assert len(plugin._printer.sent) == 4


def test_a_temperature_report_makes_the_readings_fresh_again():
    plugin = make_plugin()
    parsed = {"T0": (21.0, 0.0)}

    assert plugin.hook_temperatures_received(None, parsed) is parsed
    assert plugin._refresh_stale_temperatures() is False


def test_connecting_does_not_count_the_time_disconnected_as_stale():
    plugin = make_plugin()
    plugin.on_event(Events.CONNECTED, {})

    assert plugin._refresh_stale_temperatures() is False


def make_queuing_plugin():
    plugin = make_plugin()
    plugin.config.update(enablePseudoOnOff=False, autoOn=False, powerOffWhenIdle=True)
    plugin.isPSUOn = True
    plugin._idleIgnoreCommandsArray = ["M105"]
    plugin.resets = 0

    def reset():
        plugin.resets += 1

    plugin._reset_idle_timer = reset
    plugin._waitForHeaters = True
    return plugin


def test_refresh_commands_are_not_activity():
    plugin = make_queuing_plugin()

    plugin.hook_gcode_queuing(None, "queuing", "M155 S2", None, "M155", tags={REFRESH_TEMPERATURE_TAG})

    assert plugin._waitForHeaters is True  # the idle power-off keeps going
    assert plugin.resets == 0


def test_the_same_command_from_anyone_else_is_activity():
    plugin = make_queuing_plugin()

    plugin.hook_gcode_queuing(None, "queuing", "M155 S2", None, "M155", tags={"trigger:printer.commands"})

    assert plugin._waitForHeaters is False
    assert plugin.resets == 1
