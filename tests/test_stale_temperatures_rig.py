"""A printer reset OctoPrint doesn't notice stops temperature autoreport; PSU Control turns it back on.

OctoPrint only recognises a reset from an exact "start" line. When it misses one (a corrupted
line, an MMU talking over it), the firmware has forgotten M155 while OctoPrint still believes
autoreport is on, so it never polls with M105 and its temperatures freeze. The test printer's
M9155 (support/slowvirtual.py) leaves it in exactly that state. (The virtual printer's own
"!!DEBUG:reset" sends a clean "start", which OctoPrint handles by itself.)
"""

STALE_MINUTES = 0.1  # 6s
WARNING = "No temperature report from the printer"


def test_autoreport_lost_to_an_unnoticed_reset_is_turned_back_on(make_env):
    env = make_env(staleTemperatureTimeout=STALE_MINUTES, powerOffWhenIdle=False,
                   turnOnWhenApiUploadPrint=False, connectOnPowerOn=False)
    env.connect_printer()
    assert env.wait_for(lambda: env.printer_state() == "Operational", timeout=45)
    assert env.wait_for(lambda: "supports temperature autoreporting" in env.log_text(), timeout=30), env.diagnostics()

    # Autoreport keeps the readings fresh: nothing to do.
    env.wait_for(lambda: False, timeout=10)
    assert WARNING not in env.log_text(), env.diagnostics()

    r = env.api("POST", "/api/printer/command", json={"command": "M9155"})
    assert r.status_code == 204, r.text

    assert env.wait_for(lambda: WARNING in env.log_text(), timeout=30), env.diagnostics()
    # OctoPrint's own interval (its default, 2s), not the 10s fallback.
    assert "Sending M105, M155 S2" in env.log_text(), env.diagnostics()

    # With autoreport back on, the readings stay fresh. An M105 alone would go stale again.
    env.wait_for(lambda: False, timeout=25)
    assert env.log_text().count(WARNING) == 1, env.diagnostics()
    assert env.printer_state() == "Operational"
