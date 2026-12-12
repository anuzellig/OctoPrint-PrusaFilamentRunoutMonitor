# coding=utf-8
import re
from threading import Lock, Thread

import octoprint.plugin
import requests
from flask import jsonify
from octoprint.access.permissions import Permissions
from octoprint.events import Events


TOOL_SELECT = re.compile(r"^(?:N\d+\s*)?T(\d+)(?=\s|[A-Z*]|$)", re.IGNORECASE)
EXTRUDING_MOVE = re.compile(
    r"^(?:N\d+\s*)?G0?[0-3](?=\s|[A-Z]).*E\s*[+-]?[\d.]",
    re.IGNORECASE,
)
FILAMENT_STATUS = re.compile(
    r"(?:echo:\s*)?T(\d+)\s+extruder:\s*(PRESENT|ABSENT)\s+side:\s*(PRESENT|ABSENT)",
    re.IGNORECASE,
)
ACKNOWLEDGEMENT = re.compile(r"^ok(?:\s|$)", re.IGNORECASE)
XL_NO_ACTIVE_TOOL = re.compile(r"echo:\s*Invalid extruder\s+-1", re.IGNORECASE)
RESEND = re.compile(r"^(?:Resend|rs\b)", re.IGNORECASE)
FILAMENT_CHECK_TAG = "prusafilamentrunoutmonitor:filament_check"
PUSHOVER_MESSAGE_URL = "https://api.pushover.net/1/messages.json"


class FilamentCheck:
    def __init__(self, comm, tools):
        self.comm = comm
        self.tools = tools
        self.reports = None
        self.cancelling = False


class PrusafilamentrunoutmonitorPlugin(octoprint.plugin.SettingsPlugin,
    octoprint.plugin.AssetPlugin,
    octoprint.plugin.TemplatePlugin,
    octoprint.plugin.SimpleApiPlugin,
    octoprint.plugin.EventHandlerPlugin
):
    def __init__(self):
        super().__init__()
        self._processing = False
        self._runout_notified = False
        self._filament_check = None
        self._filament_lock = Lock()
        self._cancelled_check_comm = None
        self._prusa_xl_comm = None
        self._temperature_poll_comm = None

    # ~~ SettingsPlugin mixin

    def get_settings_version(self):
        return 1

    def on_settings_migrate(self, target, current):
        if current is None or current < 1:
            self._settings.set(["x_positions"], [self._settings.get(["x_position"])])
            self._settings.set(["y_positions"], [self._settings.get(["y_position"])])

    def get_settings_defaults(self):
        return {
            "x_position": "42.00",
            "y_position": "-7.00",
            "x_positions": ["42.00"],
            "y_positions": ["-7.00"],
            "check_filament_before_print": True,
            "pushover_enabled": False,
            "pushover_app_token": "",
            "pushover_user_key": "",
        }

    def get_settings_restricted_paths(self):
        return {"admin": [["pushover_app_token"], ["pushover_user_key"]]}

    # ~~ AssetPlugin mixin

    def get_assets(self):
        return {
            "js": ["js/prusafilamentrunoutmonitor.js"]
        }

    # ~~ TemplatePlugin mixin

    def get_template_configs(self):
        return [dict(
            type="settings",
            name=__plugin_name__,
            template="prusafilamentrunoutmonitor_settings.jinja2",
            plugin_id=self._identifier,
            version=self._plugin_version,
        )]

    # ~~ Event Handler Plugin

    def on_event(self, event, payload):
        if (
            event == Events.PRINTER_STATE_CHANGED
            and payload.get("state_id") == "CANCELLING"
        ):
            with self._filament_lock:
                check = self._filament_check
                if check is not None and not check.cancelling and check.comm.isCancelling():
                    self._cancelled_check_comm = check.comm
                else:
                    check = None
            if check is not None:
                self._finish_filament_check(check)
        elif event in (Events.DISCONNECTED, Events.PRINT_FAILED):
            self._runout_notified = False
            with self._filament_lock:
                check = self._filament_check
            if check is not None and not check.comm.isOperational():
                self._finish_filament_check(check)
            if event == Events.DISCONNECTED:
                self._cancelled_check_comm = None
                self._prusa_xl_comm = None
                self._temperature_poll_comm = None

        if event in [Events.PRINT_STARTED, Events.PRINT_DONE, Events.PRINT_CANCELLED, Events.PRINT_RESUMED]:
            self._plugin_manager.send_plugin_message(self._identifier, {'filamentrunout': False})
            self._processing = False
            self._runout_notified = False

    # ~~ Pushover notifications

    def get_api_commands(self):
        return {"test_pushover": ["token", "user"]}

    def is_api_protected(self):
        return True

    def on_api_command(self, command, data):
        if command != "test_pushover":
            return
        if not Permissions.SETTINGS.can():
            return jsonify(error="Settings permission required"), 403

        token = data.get("token")
        user = data.get("user")
        if not isinstance(token, str) or not isinstance(user, str):
            return jsonify(error="An application token and a user or group key are required"), 400

        token, user = token.strip(), user.strip()
        if not token or not user:
            return jsonify(error="An application token and a user or group key are required"), 400

        payload = {
            "token": token,
            "user": user,
            "title": f"{__plugin_name__} test",
            "message": "This is a test notification from OctoPrint.",
        }
        if not self._send_pushover(payload):
            return jsonify(error="Pushover test notification failed"), 502

        return jsonify(success=True)

    def _notify_pushover(self, title, message):
        if not self._settings.get_boolean(["pushover_enabled"]):
            return

        token = str(self._settings.get(["pushover_app_token"]) or "").strip()
        user = str(self._settings.get(["pushover_user_key"]) or "").strip()
        if not token or not user:
            self._logger.warning("Pushover notifications require an app token and a user or group key.")
            return

        payload = {"token": token, "user": user, "title": title, "message": message}
        Thread(
            target=self._send_pushover,
            args=(payload,),
            name="prusa-filament-pushover",
            daemon=True,
        ).start()

    def _send_pushover(self, payload):
        try:
            response = requests.post(
                PUSHOVER_MESSAGE_URL, data=payload, timeout=5, allow_redirects=False
            )
            if response.status_code != 200:
                self._logger.warning(
                    "Pushover rejected the notification (HTTP %s).", response.status_code
                )
                return False
            result = response.json()
            if not isinstance(result, dict) or result.get("status") != 1:
                self._logger.warning("Pushover did not accept the notification.")
                return False
        except (requests.RequestException, ValueError):
            self._logger.warning("Could not deliver the Pushover notification.")
            return False
        return True

    # ~~ Pre-print filament check

    def before_print_started(self, comm, script_type, script_name, *args, **kwargs):
        if script_type != "gcode" or script_name != "beforePrintStarted" or not comm.isStarting():
            return

        self._cancelled_check_comm = None
        self._plugin_manager.send_plugin_message(
            self._identifier, {"filamentrunout": False, "clear_preflight": True}
        )
        if not self._settings.get_boolean(["check_filament_before_print"]):
            return

        job_file = self._printer.get_current_job().get("file") or {}
        if job_file.get("origin") != "local" or not job_file.get("path"):
            return

        try:
            path = self._file_manager.path_on_disk("local", job_file["path"])
            tools = self._tools_in_file(path)
        except (OSError, ValueError):
            self._logger.exception("Could not read the G-code for the M119 F check")
            return

        # This hook runs synchronously before OctoPrint queues the startup script.
        if not comm.set_job_on_hold(True):
            return

        check = FilamentCheck(comm, tools)
        with self._filament_lock:
            self._filament_check = check
        try:
            if comm.sendCommand(
                "M119 F", tags={"source:plugin", f"plugin:{self._identifier}", FILAMENT_CHECK_TAG}
            ):
                return
        except Exception:
            self._logger.exception("Could not send the M119 F check")
        self._finish_filament_check(check)

    @staticmethod
    def _tools_in_file(path):
        tools = set()
        selected_tool = False
        with open(path, encoding="utf-8-sig", errors="replace") as gcode:
            for line in gcode:
                command = line.partition(";")[0].lstrip()
                tool = TOOL_SELECT.match(command)
                if tool:
                    index = int(tool[1])
                    # T255 parks the current tool on the Prusa XL.
                    if index != 255:
                        tools.add(index)
                        selected_tool = True
                elif not selected_tool and EXTRUDING_MOVE.match(command):
                    tools.add(0)
        return tools or {0}

    def _finish_filament_check(self, check):
        with self._filament_lock:
            if self._filament_check is not check:
                return
            self._filament_check = None
        # Releasing the hold can call back into the communication hooks.
        check.comm.set_job_on_hold(False)

    def _cancel_filament_check(self, check, missing_tools):
        comm = check.comm
        try:
            # The job has not moved, so cancellation can complete without a position query.
            comm.cancelPrint(
                disable_log_position=True, tags={"source:plugin", f"plugin:{self._identifier}"}
            )
        except Exception:
            self._logger.exception("Could not cancel the print after the M119 F check")
        finally:
            with self._filament_lock:
                check.cancelling = False
            if comm.isCancelling() or not comm.isOperational():
                self._finish_filament_check(check)

        self._plugin_manager.send_plugin_message(
            self._identifier, {"filamentrunout": True, "missing_tools": missing_tools}
        )
        self._notify_pushover(
            "Filament missing before print",
            f"Print blocked. Load filament in {', '.join(missing_tools)}, then retry the print.",
        )

    def firmware_info(self, comm, firmware_name, firmware_data, *args, **kwargs):
        model = firmware_data.get("MACHINE_TYPE", "").lower().replace("-", " ")
        if firmware_name.lower().startswith("prusa-firmware-buddy") and model == "prusa xl":
            self._prusa_xl_comm = comm

    def gcode_sending(self, comm, phase, cmd, cmd_type, gcode, *args, tags=None, **kwargs):
        tags = tags or set()
        # After cancelling a held start, OctoPrint can still drain the startup queue.
        if comm is self._cancelled_check_comm and (
            "script:beforePrintStarted" in tags or "source:file" in tags
        ):
            return (None,)

        if FILAMENT_CHECK_TAG in tags:
            with self._filament_lock:
                check = self._filament_check
                if check is None or check.comm is not comm:
                    return (None,)
                check.reports = {}

        if comm is self._prusa_xl_comm:
            # Attribute an unnumbered reply only on links with one outstanding acknowledgement.
            if (
                getattr(comm, "_ack_max", None) == 1
                and cmd_type == "temperature_poll"
                and cmd.strip().upper() == "M105"
            ):
                self._temperature_poll_comm = comm
            else:
                self._temperature_poll_comm = None

    def _receive_filament_status(self, comm, line):
        with self._filament_lock:
            check = self._filament_check
            if check is None or check.comm is not comm:
                return False
            if check.reports is None:
                return True

            ack = ACKNOWLEDGEMENT.match(line)
            status = FILAMENT_STATUS.fullmatch(line[ack.end():].strip() if ack else line)
            if status:
                tool, extruder, side = status.groups()
                check.reports[int(tool)] = extruder.upper() == side.upper() == "PRESENT"
            if not ack:
                return True

            reports, check.reports = check.reports, None
            # Older firmware acknowledges M119 but only reports endstops.
            missing = sorted(tool for tool in check.tools if not reports.get(tool)) if reports else []
            if missing:
                # Keep the hold until cancellation has taken ownership of the job queue.
                check.cancelling = True
                self._cancelled_check_comm = comm

        if missing:
            self._cancel_filament_check(check, [f"tool {tool + 1}" for tool in missing])
        else:
            self._finish_filament_check(check)
        return True

    # ~~ GCode received hook
    def process_gcode(self, comm, line, *args, **kwargs):
        received = line.strip()
        if self._temperature_poll_comm is not None and comm is self._temperature_poll_comm:
            if XL_NO_ACTIVE_TOOL.fullmatch(received):
                self._temperature_poll_comm = None
                return "echo: M105 temperature poll skipped while no tool is picked up"
            if received in ("", "wait") or ACKNOWLEDGEMENT.match(received) or RESEND.match(received):
                self._temperature_poll_comm = None

        if self._receive_filament_status(comm, received):
            return line

        if line.strip() == "ok":
            self._runout_notified = False

        # handle starting position monitoring
        if line.strip() == "echo:busy: processing" and self._printer.is_printing() and not self._processing:
            self._logger.debug("Enabling position monitor")
            self._processing = True
        # handle stopping position monitoring
        elif self._processing and line.strip() == "ok":
            self._logger.debug("Received ok while monitoring, disabling position monitor.")
            self._processing = False
            self._plugin_manager.send_plugin_message(self._identifier, {'filamentrunout': False})
        # check for position report match
        elif self._processing and any(any(line.strip().startswith(f"X:{x} Y:{y}") for y in self._settings.get(['y_positions'])) for x in self._settings.get(['x_positions'])):
            self._logger.debug("Parked position matched")

            fileposition = comm.getFilePosition() if comm else None
            progress = comm.getPrintProgress() if comm else None
            job_data = self._printer.get_current_job()

            payload = job_data.get("file")
            payload["owner"] = ""
            payload["user"] = job_data.get("user")
            payload["fileposition"] = fileposition
            payload["progress"] = progress
            self._logger.debug("Firing pause on event bus.")
            self._event_bus.fire(Events.PRINT_PAUSED, payload)

            self._plugin_manager.send_plugin_message(self._identifier, {'filamentrunout': True})
            self._processing = False
            if not self._runout_notified:
                self._runout_notified = True
                self._notify_pushover(
                    "Filament runout",
                    "Replace the filament and resume the print when ready.",
                )

        return line

    # ~~ Softwareupdate hook

    def get_update_information(self):
        return {
            "prusafilamentrunoutmonitor": {
                "displayName": __plugin_name__,
                "displayVersion": self._plugin_version,

                # version check: github repository
                "type": "github_release",
                "user": "jneilliii",
                "repo": "OctoPrint-PrusaFilamentRunoutMonitor",
                "current": self._plugin_version,

                # update method: pip
                "pip": "https://github.com/jneilliii/OctoPrint-PrusaFilamentRunoutMonitor/archive/{target_version}.zip",
            }
        }


__plugin_name__ = "Prusa Filament Runout - Customized"
__plugin_pythoncompat__ = ">=3,<4"  # Only Python 3

def __plugin_load__():
    global __plugin_implementation__
    __plugin_implementation__ = PrusafilamentrunoutmonitorPlugin()

    global __plugin_hooks__
    __plugin_hooks__ = {
        "octoprint.comm.protocol.firmware.info": __plugin_implementation__.firmware_info,
        "octoprint.comm.protocol.scripts": __plugin_implementation__.before_print_started,
        "octoprint.comm.protocol.gcode.sending": __plugin_implementation__.gcode_sending,
        "octoprint.comm.protocol.gcode.received": (__plugin_implementation__.process_gcode, 1),
        "octoprint.plugin.softwareupdate.check_config": __plugin_implementation__.get_update_information
    }
