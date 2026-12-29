# OctoPrint PSU Control
This OctoPrint plugin controls an ATX/AUX power supply to help reduce power consumption and noise when the printer is not in use.

Power supply can be automatically switched on when user specified commands are sent to the printer and/or switched off when idle.

Supports Commands (G-Code or System) or GPIO to switch power supply on/off.

![PSUControl](psucontrol_navbar_settings.png?raw=true)

## About this fork
This is a maintained fork of [kantlivelong/OctoPrint-PSUControl](https://github.com/kantlivelong/OctoPrint-PSUControl), which has had no code changes since 2021. It is released under the same license (AGPL-3.0) and was modified from upstream version 1.0.6 in September 2026; the commit history has the details. The plugin identifier, settings and sub-plugin API are unchanged, so existing configuration and sub-plugins keep working.

What is different from 1.0.6:

- **"Upload and Print" starts the print when the printer is off.** With *Turn on, connect and start printing after an API upload* enabled, uploading a file with the print option (a slicer's "Upload and Print", for example) powers the printer on, connects, waits for it, and starts the job. Upstream only powered the printer on: OctoPrint decides whether to start a print at the moment the upload arrives, while the printer is still connecting, and silently drops the request. The upload now returns immediately instead of holding the slicer's connection open, and a request that cannot be honoured (the printer never came up, the PSU was switched off meanwhile, another print is running) is dropped rather than started later.
- **New settings:** *Connect Timeout*, and *Post Connect Delay* for printers that are not ready for a few seconds after they connect. Prusa printers, for example, restart when the serial port opens; a delay of 5-8 seconds is a reasonable start.
- **Ignore Heaters** for idle power-off, for printers that report a heater that cannot be switched off or never cools (the Prusa MK4 heatbreak sensor, `X`).
- **Stale temperatures are refreshed.** With temperature autoreport, OctoPrint stops polling, so a printer reset it doesn't notice leaves its temperatures frozen and idle power-off waiting on a "hot" heater forever. When no print is active and no temperature has arrived for `staleTemperatureTimeout` minutes (default 5, `0` disables), the plugin sends `M105` and, where OctoPrint itself would, `M155` with OctoPrint's own autoreport interval (10 s if that can't be read). Idle power-off also gives up waiting for heaters after `idleTimeoutMaxWait` minutes (default 60, `0` waits forever) and switches off anyway. `staleTemperatureTimeout` is set in `config.yaml` under `plugins.psucontrol`; it is not in the settings dialog yet.
- **Power usage for idle power-off (optional).** OctoPrint has no temperatures for a printer it isn't connected to, so idle power-off treats it as cold and switches it off straight away. With a *Power Usage Command* that prints the printer's draw in watts (from a smart plug, for example), it is only switched off once the draw has stayed below *Low Power Usage* for *Low For* minutes, or after *Maximum Wait*. A command that fails, times out or prints anything but a number counts as unknown, never as low; make it fail when the reading is out of date.
- **A print stuck in its end G-code doesn't keep the power on.** If a command after the last move never completes (a failed MMU filament unload, for example), OctoPrint reports the print as running forever. When the idle timeout passes and the rest of the file has no moves, tool changes, waits or unknown commands, the print counts as finished and idle power-off goes ahead. OctoPrint then reports that print as failed, because it never completed. A print stuck any earlier still keeps the power on.
- **A paused print that went cold doesn't keep the power on.** Some firmware switches the heaters off by itself during a long pause it doesn't know about (Prusa's safety timer, after 30 minutes), and the part then usually comes loose. If the bed was heated when the print paused, and every heater is now off and at or below the idle *Wait Temperature*, the print is cancelled and idle power-off goes ahead. While paused, this is checked once per idle timeout. A pause that keeps the bed hot, a print that never heated the bed, or temperatures that are out of date keep the power on.
- **A missed idle power-off is tried again.** If the PSU is still sensed as on after an idle power-off, a warning is logged and the idle countdown starts again. Needs a sensing method other than *Internal*.
- **An interrupted print is left alone.** Connecting restarts some printers, which can spoil a power-loss recovery held by their firmware. While another plugin's `print_recovery_pending` helper reports that a print may still be resumed (octoprint-power-panic has one), this plugin doesn't connect on power-on and refuses "Upload and Print".
- **API and templates** are protected and auto-escaped, which OctoPrint 1.11 warns will become mandatory. OctoPrint 1.4 or newer is required.
- **Tests:** `tests/` runs a real OctoPrint with a virtual printer against the plugin. It is run against OctoPrint 1.11.8 and 2.0.0rc5.

Several of these changes were worked out by others in forks and pull requests that upstream never merged: oerkel47 (the upload, connect and print flow, and OctoPrint 2.0 preparation), Gifford47 (cancelling pending work when the PSU is switched off), and oxivanisher and tlachmann (ignoring heaters). Thank you.

Bugs and requests for this fork go to this repository's issues. The Support and Feature Requests links at the bottom belong to the original project.

To run the tests, in a virtualenv that has OctoPrint installed:

    pip install -e . --no-build-isolation -r tests/requirements.txt
    pytest tests

CI runs them for every pull request, on OctoPrint 1.11.8 and 2.0.0rc5. **Releases are automatic**: bump `plugin_version` in `setup.py` and merge to the default branch. Once the tests pass, tag `v<version>` and a GitHub release with the built packages are published. Install one with `pip install https://github.com/jescholl/OctoPrint-PSUControl/archive/refs/tags/v<version>.zip`.
 
 
## Setup
Install the plugin using Plugin Manager from Settings
 
## Settings
See the [Wiki](https://github.com/kantlivelong/OctoPrint-PSUControl/wiki/Settings)
 
## Troubleshooting
See the [Wiki](https://github.com/kantlivelong/OctoPrint-PSUControl/wiki/Troubleshooting)

## API
See the [Wiki](https://github.com/kantlivelong/OctoPrint-PSUControl/wiki/API)

## Support
Help can be found at the [OctoPrint Community Forums](https://community.octoprint.org)

## Feature Requests
[![Feature Requests](https://feathub.com/kantlivelong/OctoPrint-PSUControl?format=svg)](https://feathub.com/kantlivelong/OctoPrint-PSUControl)
