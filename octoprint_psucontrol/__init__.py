# coding=utf-8
from __future__ import absolute_import

__author__ = "Shawn Bruce <kantlivelong@gmail.com>"
__license__ = "GNU Affero General Public License http://www.gnu.org/licenses/agpl.html"
__copyright__ = "Copyright (C) 2017 Shawn Bruce - Released under terms of the AGPLv3 License"

import octoprint.plugin
from octoprint.events import Events
import math
import time
import subprocess
import tempfile
import threading
import glob
from flask import make_response, jsonify
from flask_babel import gettext
import platform
from octoprint.util import fqfn
from octoprint.settings import valid_boolean_trues
from . import cli
from . import end_gcode

try:
    import periphery
    HAS_GPIO = True
except ModuleNotFoundError:
    HAS_GPIO = False

try:
    KERNEL_VERSION = tuple([int(s) for s in platform.release().split(".")[:2]])
except ValueError:
    KERNEL_VERSION = (0, 0)

SUPPORTS_LINE_BIAS = KERNEL_VERSION >= (5, 5)

try:
    OCTOPRINT_MAJOR = int(octoprint.__version__.split(".")[0])
except (AttributeError, ValueError):
    OCTOPRINT_MAJOR = 1

# Used when OctoPrint's own temperature autoreport interval can't be read.
FALLBACK_AUTOREPORT_INTERVAL = 10
STALE_TEMPERATURE_CHECK_INTERVAL = 15
REFRESH_TEMPERATURE_TAG = "trigger:plugin.psucontrol.refresh_stale_temperatures"

# In seconds.
POWER_USAGE_INTERVAL = 15
POWER_USAGE_COMMAND_TIMEOUT = 30

# How long a switched-off PSU may take to be sensed as off, in seconds, on top of two polls.
PSU_OFF_GRACE = 20

# A paused print is only called cold on temperatures younger than this, in seconds.
PAUSED_TEMPERATURE_MAX_AGE = 60

# How long cancelling a paused print may take before its PSU is switched off anyway, in seconds.
CANCEL_TIMEOUT = 30

# Helper another plugin can offer to say that an interrupted print may still be resumed
# (octoprint-power-panic does).
RECOVERY_PENDING_HELPER = "print_recovery_pending"

from octoprint.access.permissions import Permissions

try:
    from octoprint.util import ResettableTimer
except Exception:
    from .util import ResettableTimer


class PSUControl(octoprint.plugin.StartupPlugin,
                 octoprint.plugin.TemplatePlugin,
                 octoprint.plugin.AssetPlugin,
                 octoprint.plugin.SettingsPlugin,
                 octoprint.plugin.SimpleApiPlugin,
                 octoprint.plugin.EventHandlerPlugin,
                 octoprint.plugin.WizardPlugin):

    def __init__(self):
        self._sub_plugins = dict()
        self._availableGPIODevices = self.get_gpio_devs()

        self.config = dict()

        self._autoOnTriggerGCodeCommandsArray = []
        self._idleIgnoreCommandsArray = []
        self._idleIgnoreHeatersArray = []
        self._pending_print = None
        self._pending_print_lock = threading.Lock()
        self._check_psu_state_thread = None
        self._check_psu_state_event = threading.Event()
        self._psu_state_polls = 0
        self._psu_state_polled = threading.Condition()
        self._autoOnFailed = False
        self._idleTimer = None
        self._waitForHeaters = False
        self._last_file_command = None  # (command, file position after it)
        self._bed_heated_when_paused = False
        self._skipIdleTimer = False
        self._configuredGPIOPins = {}
        self._noSensing_isPSUOn = False
        self.isPSUOn = False
        self._last_temperature_report = time.monotonic()
        self._last_temperature_refresh = None
        self._firmware_autoreports_temperature = False
        self._stale_temperature_thread = None


    def get_settings_defaults(self):
        return dict(
            GPIODevice = '',
            switchingMethod = 'GCODE',
            onoffGPIOPin = 0,
            invertonoffGPIOPin = False,
            onGCodeCommand = 'M80',
            offGCodeCommand = 'M81',
            onSysCommand = '',
            offSysCommand = '',
            switchingPlugin = '',
            enablePseudoOnOff = False,
            pseudoOnGCodeCommand = 'M80',
            pseudoOffGCodeCommand = 'M81',
            postOnDelay = 0.0,
            postConnectDelay = 0.0,
            connectTimeout = 30.0,
            connectOnPowerOn = False,
            disconnectOnPowerOff = False,
            sensingMethod = 'INTERNAL',
            senseGPIOPin = 0,
            sensePollingInterval = 5,
            invertsenseGPIOPin = False,
            senseGPIOPinPUD = '',
            senseSystemCommand = '',
            sensingPlugin = '',
            autoOn = False,
            autoOnTriggerGCodeCommands = "G0,G1,G2,G3,G10,G11,G28,G29,G32,M104,M106,M109,M140,M190",
            enablePowerOffWarningDialog = True,
            powerOffWhenIdle = False,
            idleTimeout = 30,
            idleIgnoreCommands = 'M105',
            idleIgnoreHeaters = '',
            idleTimeoutWaitTemp = 50,
            idleTimeoutMaxWait = 60.0,
            powerUsageCommand = '',
            idlePowerThreshold = 15.0,
            idlePowerWait = 15.0,
            staleTemperatureTimeout = 5.0,
            turnOnWhenApiUploadPrint = False,
            turnOffWhenError = False
        )


    def on_settings_initialized(self):
        scripts = self._settings.listScripts("gcode")

        if not "psucontrol_post_on" in scripts:
            self._settings.saveScript("gcode", "psucontrol_post_on", u'')

        if not "psucontrol_pre_off" in scripts:
            self._settings.saveScript("gcode", "psucontrol_pre_off", u'')

        self.reload_settings()


    def reload_settings(self):
        for k, v in self.get_settings_defaults().items():
            if type(v) == str:
                v = self._settings.get([k])
            elif type(v) == int:
                v = self._settings.get_int([k])
            elif type(v) == float:
                v = self._settings.get_float([k])
            elif type(v) == bool:
                v = self._settings.get_boolean([k])

            self.config[k] = v
            self._logger.debug("{}: {}".format(k, v))

        if self.config['switchingMethod'] == 'GPIO' and not HAS_GPIO:
            self._logger.error("Unable to use GPIO for switchingMethod.")
            self.config['switchingMethod'] = ''

        if self.config['sensingMethod'] == 'GPIO' and not HAS_GPIO:
            self._logger.error("Unable to use GPIO for sensingMethod.")
            self.config['sensingMethod'] = ''

        if self.config['enablePseudoOnOff'] and self.config['switchingMethod'] == 'GCODE':
            self._logger.warning("Pseudo On/Off cannot be used in conjunction with GCODE switching. Disabling.")
            self.config['enablePseudoOnOff'] = False

        self._autoOnTriggerGCodeCommandsArray = self.config['autoOnTriggerGCodeCommands'].split(',')
        self._idleIgnoreCommandsArray = self.config['idleIgnoreCommands'].split(',')
        self._idleIgnoreHeatersArray = [h.strip() for h in self.config['idleIgnoreHeaters'].split(',') if h.strip()]


    def on_after_startup(self):
        if self.config['switchingMethod'] == 'GPIO' or self.config['sensingMethod'] == 'GPIO':
            self.configure_gpio()

        self._check_psu_state_thread = threading.Thread(target=self._check_psu_state)
        self._check_psu_state_thread.daemon = True
        self._check_psu_state_thread.start()

        self._stale_temperature_thread = threading.Thread(target=self._watch_temperature_reports, name="psucontrol-stale-temperatures")
        self._stale_temperature_thread.daemon = True
        self._stale_temperature_thread.start()

        self._start_idle_timer()


    def get_gpio_devs(self):
        return sorted(glob.glob('/dev/gpiochip*'))


    def cleanup_gpio(self):
        for k, pin in self._configuredGPIOPins.items():
            self._logger.debug("Cleaning up {} pin {}".format(k, pin.name))
            try:
                pin.close()
            except Exception:
                self._logger.exception(
                    "Exception while cleaning up {} pin {}.".format(k, pin.name)
                )
        self._configuredGPIOPins = {}


    def configure_gpio(self):
        self._logger.info("Periphery version: {}".format(periphery.version))

        if self.config['switchingMethod'] == 'GPIO':
            self._logger.info("Using GPIO for On/Off")
            self._logger.info("Configuring GPIO for pin {}".format(self.config['onoffGPIOPin']))

            if not self.config['invertonoffGPIOPin']:
                initial_output = 'low'
            else:
                initial_output = 'high'

            try:
                pin = periphery.GPIO(self.config['GPIODevice'], self.config['onoffGPIOPin'], initial_output)
                self._configuredGPIOPins['switch'] = pin
            except Exception:
                self._logger.exception(
                    "Exception while setting up GPIO pin {}".format(self.config['onoffGPIOPin'])
                )

        if self.config['sensingMethod'] == 'GPIO':
            self._logger.info("Using GPIO sensing to determine PSU on/off state.")
            self._logger.info("Configuring GPIO for pin {}".format(self.config['senseGPIOPin']))


            if not SUPPORTS_LINE_BIAS:
                if self.config['senseGPIOPinPUD'] != '':
                    self._logger.warning("Kernel version 5.5 or greater required for GPIO bias. Using 'default'.")
                bias = "default"
            elif self.config['senseGPIOPinPUD'] == '':
                bias = "disable"
            elif self.config['senseGPIOPinPUD'] == 'PULL_UP':
                bias = "pull_up"
            elif self.config['senseGPIOPinPUD'] == 'PULL_DOWN':
                bias = "pull_down"
            else:
                bias = "default"

            try:
                pin = periphery.CdevGPIO(path=self.config['GPIODevice'], line=self.config['senseGPIOPin'], direction='in', bias=bias)
                self._configuredGPIOPins['sense'] = pin
            except Exception:
                self._logger.exception(
                    "Exception while setting up GPIO pin {}".format(self.config['senseGPIOPin'])
                )


    def _get_plugin_key(self, implementation):
        for k, v in self._plugin_manager.plugin_implementations.items():
            if v == implementation:
                return k


    def register_plugin(self, implementation):
        k = self._get_plugin_key(implementation)

        self._logger.debug("Registering plugin - {}".format(k))

        if k not in self._sub_plugins:
            self._logger.info("Registered plugin - {}".format(k))
            self._sub_plugins[k] = implementation


    def check_psu_state(self):
        self._check_psu_state_event.set()


    def _check_psu_state(self):
        while True:
            old_isPSUOn = self.isPSUOn

            self._logger.debug("Polling PSU state...")

            if self.config['sensingMethod'] == 'GPIO':
                r = 0
                try:
                    r = self._configuredGPIOPins['sense'].read()
                except Exception:
                    self._logger.exception("Exception while reading GPIO line")

                self._logger.debug("Result: {}".format(r))

                new_isPSUOn = r ^ self.config['invertsenseGPIOPin']

                self.isPSUOn = new_isPSUOn
            elif self.config['sensingMethod'] == 'SYSTEM':
                new_isPSUOn = False

                p = subprocess.Popen(self.config['senseSystemCommand'], shell=True)
                self._logger.debug("Sensing system command executed. PID={}, Command={}".format(p.pid, self.config['senseSystemCommand']))
                while p.poll() is None:
                    time.sleep(0.1)
                r = p.returncode
                self._logger.debug("Sensing system command returned: {}".format(r))

                if r == 0:
                    new_isPSUOn = True
                elif r == 1:
                    new_isPSUOn = False

                self.isPSUOn = new_isPSUOn
            elif self.config['sensingMethod'] == 'INTERNAL':
                self.isPSUOn = self._noSensing_isPSUOn
            elif self.config['sensingMethod'] == 'PLUGIN':
                p = self.config['sensingPlugin']

                r = False

                if p not in self._sub_plugins:
                    self._logger.error('Plugin {} is configured for sensing but it is not registered.'.format(p))
                elif not hasattr(self._sub_plugins[p], 'get_psu_state'):
                    self._logger.error('Plugin {} is configured for sensing but get_psu_state is not defined.'.format(p))
                else:
                    callback = self._sub_plugins[p].get_psu_state
                    try:
                        r = callback()
                    except Exception:
                        self._logger.exception(
                            "Error while executing callback {}".format(
                                callback
                            ),
                            extra={"callback": fqfn(callback)},
                        )

                self.isPSUOn = r
            else:
                self.isPSUOn = False

            self._logger.debug("isPSUOn: {}".format(self.isPSUOn))

            if (old_isPSUOn != self.isPSUOn):
                self._logger.debug("PSU state changed, firing psu_state_changed event.")

                event = Events.PLUGIN_PSUCONTROL_PSU_STATE_CHANGED
                self._event_bus.fire(event, payload=dict(isPSUOn=self.isPSUOn))

                self._autoOnFailed = False

            if (old_isPSUOn != self.isPSUOn) and self.isPSUOn:
                self._start_idle_timer()
            elif (old_isPSUOn != self.isPSUOn) and not self.isPSUOn:
                self._stop_idle_timer()

            self._plugin_manager.send_plugin_message(self._identifier, dict(isPSUOn=self.isPSUOn))

            with self._psu_state_polled:
                self._psu_state_polls += 1
                self._psu_state_polled.notify_all()

            self._check_psu_state_event.wait(self.config['sensePollingInterval'])
            self._check_psu_state_event.clear()


    def _start_idle_timer(self):
        self._stop_idle_timer()

        if self.config['powerOffWhenIdle'] and self.isPSUOn:
            self._idleTimer = ResettableTimer(self.config['idleTimeout'] * 60, self._idle_poweroff)
            self._idleTimer.start()


    def _stop_idle_timer(self):
        if self._idleTimer:
            self._idleTimer.cancel()
            self._idleTimer = None


    def _reset_idle_timer(self):
        try:
            if self._idleTimer.is_alive():
                self._idleTimer.reset()
            else:
                raise Exception()
        except:
            self._start_idle_timer()


    def _idle_poweroff(self):
        if not self.config['powerOffWhenIdle']:
            return

        if self._waitForHeaters:
            return

        if self._printer.is_paused():
            if self._paused_print_went_cold():
                self._logger.info("The print is paused, but its heaters were switched off and have cooled down. Cancelling it and shutting off PSU.")
                self._cancel_paused_print()
                self._switch_off_when_idle()
            else:
                # Nothing else restarts the timer during a pause, and the heaters may go off later.
                self._start_idle_timer()
            return

        if self._printer.is_printing():
            if not self._print_stuck_after_last_move():
                return
            self._logger.info("The print is stuck on '{}' with nothing left to print. Treating it as finished.".format(self._last_file_command[0]))

        # OctoPrint has no temperatures for a disconnected printer, which the heater wait takes for cold.
        if self.config['powerUsageCommand'] and not self._printer.is_operational():
            self._logger.info("Idle timeout reached after {} minute(s), but the printer is not connected. Checking its power usage prior to shutting off PSU.".format(self.config['idleTimeout']))
            if self._wait_for_low_power_usage():
                self._switch_off_when_idle()
            else:
                self._logger.info("Aborted PSU shut down.")
                # Resetting a timer from its own callback does nothing, so nothing else restarts it.
                self._start_idle_timer()
            return

        self._logger.info("Idle timeout reached after {} minute(s). Turning heaters off prior to shutting off PSU.".format(self.config['idleTimeout']))
        if self._wait_for_heaters():
            self._logger.info("Heaters below temperature.")
            self._switch_off_when_idle()
        else:
            self._logger.info("Aborted PSU shut down due to activity.")


    def _heater_targets_and_temperatures(self):
        """(target, actual) by name, without ignored heaters and sensors that can't be set."""
        return {
            heater: (entry.get("target"), entry.get("actual"))
            for heater, entry in self._printer.get_current_temperatures().items()
            if heater not in self._idleIgnoreHeatersArray and entry.get("target") is not None
        }


    def _on_print_paused(self):
        try:
            target, _ = self._heater_targets_and_temperatures().get("bed", (0, None))
            self._bed_heated_when_paused = float(target) > 0
        except Exception:
            self._logger.exception("Could not read the bed temperature. Keeping the PSU on during this pause")
            self._bed_heated_when_paused = False
        # The timer may have run out earlier in the print.
        self._reset_idle_timer()


    def _paused_print_went_cold(self):
        """True if the bed was heated when the print paused, and every heater is now off and cool.

        Firmware that doesn't know about the pause switches the heaters off after a while (Prusa's safety
        timer, for example), and the part then usually comes loose. A pause that keeps the bed hot, or a
        print that never heated it, can still be resumed. In any doubt the print counts as resumable.
        """
        if not self._bed_heated_when_paused:
            return False
        if time.monotonic() - self._last_temperature_report > PAUSED_TEMPERATURE_MAX_AGE:
            return False
        try:
            heaters = self._heater_targets_and_temperatures()
            return "bed" in heaters and all(
                float(target) == 0 and float(actual) <= self.config['idleTimeoutWaitTemp']
                for target, actual in heaters.values()
            )
        except Exception:
            self._logger.exception("Could not check the heaters of the paused print. Assuming it can be resumed")
            return False


    def _cancel_paused_print(self):
        """Cancel first: OctoPrint reports nothing when a paused print loses its connection.

        A printer that waits for a button press answers nothing, so the cancel may never complete. Losing the
        connection while cancelling does end the print as failed.
        """
        self._printer.cancel_print(tags={"source:plugin", "plugin:psucontrol"})

        deadline = time.monotonic() + CANCEL_TIMEOUT
        while self._printer.is_cancelling():
            if time.monotonic() >= deadline:
                self._logger.warning("The printer did not answer the cancel within {}s. Shutting off PSU anyway.".format(CANCEL_TIMEOUT))
                return
            time.sleep(0.5)


    def hook_gcode_sent(self, comm_instance, phase, cmd, cmd_type, gcode, *args, **kwargs):
        for tag in kwargs.get('tags') or ():
            if tag.startswith("filepos:"):
                self._last_file_command = (cmd, int(tag[len("filepos:"):]))
                return


    def _print_stuck_after_last_move(self):
        """True if the running print has nothing left to do that matters to the part.

        A command in the end G-code that never completes (a failed filament unload, for example) leaves
        OctoPrint printing forever. In any doubt the print counts as active.
        """
        last = self._last_file_command
        if last is None:
            return False

        command, pos = last
        try:
            data = self._printer.get_current_data()
            job = data["job"]["file"]
            # Otherwise more was read than sent, or the command is from an earlier print.
            if job["origin"] != "local" or data["progress"]["filepos"] != pos:
                return False
            if not end_gcode.is_harmless(command):
                return False
            return end_gcode.nothing_left(self._file_manager.path_on_disk("local", job["path"]), pos)
        except Exception:
            self._logger.exception("Could not check what is left of the print. Assuming it is active")
            return False


    def _switch_off_when_idle(self):
        self.turn_psu_off()

        # Without sensing, the PSU is assumed to have done as it was told.
        if self.config['sensingMethod'] not in ('GPIO', 'SYSTEM', 'PLUGIN'):
            return

        if not self._wait_for_sensed_psu_off():
            self._logger.warning("PSU still reported on after switching it off. Trying again after another {} idle minute(s).".format(self.config['idleTimeout']))
            # Only a change of the sensed state starts the timer, and there was none.
            self._start_idle_timer()


    def _wait_for_sensed_psu_off(self):
        with self._psu_state_polled:
            return self._psu_state_polled.wait_for(
                lambda: not self.isPSUOn,
                timeout=2 * self.config['sensePollingInterval'] + PSU_OFF_GRACE
            )


    def _wait_for_heaters(self):
        self._waitForHeaters = True
        heaters = self._printer.get_current_temperatures()

        for heater, entry in heaters.items():
            if heater in self._idleIgnoreHeatersArray:
                self._logger.debug("Ignoring heater {}.".format(heater))
                continue

            target = entry.get("target")
            if target is None:
                # heater doesn't exist in fw
                continue

            try:
                temp = float(target)
            except ValueError:
                # not a float for some reason, skip it
                continue

            if temp != 0:
                self._logger.info("Turning off heater: {}".format(heater))
                self._skipIdleTimer = True
                self._printer.set_temperature(heater, 0)
                self._skipIdleTimer = False
            else:
                self._logger.debug("Heater {} already off.".format(heater))

        max_wait = self.config['idleTimeoutMaxWait'] * 60
        deadline = time.monotonic() + max_wait if max_wait > 0 else None

        while True:
            if not self._waitForHeaters:
                return False

            heaters = self._printer.get_current_temperatures()

            highest_temp = 0
            heaters_above_waittemp = []
            for heater, entry in heaters.items():
                if not heater.startswith("tool") or heater in self._idleIgnoreHeatersArray:
                    continue

                actual = entry.get("actual")
                if actual is None:
                    # heater doesn't exist in fw
                    continue

                try:
                    temp = float(actual)
                except ValueError:
                    # not a float for some reason, skip it
                    continue

                self._logger.debug("Heater {} = {}C".format(heater, temp))
                if temp > self.config['idleTimeoutWaitTemp']:
                    heaters_above_waittemp.append(heater)

                if temp > highest_temp:
                    highest_temp = temp

            if highest_temp <= self.config['idleTimeoutWaitTemp']:
                self._waitForHeaters = False
                return True

            if deadline is not None and time.monotonic() >= deadline:
                self._logger.warning("Heaters({}) still reported above {}C after waiting {} minute(s). Shutting off PSU anyway.".format(
                    ', '.join(heaters_above_waittemp), self.config['idleTimeoutWaitTemp'], self.config['idleTimeoutMaxWait']))
                self._waitForHeaters = False
                return True

            self._logger.info("Waiting for heaters({}) before shutting off PSU...".format(', '.join(heaters_above_waittemp)))
            time.sleep(5)


    # -- Power usage ----------------------------------------------------------------------------
    #
    # Connecting to ask a printer whether it is busy is not harmless: some (Prusa, for one) restart
    # when the serial port opens. What it draws can be read without disturbing it. One low reading
    # proves little, as heaters cycle and a nozzle that was just switched off is still hot, so the
    # usage has to stay low for a while.

    def _wait_for_low_power_usage(self):
        self._waitForHeaters = True
        started = time.monotonic()
        next_reading = started
        low_since = None
        last_low = None

        while True:
            if not self._waitForHeaters:
                return False

            if not self.isPSUOn or self._printer.is_operational():
                self._waitForHeaters = False
                return False

            if low_since is not None and last_low - low_since >= self.config['idlePowerWait'] * 60:
                self._logger.info("Power usage has stayed below {}W for {} minute(s).".format(self.config['idlePowerThreshold'], self.config['idlePowerWait']))
                self._waitForHeaters = False
                return True

            max_wait = self.config['idleTimeoutMaxWait'] * 60
            if max_wait > 0 and time.monotonic() - started >= max_wait:
                self._logger.warning("Power usage has not stayed below {}W for {} minute(s) after waiting {} minute(s). Shutting off PSU anyway.".format(
                    self.config['idlePowerThreshold'], self.config['idlePowerWait'], self.config['idleTimeoutMaxWait']))
                self._waitForHeaters = False
                return True

            if time.monotonic() >= next_reading:
                next_reading = time.monotonic() + POWER_USAGE_INTERVAL
                usage = self._read_power_usage()
                if usage is not None and usage < self.config['idlePowerThreshold']:
                    last_low = time.monotonic()
                    if low_since is None:
                        self._logger.info("Power usage is low ({}W).".format(usage))
                        low_since = last_low
                else:
                    if low_since is not None:
                        self._logger.info("Power usage is no longer low ({}).".format("unknown" if usage is None else "{}W".format(usage)))
                    low_since = None
                continue

            time.sleep(min(1.0, max(0.0, next_reading - time.monotonic())))


    def _read_power_usage(self):
        """What the configured command prints, in watts. None if it fails or prints anything else."""
        try:
            # A file, not a pipe: a child the shell leaves behind would hold a pipe open past the timeout.
            with tempfile.TemporaryFile() as output:
                p = subprocess.Popen(self.config['powerUsageCommand'], shell=True, stdin=subprocess.DEVNULL, stdout=output)
                try:
                    r = p.wait(POWER_USAGE_COMMAND_TIMEOUT)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
                    self._logger.warning("Power usage command timed out after {}s".format(POWER_USAGE_COMMAND_TIMEOUT))
                    return None
                output.seek(0)
                text = output.read(100).decode("utf-8", "replace").strip()

            if r != 0:
                self._logger.warning("Power usage command returned {}".format(r))
                return None

            usage = float(text)
            if not math.isfinite(usage) or usage < 0:
                raise ValueError(text)
            return usage
        except ValueError:
            self._logger.warning("Power usage command did not print a number of watts")
        except Exception:
            self._logger.exception("Error while reading the power usage")
        return None


    # -- Stale temperatures ---------------------------------------------------------------------
    #
    # When the firmware autoreports temperatures (M155), OctoPrint stops polling with M105. A
    # printer reset that OctoPrint doesn't notice (it only recognises an exact "start" line) turns
    # autoreport off, and OctoPrint's temperatures then freeze at their last values, which can
    # keep the idle power-off waiting on a "hot" heater forever. While no print is active, ask
    # for a reading and re-enable autoreport the way OctoPrint itself does on connect.

    def hook_temperatures_received(self, comm_instance, parsed_temperatures, *args, **kwargs):
        self._last_temperature_report = time.monotonic()
        return parsed_temperatures


    def hook_firmware_capability(self, comm_instance, capability, enabled, *args, **kwargs):
        if capability == "AUTOREPORT_TEMP":
            self._firmware_autoreports_temperature = bool(enabled)


    def _serial_setting(self, path):
        # OctoPrint 2 moved the serial settings into its serial connector plugin.
        if OCTOPRINT_MAJOR >= 2:
            return self._settings.global_get(["plugins", "serial_connector"] + path)
        return self._settings.global_get(["serial"] + path)


    def _autoreport_temperature_enabled(self):
        # OctoPrint only sends M155 when its own setting allows it and the firmware reported support.
        try:
            allowed = self._serial_setting(["capabilities", "autoreport_temp"]) in valid_boolean_trues
        except Exception:
            self._logger.exception("Could not read OctoPrint's autoreport_temp setting")
            allowed = False
        return allowed and self._firmware_autoreports_temperature


    def _autoreport_temperature_interval(self):
        try:
            # Same conversion OctoPrint applies before sending M155 S<interval>.
            interval = int(float(self._serial_setting(["timeout", "temperatureAutoreport"])))
            if interval < 0:
                raise ValueError(interval)
            return interval
        except Exception:
            self._logger.warning("Could not read OctoPrint's temperature autoreport interval. Using {}s".format(FALLBACK_AUTOREPORT_INTERVAL))
            return FALLBACK_AUTOREPORT_INTERVAL


    def _watch_temperature_reports(self):
        while True:
            try:
                self._refresh_stale_temperatures()
            except Exception:
                self._logger.exception("Error while checking for stale temperatures")

            timeout = self.config['staleTemperatureTimeout'] * 60
            if timeout > 0:
                time.sleep(min(STALE_TEMPERATURE_CHECK_INTERVAL, max(1.0, timeout / 4)))
            else:
                time.sleep(STALE_TEMPERATURE_CHECK_INTERVAL)


    def _refresh_stale_temperatures(self):
        timeout = self.config['staleTemperatureTimeout'] * 60
        if timeout <= 0:
            return False

        # Connected, and no print running, paused, pausing or cancelling.
        if not self._printer.is_ready():
            return False

        now = time.monotonic()
        age = now - self._last_temperature_report
        if age < timeout:
            return False

        if self._last_temperature_refresh is not None and now - self._last_temperature_refresh < timeout:
            return False
        self._last_temperature_refresh = now

        commands = ["M105"]
        if self._autoreport_temperature_enabled():
            commands.append("M155 S{}".format(self._autoreport_temperature_interval()))

        self._logger.warning("No temperature report from the printer for {:.0f}s while no print is active. Sending {}".format(age, ", ".join(commands)))
        for command in commands:
            self._printer.commands(command, tags={REFRESH_TEMPERATURE_TAG})
        return True


    def hook_gcode_queuing(self, comm_instance, phase, cmd, cmd_type, gcode, *args, **kwargs):
        skipQueuing = False

        if not gcode:
            gcode = cmd.split(' ', 1)[0]

        if self.config['enablePseudoOnOff']:
            if gcode == self.config['pseudoOnGCodeCommand']:
                self.turn_psu_on()
                comm_instance._log("PSUControl: ok")
                skipQueuing = True
            elif gcode == self.config['pseudoOffGCodeCommand']:
                self.turn_psu_off()
                comm_instance._log("PSUControl: ok")
                skipQueuing = True

        if (not self.isPSUOn and self.config['autoOn'] and not self._autoOnFailed and (gcode in self._autoOnTriggerGCodeCommandsArray)):
            self._logger.info("Auto-On - Turning PSU On (Triggered by {})".format(gcode))
            self.turn_psu_on()

            # Retrying on every trigger G-code would hold each one for postOnDelay, starving a running print.
            if not self._wait_for_sensed_psu_on():
                self._autoOnFailed = True
                self._logger.warning("Auto-On - PSU still reported off after switching it on. Not retrying until the sensed PSU state changes.")
                if self._printer.is_printing():
                    self._logger.warning("Auto-On - Pausing the print")
                    # Not from inside the queuing hook: OctoPrint holds its send locks here.
                    threading.Thread(target=self._printer.pause_print, name="psucontrol-auto-on-pause", daemon=True).start()

        # A stale-temperature refresh is not activity: it must not restart the idle timer or abort the heater wait.
        refresh = REFRESH_TEMPERATURE_TAG in (kwargs.get('tags') or ())

        if self.config['powerOffWhenIdle'] and self.isPSUOn and not self._skipIdleTimer and not refresh:
            if not (gcode in self._idleIgnoreCommandsArray):
                self._waitForHeaters = False
                self._reset_idle_timer()

        if skipQueuing:
            return (None,)


    def _wait_for_sensed_psu_on(self):
        # A poll already running when the PSU was switched may report the old state, so wait for two.
        with self._psu_state_polled:
            target = self._psu_state_polls + 2
            self._psu_state_polled.wait_for(
                lambda: self.isPSUOn or self._psu_state_polls >= target,
                timeout=2 * self.config['sensePollingInterval'] + 10
            )
        return self.isPSUOn


    def turn_psu_on(self):
        if self.config['switchingMethod'] in ['GCODE', 'GPIO', 'SYSTEM', 'PLUGIN']:
            self._logger.info("Switching PSU On")
            if self.config['switchingMethod'] == 'GCODE':
                self._logger.debug("Switching PSU On Using GCODE: {}".format(self.config['onGCodeCommand']))
                self._printer.commands(self.config['onGCodeCommand'])
            elif self.config['switchingMethod'] == 'SYSTEM':
                self._logger.debug("Switching PSU On Using SYSTEM: {}".format(self.config['onSysCommand']))

                p = subprocess.Popen(self.config['onSysCommand'], shell=True)
                self._logger.debug("On system command executed. PID={}, Command={}".format(p.pid, self.config['onSysCommand']))
                while p.poll() is None:
                    time.sleep(0.1)
                r = p.returncode

                self._logger.debug("On system command returned: {}".format(r))
            elif self.config['switchingMethod'] == 'GPIO':
                self._logger.debug("Switching PSU On Using GPIO: {}".format(self.config['onoffGPIOPin']))
                pin_output = bool(1 ^ self.config['invertonoffGPIOPin'])

                try:
                    self._configuredGPIOPins['switch'].write(pin_output)
                except Exception :
                    self._logger.exception("Exception while writing GPIO line")
                    return
            elif self.config['switchingMethod'] == 'PLUGIN':
                p = self.config['switchingPlugin']
                self._logger.debug("Switching PSU On Using PLUGIN: {}".format(p))

                if p not in self._sub_plugins:
                    self._logger.error('Plugin {} is configured for switching but it is not registered.'.format(p))
                    return
                elif not hasattr(self._sub_plugins[p], 'turn_psu_on'):
                    self._logger.error('Plugin {} is configured for switching but turn_psu_on is not defined.'.format(p))
                    return
                else:
                    callback = self._sub_plugins[p].turn_psu_on
                    try:
                        r = callback()
                    except Exception:
                        self._logger.exception(
                            "Error while executing callback {}".format(
                                callback
                            ),
                            extra={"callback": fqfn(callback)},
                        )
                        return

            if self.config['sensingMethod'] not in ('GPIO', 'SYSTEM', 'PLUGIN'):
                self._noSensing_isPSUOn = True

            time.sleep(0.1 + self.config['postOnDelay'])

            self.check_psu_state()

            if self.config['connectOnPowerOn'] and self._printer.is_closed_or_error():
                if self._print_recovery_pending():
                    self._logger.info("An interrupted print may still be resumed. Leaving the connection to the plugin handling it")
                else:
                    self._connect_printer()
                    time.sleep(0.1)

            if not self._printer.is_closed_or_error():
                self._printer.script("psucontrol_post_on", must_be_set=False)


    def turn_psu_off(self):
        # Never let a queued upload-and-print outlive the power it was waiting for.
        self._cancel_pending_print("PSU switched off")

        if self.config['switchingMethod'] in ['GCODE', 'GPIO', 'SYSTEM', 'PLUGIN']:
            if not self._printer.is_closed_or_error():
                self._printer.script("psucontrol_pre_off", must_be_set=False)

            self._logger.info("Switching PSU Off")
            if self.config['switchingMethod'] == 'GCODE':
                self._logger.debug("Switching PSU Off Using GCODE: {}".format(self.config['offGCodeCommand']))
                self._printer.commands(self.config['offGCodeCommand'])
            elif self.config['switchingMethod'] == 'SYSTEM':
                self._logger.debug("Switching PSU Off Using SYSTEM: {}".format(self.config['offSysCommand']))

                p = subprocess.Popen(self.config['offSysCommand'], shell=True)
                self._logger.debug("Off system command executed. PID={}, Command={}".format(p.pid, self.config['offSysCommand']))
                while p.poll() is None:
                    time.sleep(0.1)
                r = p.returncode

                self._logger.debug("Off system command returned: {}".format(r))
            elif self.config['switchingMethod'] == 'GPIO':
                self._logger.debug("Switching PSU Off Using GPIO: {}".format(self.config['onoffGPIOPin']))
                pin_output = bool(0 ^ self.config['invertonoffGPIOPin'])

                try:
                    self._configuredGPIOPins['switch'].write(pin_output)
                except Exception:
                    self._logger.exception("Exception while writing GPIO line")
                    return
            elif self.config['switchingMethod'] == 'PLUGIN':
                p = self.config['switchingPlugin']
                self._logger.debug("Switching PSU Off Using PLUGIN: {}".format(p))

                if p not in self._sub_plugins:
                    self._logger.error('Plugin {} is configured for switching but it is not registered.'.format(p))
                    return
                elif not hasattr(self._sub_plugins[p], 'turn_psu_off'):
                    self._logger.error('Plugin {} is configured for switching but turn_psu_off is not defined.'.format(p))
                    return
                else:
                    callback = self._sub_plugins[p].turn_psu_off
                    try:
                        r = callback()
                    except Exception:
                        self._logger.exception(
                            "Error while executing callback {}".format(
                                callback
                            ),
                            extra={"callback": fqfn(callback)},
                        )
                        return

            if self.config['disconnectOnPowerOff']:
                self._printer.disconnect()

            if self.config['sensingMethod'] not in ('GPIO', 'SYSTEM', 'PLUGIN'):
                self._noSensing_isPSUOn = False

            time.sleep(0.1)
            self.check_psu_state()


    def get_psu_state(self):
        return self.isPSUOn


    def _connect_printer(self):
        self._printer.connect()


    def _print_recovery_pending(self):
        """True if another plugin reports an interrupted print that may still be resumed.

        Connecting restarts some printers, which can spoil a recovery their firmware is holding.
        """
        for identifier in list(self._plugin_manager.enabled_plugins):
            helper = (self._plugin_manager.get_helpers(identifier, RECOVERY_PENDING_HELPER) or {}).get(RECOVERY_PENDING_HELPER)
            if not callable(helper):
                continue
            try:
                if helper():
                    return True
            except Exception:
                self._logger.exception("{}.{} failed. Assuming a print can be resumed".format(identifier, RECOVERY_PENDING_HELPER))
                return True
        return False


    # -- Upload and print ---------------------------------------------------------------------
    #
    # OctoPrint decides whether to start a print at the moment an upload arrives. With the
    # printer off (or still connecting) it is not operational, so OctoPrint silently drops the
    # print flag and reports effective_print=false in the Upload event. Blocking the request
    # until the printer is up does not help reliably: "operational" is reached before a real
    # printer has finished booting, and it holds the slicer's HTTP request open. So we react to
    # the Upload event instead: power on, connect, wait for the printer, then start the job.
    #
    # The pending job is a single slot with an expiry, it is cleared whenever the PSU is
    # switched off, and it is only ever consumed by the worker that created it, so it can not
    # start a print at some unrelated later time.

    def _cancel_pending_print(self, reason=None):
        with self._pending_print_lock:
            pending = self._pending_print
            self._pending_print = None

        if pending is not None and reason:
            self._logger.info("Cancelled pending print of {}: {}".format(pending['path'], reason))


    def _pending_print_is_current(self, pending):
        with self._pending_print_lock:
            if self._pending_print is not pending:
                return False

        if time.monotonic() > pending['deadline']:
            self._logger.warning("Pending print of {} expired before the printer became ready.".format(pending['path']))
            self._cancel_pending_print()
            return False

        return True


    def _take_pending_print(self, pending):
        with self._pending_print_lock:
            if self._pending_print is not pending:
                return False
            self._pending_print = None
            return True


    def _on_upload(self, payload):
        if not self.config['turnOnWhenApiUploadPrint']:
            return

        if payload.get('target') != 'local' or payload.get('print') not in valid_boolean_trues:
            return

        # OctoPrint before 1.6 has no effective_print; assume it handled the request.
        handled = payload.get('effective_print', True) in valid_boolean_trues
        if handled and self.isPSUOn:
            return

        if self._printer.is_operational() and not self._printer.is_ready():
            # Busy (printing, paused, ...): never queue anything behind a running job.
            return

        pending = None
        if not handled:
            now = time.monotonic()
            pending = dict(
                path=payload['path'],
                deadline=now + self.config['postOnDelay'] + self.config['connectTimeout'] + self.config['postConnectDelay'] + 30.0
            )

        with self._pending_print_lock:
            self._pending_print = pending

        worker = threading.Thread(target=self._upload_print_worker, args=(pending,), name="psucontrol-upload-print")
        worker.daemon = True
        worker.start()


    def _upload_print_worker(self, pending):
        try:
            if pending is not None and self._print_recovery_pending():
                # The unfinished part is probably still on the bed.
                self._logger.warning("An interrupted print may still be resumed. Resume or discard it first. Not starting {}".format(pending['path']))
                self._cancel_pending_print()
                return

            if not self.isPSUOn:
                self._logger.info("Print requested by API upload while PSU is off. Turning PSU On")
                self.turn_psu_on()
            elif not self._printer.is_operational():
                # The sensed state can be stale; switching on is idempotent, so trust the printer not answering.
                self._logger.info("Print requested by API upload while the printer is not connected. Turning PSU On even though it is sensed on")
                self.turn_psu_on()

            if pending is None:
                return

            if not self._wait_for_printer(pending):
                return

            if not self._sleep_while_pending(pending, self.config['postConnectDelay']):
                return

            self._start_pending_print(pending)
        except Exception:
            self._logger.exception("Error while processing print requested by API upload")
            self._cancel_pending_print()


    def _sleep_while_pending(self, pending, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if not self._pending_print_is_current(pending):
                return False
            time.sleep(min(0.25, max(0.0, end - time.monotonic())))

        return self._pending_print_is_current(pending)


    def _wait_for_printer(self, pending):
        timeout = time.monotonic() + self.config['connectTimeout']
        last_attempt = 0.0

        while True:
            if not self._pending_print_is_current(pending):
                return False

            if self._printer.is_ready():
                return True

            if self._printer.is_closed_or_error() and time.monotonic() - last_attempt >= 2.0:
                self._logger.info("Printer not connected. Connecting")
                last_attempt = time.monotonic()
                self._connect_printer()

            if time.monotonic() > timeout:
                self._logger.warning("Printer did not become ready within {}s. Not starting {}".format(
                    self.config['connectTimeout'], pending['path']))
                self._cancel_pending_print()
                return False

            time.sleep(0.25)


    def _start_pending_print(self, pending):
        path = pending['path']

        if not self._pending_print_is_current(pending):
            return

        if not self._printer.is_ready():
            self._logger.warning("Printer is busy. Not starting {}".format(path))
            self._cancel_pending_print()
            return

        if not self._file_manager.file_exists("local", path):
            self._logger.warning("Uploaded file {} no longer exists. Not starting it".format(path))
            self._cancel_pending_print()
            return

        # Consume the request before acting on it: nothing can start this file a second time.
        if not self._take_pending_print(pending):
            return

        self._logger.info("Printer ready. Starting print of {}".format(path))
        # A storage-relative path: OctoPrint 1.x resolves it itself, and 2.x requires it.
        self._printer.select_file(path, False, printAfterSelect=True)


    def on_event(self, event, payload):
        if event == Events.UPLOAD:
            self._on_upload(payload)
            return
        elif event == Events.SHUTDOWN:
            self._cancel_pending_print()
            return
        elif event == Events.PRINT_PAUSED:
            self._on_print_paused()
            return
        elif event == Events.CONNECTED:
            # Don't count the time spent disconnected as a stale reading.
            self._last_temperature_report = time.monotonic()
            self._last_temperature_refresh = None
            return
        elif event == Events.DISCONNECTED:
            # Capabilities are reported again on the next connect.
            self._firmware_autoreports_temperature = False
            return
        elif event == Events.CLIENT_OPENED:
            self._plugin_manager.send_plugin_message(self._identifier, dict(isPSUOn=self.isPSUOn))
            return
        elif event == Events.ERROR and self.config['turnOffWhenError']:
            self._logger.info("Firmware or communication error detected. Turning PSU Off")
            self.turn_psu_off()
            return


    def is_api_protected(self):
        return True


    def get_api_commands(self):
        return dict(
            turnPSUOn=[],
            turnPSUOff=[],
            togglePSU=[],
            getPSUState=[]
        )


    def on_api_get(self, request):
        return self.on_api_command("getPSUState", [])


    def on_api_command(self, command, data):
        if command in ['turnPSUOn', 'turnPSUOff', 'togglePSU']:
            if not Permissions.PLUGIN_PSUCONTROL_CONTROL.can():
                return make_response("Insufficient rights", 403)
        elif command in ['getPSUState']:
            if not Permissions.STATUS.can():
                return make_response("Insufficient rights", 403)

        if command == 'turnPSUOn':
            self.turn_psu_on()
        elif command == 'turnPSUOff':
            self.turn_psu_off()
        elif command == 'togglePSU':
            if self.isPSUOn:
                self.turn_psu_off()
            else:
                self.turn_psu_on()
        elif command == 'getPSUState':
            return jsonify(isPSUOn=self.isPSUOn)


    def on_settings_save(self, data):
        if 'scripts_gcode_psucontrol_post_on' in data:
            script = data["scripts_gcode_psucontrol_post_on"]
            self._settings.saveScript("gcode", "psucontrol_post_on", u'' + script.replace("\r\n", "\n").replace("\r", "\n"))
            data.pop('scripts_gcode_psucontrol_post_on')

        if 'scripts_gcode_psucontrol_pre_off' in data:
            script = data["scripts_gcode_psucontrol_pre_off"]
            self._settings.saveScript("gcode", "psucontrol_pre_off", u'' + script.replace("\r\n", "\n").replace("\r", "\n"))
            data.pop('scripts_gcode_psucontrol_pre_off')

        old_config = self.config.copy()

        octoprint.plugin.SettingsPlugin.on_settings_save(self, data)

        self.reload_settings()

        #cleanup GPIO
        self.cleanup_gpio()

        #configure GPIO
        if self.config['switchingMethod'] == 'GPIO' or self.config['sensingMethod'] == 'GPIO':
            self.configure_gpio()

        self._start_idle_timer()


    def get_wizard_version(self):
        return 1


    def is_wizard_required(self):
        return True


    def get_settings_version(self):
        return 4


    def on_settings_migrate(self, target, current=None):
        if current is None:
            current = 0

        if current < 2:
            # v2 changes names of settings variables to accomidate system commands.
            cur_switchingMethod = self._settings.get(["switchingMethod"])
            if cur_switchingMethod is not None and cur_switchingMethod == "COMMAND":
                self._logger.info("Migrating Setting: switchingMethod=COMMAND -> switchingMethod=GCODE")
                self._settings.set(["switchingMethod"], "GCODE")

            cur_onCommand = self._settings.get(["onCommand"])
            if cur_onCommand is not None:
                self._logger.info("Migrating Setting: onCommand={0} -> onGCodeCommand={0}".format(cur_onCommand))
                self._settings.set(["onGCodeCommand"], cur_onCommand)
                self._settings.remove(["onCommand"])
            
            cur_offCommand = self._settings.get(["offCommand"])
            if cur_offCommand is not None:
                self._logger.info("Migrating Setting: offCommand={0} -> offGCodeCommand={0}".format(cur_offCommand))
                self._settings.set(["offGCodeCommand"], cur_offCommand)
                self._settings.remove(["offCommand"])

            cur_autoOnCommands = self._settings.get(["autoOnCommands"])
            if cur_autoOnCommands is not None:
                self._logger.info("Migrating Setting: autoOnCommands={0} -> autoOnTriggerGCodeCommands={0}".format(cur_autoOnCommands))
                self._settings.set(["autoOnTriggerGCodeCommands"], cur_autoOnCommands)
                self._settings.remove(["autoOnCommands"])

        if current < 3:
            # v3 adds support for multiple sensing methods
            cur_enableSensing = self._settings.get_boolean(["enableSensing"])
            if cur_enableSensing is not None and cur_enableSensing:
                self._logger.info("Migrating Setting: enableSensing=True -> sensingMethod=GPIO")
                self._settings.set(["sensingMethod"], "GPIO")
                self._settings.remove(["enableSensing"])

        if current < 4:
            # v4 drops RPi.GPIO in favor of Python-Periphery.
            cur_GPIOMode = self._settings.get(["GPIOMode"])
            cur_switchingMethod = self._settings.get(["switchingMethod"])
            cur_sensingMethod = self._settings.get(["sensingMethod"])
            cur_onoffGPIOPin = self._settings.get_int(["onoffGPIOPin"])
            cur_invertonoffGPIOPin = self._settings.get_boolean(["invertonoffGPIOPin"])
            cur_senseGPIOPin = self._settings.get_int(["senseGPIOPin"])
            cur_invertsenseGPIOPin = self._settings.get_boolean(["invertsenseGPIOPin"])
            cur_senseGPIOPinPUD = self._settings.get(["senseGPIOPinPUD"])

            if cur_switchingMethod == 'GPIO' or cur_sensingMethod == 'GPIO':
                if cur_GPIOMode == 'BOARD':
                    # Convert BOARD pin numbers to BCM

                    def _gpio_board_to_bcm(pin):
                        _pin_to_gpio_rev1 = [-1, -1, -1, 0, -1, 1, -1, 4, 14, -1, 15, 17, 18, 21, -1, 22, 23, -1, 24, 10, -1, 9, 25, 11, 8, -1, 7, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1 ]
                        _pin_to_gpio_rev2 = [-1, -1, -1, 2, -1, 3, -1, 4, 14, -1, 15, 17, 18, 27, -1, 22, 23, -1, 24, 10, -1, 9, 25, 11, 8, -1, 7, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1, -1 ]
                        _pin_to_gpio_rev3 = [-1, -1, -1, 2, -1, 3, -1, 4, 14, -1, 15, 17, 18, 27, -1, 22, 23, -1, 24, 10, -1, 9, 25, 11, 8, -1, 7, -1, -1, 5, -1, 6, 12, 13, -1, 19, 16, 26, 20, -1, 21 ]

                        if GPIO.RPI_REVISION == 1:
                            pin_to_gpio = _pin_to_gpio_rev1
                        elif GPIO.RPI_REVISION == 2:
                            pin_to_gpio = _pin_to_gpio_rev2
                        else:
                            pin_to_gpio = _pin_to_gpio_rev3

                        return pin_to_gpio[pin]

                    try:
                        import RPi.GPIO as GPIO
                        _has_gpio = True
                    except (ImportError, RuntimeError):
                        self._logger.exception("Error importing RPi.GPIO. BOARD->BCM conversion will not occur")
                        _has_gpio = False

                    if cur_switchingMethod == 'GPIO' and _has_gpio:
                        p = _gpio_board_to_bcm(cur_onoffGPIOPin)
                        self._logger.info("Converting pin number from BOARD to BCM. onoffGPIOPin={} -> onoffGPIOPin={}".format(cur_onoffGPIOPin, p))
                        self._settings.set_int(["onoffGPIOPin"], p)

                    if cur_sensingMethod == 'GPIO' and _has_gpio:
                        p = _gpio_board_to_bcm(cur_senseGPIOPin)
                        self._logger.info("Converting pin number from BOARD to BCM. senseGPIOPin={} -> senseGPIOPin={}".format(cur_senseGPIOPin, p))
                        self._settings.set_int(["senseGPIOPin"], p)

                if len(self._availableGPIODevices) > 0:
                    # This was likely a Raspberry Pi using RPi.GPIO. Set GPIODevice to the first dev found which is likely /dev/gpiochip0
                    self._logger.info("Setting GPIODevice to the first found. GPIODevice={}".format(self._availableGPIODevices[0]))
                    self._settings.set(["GPIODevice"], self._availableGPIODevices[0])
                else:
                    # GPIO was used for either but no GPIO devices exist. Reset to defaults.
                    self._logger.warning("No GPIO devices found. Reverting switchingMethod and sensingMethod to defaults.")
                    self._settings.remove(["switchingMethod"])
                    self._settings.remove(["sensingMethod"])


                # Write the config to psucontrol_rpigpio just in case the user decides/needs to switch to it.
                self._logger.info("Writing original GPIO related settings to psucontrol_rpigpio.")
                self._settings.global_set(['plugins', 'psucontrol_rpigpio', 'GPIOMode'], cur_GPIOMode)
                self._settings.global_set(['plugins', 'psucontrol_rpigpio', 'switchingMethod'], cur_switchingMethod)
                self._settings.global_set(['plugins', 'psucontrol_rpigpio', 'sensingMethod'], cur_sensingMethod)
                self._settings.global_set_int(['plugins', 'psucontrol_rpigpio', 'onoffGPIOPin'], cur_onoffGPIOPin)
                self._settings.global_set_boolean(['plugins', 'psucontrol_rpigpio', 'invertonoffGPIOPin'], cur_invertonoffGPIOPin)
                self._settings.global_set_int(['plugins', 'psucontrol_rpigpio', 'senseGPIOPin'], cur_senseGPIOPin)
                self._settings.global_set_boolean(['plugins', 'psucontrol_rpigpio', 'invertsenseGPIOPin'], cur_invertsenseGPIOPin)
                self._settings.global_set(['plugins', 'psucontrol_rpigpio', 'senseGPIOPinPUD'], cur_senseGPIOPinPUD)
            else:
                self._logger.info("No GPIO pins to convert.")

            # Remove now unused config option
            self._logger.info("Removing Setting: GPIOMode")
            self._settings.remove(["GPIOMode"])


    def get_template_vars(self):
        available_plugins = []
        for k in list(self._sub_plugins.keys()):
            available_plugins.append(dict(pluginIdentifier=k, displayName=self._plugin_manager.plugins[k].name))

        return {
            "availableGPIODevices": self._availableGPIODevices,
            "availablePlugins": available_plugins,
            "hasGPIO": HAS_GPIO,
            "supportsLineBias": SUPPORTS_LINE_BIAS
        }


    def is_template_autoescaped(self):
        return True


    def get_template_configs(self):
        return [
            dict(type="settings", custom_bindings=True)
        ]


    def get_assets(self):
        return {
            "js": ["js/psucontrol.js"],
            "less": ["less/psucontrol.less"],
            "css": ["css/psucontrol.min.css"]
        } 


    def get_update_information(self):
        return dict(
            psucontrol=dict(
                displayName="PSU Control",
                displayVersion=self._plugin_version,

                # version check: github repository
                type="github_release",
                user="jescholl",
                repo="OctoPrint-PSUControl",
                current=self._plugin_version,

                # update method: pip w/ dependency links
                pip="https://github.com/jescholl/OctoPrint-PSUControl/archive/{target_version}.zip"
            )
        )


    def register_custom_events(self):
        return ["psu_state_changed"]


    def get_additional_permissions(self, *args, **kwargs):
        return [
            dict(key="CONTROL",
                 name="Control",
                 description=gettext("Allows switching PSU on/off"),
                 roles=["admin"],
                 dangerous=True,
                 default_groups=[Permissions.ADMIN_GROUP])
        ]


__plugin_name__ = "PSU Control"
__plugin_pythoncompat__ = ">=2.7,<4"

def __plugin_load__():
    global __plugin_implementation__
    __plugin_implementation__ = PSUControl()

    global __plugin_hooks__
    __plugin_hooks__ = {
        "octoprint.comm.protocol.gcode.queuing": __plugin_implementation__.hook_gcode_queuing,
        "octoprint.comm.protocol.gcode.sent": __plugin_implementation__.hook_gcode_sent,
        "octoprint.comm.protocol.temperatures.received": __plugin_implementation__.hook_temperatures_received,
        "octoprint.comm.protocol.firmware.capabilities": __plugin_implementation__.hook_firmware_capability,
        "octoprint.plugin.softwareupdate.check_config": __plugin_implementation__.get_update_information,
        "octoprint.events.register_custom_events": __plugin_implementation__.register_custom_events,
        "octoprint.access.permissions": __plugin_implementation__.get_additional_permissions,
        "octoprint.cli.commands": cli.commands,
    }

    global __plugin_helpers__
    __plugin_helpers__ = dict(
        get_psu_state = __plugin_implementation__.get_psu_state,
        turn_psu_on = __plugin_implementation__.turn_psu_on,
        turn_psu_off = __plugin_implementation__.turn_psu_off,
        register_plugin = __plugin_implementation__.register_plugin
    )
