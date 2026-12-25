"""An idle power-off that the PSU does not follow is noticed and tried again."""

import logging
import threading

import pytest

import octoprint_psucontrol
from octoprint_psucontrol import PSUControl


@pytest.fixture
def make_plugin(monkeypatch):
    monkeypatch.setattr(octoprint_psucontrol, "PSU_OFF_GRACE", 0.3)

    def factory(sensingMethod="SYSTEM"):
        plugin = PSUControl()
        plugin._logger = logging.getLogger("test")
        plugin.isPSUOn = True
        plugin.config = plugin.get_settings_defaults()
        plugin.config.update(sensingMethod=sensingMethod, sensePollingInterval=0)
        plugin.offs = []
        plugin.turn_psu_off = lambda: plugin.offs.append(True)
        plugin.timer_starts = []
        plugin._start_idle_timer = lambda: plugin.timer_starts.append(True)
        return plugin

    return factory


def test_a_psu_that_stays_on_restarts_the_idle_timer(make_plugin, caplog):
    plugin = make_plugin()

    with caplog.at_level(logging.WARNING, logger="test"):
        plugin._switch_off_when_idle()
    assert plugin.offs == [True]
    assert plugin.timer_starts == [True]
    assert "PSU still reported on" in caplog.text


def test_a_psu_that_goes_off_a_little_later_is_left_alone(make_plugin, caplog):
    plugin = make_plugin()

    def sensed_off():
        with plugin._psu_state_polled:
            plugin.isPSUOn = False
            plugin._psu_state_polled.notify_all()

    threading.Timer(0.1, sensed_off).start()
    with caplog.at_level(logging.WARNING, logger="test"):
        plugin._switch_off_when_idle()
    assert plugin.offs == [True]
    assert plugin.timer_starts == []
    assert caplog.text == ""


def test_without_sensing_there_is_nothing_to_check(make_plugin):
    plugin = make_plugin(sensingMethod="INTERNAL")

    plugin._switch_off_when_idle()
    assert plugin.offs == [True]
    assert plugin.timer_starts == []


# -- in a real OctoPrint. The idle time is in whole minutes, so 0: the retry follows at once. -----


@pytest.mark.parametrize("connected", [False, True])
def test_a_missed_off_command_is_sent_again(make_env, tmp_path, connected):
    tries = tmp_path / "tries"
    works = tmp_path / "works"
    env = make_env(
        powerOffWhenIdle=True, idleTimeout=0, idlePowerWait=0,
        powerUsageCommand="echo 11.8",
        offSysCommand="echo off >> %s; test ! -f %s || rm -f %s" % (tries, works, tmp_path / "psu_on"),
    )
    if connected:
        env.connect_printer()
        assert env.wait_for(lambda: env.printer_state() == "Operational"), env.diagnostics()
    env.flag.touch()

    def sent():
        return tries.read_text().count("off") if tries.exists() else 0

    assert env.wait_for(lambda: sent() >= 2, timeout=60), env.diagnostics()
    log = env.log_text()
    assert log.index("Switching PSU Off") < log.index("PSU still reported on") < log.rindex("Switching PSU Off")
    assert ("Heaters below temperature" in log) is connected
    assert env.psu_on

    works.touch()
    assert env.wait_for(lambda: not env.psu_on, timeout=40), env.diagnostics()
    assert env.wait_for(lambda: not env.plugin_thinks_psu_on(), timeout=10)
    count = sent()
    env.wait_for(lambda: False, timeout=25)
    assert sent() == count, "kept switching off a PSU that is off"
