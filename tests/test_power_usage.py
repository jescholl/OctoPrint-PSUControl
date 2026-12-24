"""Idle power-off of a disconnected printer by its power usage, with stubs (no OctoPrint server needed)."""

import logging
import time

import pytest

import octoprint_psucontrol
from octoprint_psucontrol import PSUControl


class Clock:
    """Stands in for the time module, so minutes of waiting take no time."""

    def __init__(self):
        self.now = 1000.0
        self.on_sleep = lambda: None

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds >= 0
        self.now += max(seconds, 0.001)
        self.on_sleep()


class StubPrinter:
    def __init__(self, operational=False):
        self.operational = operational

    def is_operational(self):
        return self.operational

    def is_printing(self):
        return False

    is_paused = is_printing

    def get_current_temperatures(self):
        return {}


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(octoprint_psucontrol, "time", clock)
    return clock


@pytest.fixture
def make_plugin(clock):
    def factory(usage=lambda minutes: 12.0, operational=False, **config):
        """``usage`` maps the minutes since the idle timeout to a reading in watts, or None."""
        plugin = PSUControl()
        plugin._logger = logging.getLogger("test")
        plugin._printer = StubPrinter(operational)
        plugin.isPSUOn = True
        plugin.config = plugin.get_settings_defaults()
        plugin.config.update(powerOffWhenIdle=True, powerUsageCommand="unused")
        plugin.config.update(config)
        started = clock.now
        plugin.minutes = lambda: (clock.now - started) / 60
        plugin.readings = []

        def read():
            plugin.readings.append(usage(plugin.minutes()))
            return plugin.readings[-1]

        plugin._read_power_usage = read
        plugin.offs = []
        plugin.turn_psu_off = lambda: plugin.offs.append(plugin.minutes())
        plugin.timer_starts = []
        plugin._start_idle_timer = lambda: plugin.timer_starts.append(plugin.minutes())
        return plugin

    return factory


def test_powers_off_once_the_usage_has_stayed_low(make_plugin):
    plugin = make_plugin()

    plugin._idle_poweroff()
    assert plugin.offs == [pytest.approx(15, abs=0.3)]
    assert plugin._waitForHeaters is False


def test_a_heater_cycling_on_starts_the_wait_again(make_plugin):
    plugin = make_plugin(lambda minutes: 250.0 if 9.9 < minutes < 10.2 else 12.0)

    plugin._idle_poweroff()
    assert 250.0 in plugin.readings
    assert plugin.offs == [pytest.approx(25.25, abs=0.5)]


def test_a_reading_at_the_threshold_is_not_low(make_plugin):
    plugin = make_plugin(lambda minutes: 15.0)

    plugin._idle_poweroff()
    assert plugin.offs == [pytest.approx(60, abs=0.1)]


@pytest.mark.parametrize("usage", [None, 40.0])
def test_an_unknown_or_high_usage_waits_for_the_maximum(make_plugin, caplog, usage):
    plugin = make_plugin(lambda minutes: usage)

    with caplog.at_level(logging.WARNING, logger="test"):
        plugin._idle_poweroff()
    assert plugin.offs == [pytest.approx(60, abs=0.1)]
    assert "Shutting off PSU anyway" in caplog.text


def test_a_missing_reading_starts_the_wait_again(make_plugin):
    plugin = make_plugin(lambda minutes: None if 9.9 < minutes < 10.2 else 12.0)

    plugin._idle_poweroff()
    assert plugin.offs == [pytest.approx(25.25, abs=0.5)]


def test_a_maximum_wait_of_zero_never_powers_off_without_a_low_usage(make_plugin, clock):
    plugin = make_plugin(lambda minutes: None, idleTimeoutMaxWait=0)

    def stop_after_a_day():
        if plugin.minutes() > 24 * 60:
            plugin._waitForHeaters = False

    clock.on_sleep = stop_after_a_day
    plugin._idle_poweroff()
    assert plugin.offs == []


@pytest.mark.parametrize("change", [
    dict(_waitForHeaters=False),  # a command was queued
    dict(isPSUOn=False),
    dict(_printer=StubPrinter(operational=True)),  # its temperatures can be read again
])
def test_the_wait_is_called_off_and_the_idle_timer_restarted(make_plugin, clock, change):
    plugin = make_plugin()

    def after_five_minutes():
        if plugin.minutes() > 5:
            clock.on_sleep = lambda: None
            for name, value in change.items():
                setattr(plugin, name, value)

    clock.on_sleep = after_five_minutes
    plugin._idle_poweroff()
    assert plugin.offs == []
    assert plugin.timer_starts == [pytest.approx(5, abs=0.1)]
    assert plugin._waitForHeaters is False


def test_a_change_during_the_last_reading_is_noticed(make_plugin):
    plugin = make_plugin(idlePowerWait=0)

    def read():
        plugin._printer.operational = True
        return 12.0

    plugin._read_power_usage = read
    plugin._idle_poweroff()
    assert plugin.offs == []


def test_a_connected_printer_uses_its_temperatures(make_plugin):
    plugin = make_plugin(operational=True)

    plugin._idle_poweroff()
    assert plugin.readings == []
    assert plugin.offs == [pytest.approx(0, abs=0.1)]


def test_without_the_command_nothing_changes(make_plugin):
    plugin = make_plugin(powerUsageCommand="")

    plugin._idle_poweroff()
    assert plugin.readings == []
    assert plugin.offs == [pytest.approx(0, abs=0.1)]


# -- the command itself, for real ----------------------------------------------------------------


def read(command):
    plugin = PSUControl()
    plugin._logger = logging.getLogger("test")
    plugin.config = dict(powerUsageCommand=command)
    return plugin._read_power_usage()


@pytest.mark.parametrize("command, usage", [("echo 11.8", 11.8), ("echo 0", 0.0), ("printf ' 250\\n'", 250.0)])
def test_the_printed_number_is_the_usage(command, usage):
    assert read(command) == usage


@pytest.mark.parametrize("command", [
    "echo 11.8; exit 1",
    "echo unavailable",
    "true",
    "echo nan",
    "echo inf",
    "echo -5",
    "echo 12 W",
    "no-such-command-here",
])
def test_anything_else_is_unknown(command):
    assert read(command) is None


def test_a_hanging_command_is_unknown(monkeypatch):
    monkeypatch.setattr(octoprint_psucontrol, "POWER_USAGE_COMMAND_TIMEOUT", 0.5)
    started = time.monotonic()

    assert read("echo 5; sleep 20; echo") is None
    assert time.monotonic() - started < 5
