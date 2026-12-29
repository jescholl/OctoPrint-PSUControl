"""A print stuck in its end G-code (a failed filament unload) doesn't keep the PSU on."""

import logging
import time

import pytest

from octoprint_psucontrol import PSUControl, end_gcode

# The end of a PrusaSlicer file for an MK3S with MMU, from the unload on.
UNLOAD = "M702 C\n"
AFTER_UNLOAD = """
G4 ; wait
M221 S100 ; reset flow
M900 K0 ; reset LA
M907 E538 ; reset extruder motor current
M104 S0 ; turn off temperature
M84 ; disable motors
M73 P100 R0
; max_layer_z = 12.8
; prusaslicer_config = begin
; end_gcode = G1 X0 Y210\\nT0
"""


@pytest.mark.parametrize("line", ["", "  ", "; G1 X1", "G4", "G4 S0", "M84 ; G1 X1", "m104 s0", "M73 P100 R0", "G92 E0", "M702 C"])
def test_harmless_lines(line):
    assert end_gcode.is_harmless(line)


@pytest.mark.parametrize("line", [
    "G1 X1", "G0 Z5", "G28", "G28 X", "T0", "T1 ; tool", "G4 S30", "G4 P500", "M109 S200", "M190 S60",
    "M600", "M601", "M0", "M1", "M24", "G10", "END_PRINT", "@pause", "M7020", "G1X5", "M104.5",
])
def test_anything_else_is_not(line):
    assert not end_gcode.is_harmless(line)


class StubPrinter:
    def __init__(self, pos, origin="local", printing=True, paused=False):
        self.data = {"job": {"file": {"origin": origin, "path": "part.gcode"}}, "progress": {"filepos": pos}}
        self.printing, self.paused = printing, paused

    def get_current_data(self):
        return self.data

    def is_printing(self):
        return self.printing

    def is_paused(self):
        return self.paused

    def is_operational(self):
        return True


@pytest.fixture
def make_plugin(tmp_path):
    def factory(before="G1 X1 E1\n", stuck_on=UNLOAD, after=AFTER_UNLOAD, sent=True, **printer):
        path = tmp_path / "part.gcode"
        path.write_text(before + stuck_on + after)
        pos = len(before + stuck_on)
        plugin = PSUControl()
        plugin._logger = logging.getLogger("test")
        plugin.config = plugin.get_settings_defaults()
        plugin.config["powerOffWhenIdle"] = True
        plugin._printer = StubPrinter(pos, **printer)
        plugin._file_manager = type("Files", (), {"path_on_disk": staticmethod(lambda origin, name: str(path))})
        plugin.offs = []
        plugin._wait_for_heaters = lambda: True
        plugin._switch_off_when_idle = lambda: plugin.offs.append(True)
        if sent:
            plugin.hook_gcode_sent(None, "sent", stuck_on.strip(), None, None, tags={"source:file", "filepos:%d" % pos, "fileline:2"})
        return plugin

    return factory


def powers_off(plugin):
    plugin._idle_poweroff()
    return bool(plugin.offs)


def test_stuck_after_the_last_move_powers_off(make_plugin):
    assert powers_off(make_plugin())


def test_a_command_without_a_file_position_is_ignored(make_plugin):
    plugin = make_plugin()
    plugin.hook_gcode_sent(None, "sent", "M105", None, "M105", tags={"trigger:poll"})
    plugin.hook_gcode_sent(None, "sent", "M105", None, "M105")
    assert powers_off(plugin)


@pytest.mark.parametrize("case", [
    dict(after=AFTER_UNLOAD + "G1 X1 E1\n"),         # more to print
    dict(after="T1\n" + AFTER_UNLOAD),               # a tool change to come
    dict(stuck_on="T1\n"),                           # the tool change itself is stuck
    dict(stuck_on="G4 S7200\n"),                     # a wait the file asked for
    dict(paused=True),
    dict(paused=True, printing=False),
    dict(origin="sdcard"),
    dict(sent=False),
])
def test_an_active_print_keeps_the_power_on(make_plugin, case):
    assert not powers_off(make_plugin(**case))


def test_a_line_read_but_not_sent_keeps_the_power_on(make_plugin):
    plugin = make_plugin()
    plugin._printer.data["progress"]["filepos"] += 3
    assert not powers_off(plugin)


def test_an_unreadable_file_keeps_the_power_on(make_plugin):
    plugin = make_plugin()
    plugin._file_manager.path_on_disk = lambda origin, name: "/nonexistent/part.gcode"
    assert not powers_off(plugin)


# -- in a real OctoPrint. The support printer never acknowledges M702. -----------------------------


@pytest.mark.parametrize("more_to_print", [False, True])
def test_a_failed_unload(make_env, more_to_print):
    env = make_env(powerOffWhenIdle=True, idleTimeout=1)
    end = "G1 X5 Y5 F6000\n" if more_to_print else ""
    data = "G28\nG90\nG1 X10 Y10 F6000\n" + UNLOAD + AFTER_UNLOAD + end
    env.upload("part.gcode", data.encode())
    assert env.wait_for(lambda: env.started_count("part.gcode") == 1), env.diagnostics()
    assert env.wait_for(lambda: env.printer_state() == "Printing"), env.diagnostics()

    if more_to_print:
        time.sleep(75)  # past the idle timeout
        assert env.psu_on, env.diagnostics()
        assert env.printer_state() == "Printing"
    else:
        assert env.wait_for(lambda: not env.psu_on, timeout=90), env.diagnostics()
        assert "nothing left to print" in env.log_text()
        assert env.wait_for(lambda: env.printer_state() in ("Closed", "Offline"), timeout=30), env.diagnostics()
