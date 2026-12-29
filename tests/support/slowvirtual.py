# coding=utf-8
"""Test-support plugin: a virtual printer that takes a while to answer.

OctoPrint's bundled virtual printer is Operational almost instantly, which hides
the race this test-suite exists for: with a real printer, opening the serial
port and getting through the handshake takes about a second, during which
``printer.is_operational()`` is still False.

The ``octoprint.comm.transport.serial.factory`` hook runs inside OctoPrint's
connect thread, so sleeping there reproduces that window faithfully. The actual
serial object is then supplied by the bundled virtual printer.

It also understands one test-only command, ``M9155``: the printer stops autoreporting
temperatures without OctoPrint seeing an ``M155``, which is the state a printer reset leaves
behind when OctoPrint misses the reset's "start" line.

``M702`` (filament unload) never completes: the printer stops answering and only reports that it waits for a person,
as a Prusa MMU does after a failed unload.
"""

import os
import threading
import time

import octoprint.plugin

PORT = "SLOWVIRTUAL"

__plugin_name__ = "Slow Virtual Printer (test support)"
__plugin_pythoncompat__ = ">=3.7,<4"


def _factory(comm_instance, port, baudrate, read_timeout, *args, **kwargs):
    if port != PORT:
        return None

    time.sleep(float(os.environ.get("SLOWVIRTUAL_CONNECT_DELAY", "1.5")))

    info = octoprint.plugin.plugin_manager().get_plugin_info("virtual_printer")
    printer = info.implementation.virtual_printer_factory(comm_instance, "VIRTUAL", baudrate, read_timeout)

    write = printer.write
    stuck = threading.Event()

    def write_with_forget_autoreport(data):
        if b"M9155" in data and printer._temperature_reporter is not None:
            printer._temperature_reporter.cancel()
            printer._temperature_reporter = None
        if stuck.is_set():
            return len(data)
        if b"M702" in data:
            stuck.set()
            printer._sendWait = False  # OctoPrint takes a "wait" as permission to go on
            threading.Thread(target=wait_for_user, daemon=True).start()
            return len(data)
        return write(data)

    def wait_for_user():
        while printer.outgoing is not None:
            printer._send("echo:busy: paused for user")
            time.sleep(1)

    printer.write = write_with_forget_autoreport
    return printer


def _port_names(*args, **kwargs):
    return [PORT]


__plugin_hooks__ = {
    "octoprint.comm.transport.serial.factory": _factory,
    "octoprint.comm.transport.serial.additional_port_names": _port_names,
}
