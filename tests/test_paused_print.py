"""A paused print whose heaters went off and cooled down doesn't keep the PSU on."""

import logging
import time

import pytest
from octoprint.events import Events

import octoprint_psucontrol
from octoprint_psucontrol import PSUControl

HOT = {"tool0": {"actual": 205, "target": 205}, "bed": {"actual": 60, "target": 60}, "A": {"actual": 40, "target": None}}
COLD = {"tool0": {"actual": 19, "target": 0}, "bed": {"actual": 19, "target": 0}, "A": {"actual": 90, "target": None}}


class StubPrinter:
    def __init__(self):
        self.temperatures = HOT
        self.paused = True
        self.cancelled = False
        self.cancel_completes = True

    def cancel_print(self, tags=None):
        self.cancelled = True

    def is_cancelling(self):
        return self.cancelled and not self.cancel_completes

    def get_current_temperatures(self):
        return self.temperatures

    def is_paused(self):
        return self.paused

    def is_printing(self):
        return not self.paused


@pytest.fixture
def plugin():
    plugin = PSUControl()
    plugin._logger = logging.getLogger("test")
    plugin.config = plugin.get_settings_defaults()
    plugin.config["powerOffWhenIdle"] = True
    plugin._printer = StubPrinter()
    plugin.offs, plugin.timer_starts = [], []
    plugin._switch_off_when_idle = lambda: plugin.offs.append(plugin._printer.cancelled)
    plugin._start_idle_timer = lambda: plugin.timer_starts.append(True)
    return plugin


def pause(plugin, temperatures=HOT):
    plugin._printer.temperatures = temperatures
    plugin.on_event(Events.PRINT_PAUSED, {})
    plugin.timer_starts.clear()


def powers_off(plugin, temperatures):
    plugin._printer.temperatures = temperatures
    plugin._idle_poweroff()
    # Either it is over, or it has to be checked again later.
    assert bool(plugin.offs) != bool(plugin.timer_starts)
    # Cancelled before the power goes off, and never otherwise.
    assert plugin._printer.cancelled == bool(plugin.offs)
    assert all(plugin.offs)
    return bool(plugin.offs)


def test_a_cold_paused_print_powers_off(plugin):
    pause(plugin)
    assert powers_off(plugin, COLD)


def test_a_cancel_that_never_completes_does_not_keep_the_power_on(plugin, monkeypatch):
    monkeypatch.setattr(octoprint_psucontrol, "CANCEL_TIMEOUT", 1)
    plugin._printer.cancel_completes = False
    pause(plugin)
    start = time.monotonic()
    assert powers_off(plugin, COLD)
    assert time.monotonic() - start >= 1


def test_heaters_that_go_off_after_the_first_check(plugin):
    pause(plugin)
    assert not powers_off(plugin, HOT)
    plugin.timer_starts.clear()
    assert powers_off(plugin, COLD)


@pytest.mark.parametrize("change", [
    dict(bed={"actual": 60, "target": 60}),      # the firmware holds the bed during its own pauses
    dict(bed={"actual": 19, "target": 60}),
    dict(bed={"actual": 51, "target": 0}),       # still cooling
    dict(tool0={"actual": 51, "target": 0}),
    dict(tool0={"actual": 19, "target": 205}),
    dict(tool1={"actual": 19, "target": 170}),
    dict(chamber={"actual": 19, "target": 40}),
    dict(bed={"actual": None, "target": 0}),
    dict(bed={"actual": 19, "target": None}),
])
def test_anything_on_or_warm_keeps_the_power_on(plugin, change):
    pause(plugin)
    assert not powers_off(plugin, dict(COLD, **change))


def test_a_print_that_did_not_heat_the_bed_keeps_the_power_on(plugin):
    pause(plugin, dict(HOT, bed={"actual": 19, "target": 0}))
    assert not powers_off(plugin, COLD)


def test_each_pause_is_judged_on_its_own(plugin):
    pause(plugin)
    pause(plugin, dict(HOT, bed={"actual": 19, "target": 0}))
    assert not powers_off(plugin, COLD)


def test_old_temperatures_keep_the_power_on(plugin):
    pause(plugin)
    plugin._last_temperature_report = time.monotonic() - 61
    assert not powers_off(plugin, COLD)


def test_an_ignored_heater_does_not_count(plugin):
    plugin._idleIgnoreHeatersArray = ["X"]
    pause(plugin)
    assert powers_off(plugin, dict(COLD, X={"actual": 90, "target": 60}))


def test_pausing_starts_an_idle_timer_that_ran_out(plugin):
    plugin.on_event(Events.PRINT_PAUSED, {})
    assert plugin.timer_starts


def test_a_running_print_is_not_affected(plugin):
    pause(plugin)
    plugin._printer.paused = False
    plugin._printer.temperatures = COLD
    plugin._idle_poweroff()
    assert not plugin.offs


# -- in a real OctoPrint. The support printer switches its heaters off by itself, as Prusa's safety timer does. --


@pytest.mark.parametrize("answers", [False, True])
def test_the_firmware_switches_the_heaters_off_during_a_pause(make_env, answers):
    env = make_env(powerOffWhenIdle=True, idleTimeout=1)
    moves = "".join("G1 X%d Y10 F600\n" % (i % 100) for i in range(5000))
    env.upload("part.gcode", ("M140 S45\nG28\n%s S75\n" % ("M9141" if answers else "M9140") + moves).encode())
    assert env.wait_for(lambda: env.printer_state() == "Printing"), env.diagnostics()
    assert env.wait_for(lambda: env.api("GET", "/api/printer").json()["temperature"]["bed"]["target"] == 45), env.diagnostics()
    assert env.api("POST", "/api/job", json={"command": "pause", "action": "pause"}).status_code == 204
    assert env.wait_for(lambda: env.printer_state() == "Paused"), env.diagnostics()

    time.sleep(65)  # past the first idle timeout, with the bed still on
    assert env.psu_on, env.diagnostics()
    assert env.printer_state() == "Paused"

    assert env.wait_for(lambda: not env.psu_on, timeout=120), env.diagnostics()
    assert "heaters were switched off and have cooled down" in env.log_text()
    assert ("did not answer the cancel" in env.log_text()) is not answers

    # OctoPrint knows the print is over.
    def failures():
        return env.api("GET", "/api/files/local/part.gcode").json().get("prints", {}).get("failure")

    assert env.wait_for(lambda: failures() == 1), env.diagnostics()
    assert env.wait_for(lambda: env.printer_state() in ("Closed", "Offline"), timeout=30), env.diagnostics()
