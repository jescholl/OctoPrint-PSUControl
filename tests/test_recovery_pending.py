"""Not connecting while another plugin says an interrupted print may still be resumed."""

import logging

import pytest

from conftest import gcode
from octoprint_psucontrol import PSUControl

CLOSED_STATES = ("Closed", "Offline")


class StubPluginManager:
    def __init__(self, **plugins):
        self.enabled_plugins = plugins

    def get_helpers(self, name, *helpers):
        return {k: v for k, v in self.enabled_plugins[name].items() if k in helpers}


def fail():
    raise RuntimeError("broken helper")


@pytest.mark.parametrize("plugins, pending", [
    (dict(), False),
    (dict(other=dict(something_else=lambda: True)), False),
    (dict(panic=dict(print_recovery_pending=lambda: False)), False),
    (dict(panic=dict(print_recovery_pending=lambda: True)), True),
    (dict(a=dict(print_recovery_pending=lambda: False), b=dict(print_recovery_pending=lambda: True)), True),
    (dict(panic=dict(print_recovery_pending=fail)), True),  # can't tell, so leave the printer alone
])
def test_any_plugin_can_report_a_pending_recovery(plugins, pending):
    plugin = PSUControl()
    plugin._logger = logging.getLogger("test")
    plugin._plugin_manager = StubPluginManager(**plugins)

    assert plugin._print_recovery_pending() is pending


def test_power_on_connects_only_once_the_recovery_is_dealt_with(make_env):
    env = make_env()
    env.recovery_flag.touch()

    env.psu("turnPSUOn")
    assert env.wait_for(lambda: "An interrupted print may still be resumed" in env.log_text(), timeout=20), env.diagnostics()
    env.wait_for(lambda: False, timeout=4)
    assert env.psu_on
    assert env.printer_state() in CLOSED_STATES

    env.recovery_flag.unlink()
    env.psu("turnPSUOff")
    env.psu("turnPSUOn")
    assert env.wait_for(lambda: env.printer_state() == "Operational", timeout=30), env.diagnostics()


def test_upload_and_print_leaves_an_interrupted_print_alone(make_env):
    env = make_env()
    env.recovery_flag.touch()

    assert env.upload("over.gcode", gcode(60)).status_code == 201
    assert env.wait_for(lambda: "Not starting over.gcode" in env.log_text(), timeout=20), env.diagnostics()
    env.wait_for(lambda: False, timeout=6)
    assert not env.psu_on
    assert env.started_count("over.gcode") == 0

    # Dealing with it later must not start the refused print.
    env.recovery_flag.unlink()
    env.psu("turnPSUOn")
    assert env.wait_for(lambda: env.printer_state() == "Operational", timeout=30), env.diagnostics()
    env.wait_for(lambda: False, timeout=4)
    assert env.started_count("over.gcode") == 0
