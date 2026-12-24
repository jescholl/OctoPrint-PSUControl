"""Idle power-off of a disconnected printer by its power usage, in a real OctoPrint.

Times are in minutes in the settings, so 0.05 is 3 seconds.
"""


def test_a_disconnected_printer_is_only_powered_off_once_its_usage_drops(make_env, tmp_path):
    watts = tmp_path / "watts"
    watts.write_text("230\n")
    env = make_env(
        powerOffWhenIdle=True, idleTimeout=0, idlePowerWait=0,
        powerUsageCommand="cat %s" % watts,
    )
    env.flag.touch()  # switched on elsewhere, so OctoPrint stays disconnected

    assert env.wait_for(lambda: "Checking its power usage" in env.log_text(), timeout=20), env.diagnostics()
    env.wait_for(lambda: False, timeout=5)
    assert env.psu_on, "powered off while drawing 230W"

    watts.write_text("11.8\n")
    assert env.wait_for(lambda: not env.psu_on, timeout=25), env.diagnostics()
    assert "Power usage has stayed below" in env.log_text()


def test_connecting_calls_the_wait_off(make_env):
    env = make_env(
        powerOffWhenIdle=True, idleTimeout=0, idleTimeoutMaxWait=0.5,
        powerUsageCommand="echo 230",
    )
    env.flag.touch()
    assert env.wait_for(lambda: "Checking its power usage" in env.log_text(), timeout=20), env.diagnostics()

    env.connect_printer()
    assert env.wait_for(lambda: "Aborted PSU shut down." in env.log_text(), timeout=20), env.diagnostics()
    # From here the usual check applies: connected, idle and cold.
    assert env.wait_for(lambda: "Heaters below temperature" in env.log_text(), timeout=20), env.diagnostics()
    assert env.wait_for(lambda: not env.psu_on, timeout=10)
    assert "Shutting off PSU anyway" not in env.log_text()
