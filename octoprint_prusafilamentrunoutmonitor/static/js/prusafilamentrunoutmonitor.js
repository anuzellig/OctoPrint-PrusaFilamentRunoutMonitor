/*
 * View model for Prusa Filament Runour Monitor
 *
 * Author: jneilliii
 * License: AGPLv3
 */
$(function () {
    const settingsSelector = "[data-prusa-filament-runout-settings]";

    function PrusafilamentrunoutmonitorViewModel(parameters) {
        var self = this;
        const form = $(settingsSelector);
        const pluginId = form.attr("data-prusa-filament-runout-settings") || "prusafilamentrunoutmonitor-custom";
        self.settingsViewModel = parameters[0];
        self.popup = undefined;
        self.preflightPopup = undefined;

        self.pluginSettings = function () {
            return self.settingsViewModel.settings.plugins[pluginId];
        };

        self.pushoverTestInProgress = ko.observable(false);
        self.pushoverTestStatus = ko.observable("");

        self.canTestPushover = function () {
            const settings = self.pluginSettings();
            return !self.pushoverTestInProgress()
                && !!String(settings.pushover_app_token() || "").trim()
                && !!String(settings.pushover_user_key() || "").trim();
        };

        self.testPushover = function () {
            if (!self.canTestPushover()) {
                return;
            }

            const settings = self.pluginSettings();
            self.pushoverTestInProgress(true);
            self.pushoverTestStatus(gettext("Sending test notification…"));
            OctoPrint.simpleApiCommand(pluginId, "test_pushover", {
                token: settings.pushover_app_token(),
                user: settings.pushover_user_key()
            }).done(function () {
                self.pushoverTestStatus(gettext("Pushover accepted the test notification. Check your device."));
            }).fail(function (response) {
                if (response.status === 401 || response.status === 403) {
                    self.pushoverTestStatus(gettext("Sign in with permission to change OctoPrint settings to send a test."));
                } else {
                    self.pushoverTestStatus(gettext("Could not send the test notification. Check your Pushover credentials and the OctoPrint log."));
                }
            }).always(function () {
                self.pushoverTestInProgress(false);
            });
        };

        self.add_position = function() {
            const x_position = form.find("#pfrm_x_position input").val();
            const y_position = form.find("#pfrm_y_position input").val();
            const settings = self.pluginSettings();
            const x_index = settings.x_positions.indexOf(x_position);
            const y_index = settings.y_positions.indexOf(y_position);
            if (x_position !== "" && y_position !== "") {
                // make sure position isn't already entered.
                if ((x_index !== y_index) || (x_index + y_index === -2)) {
                    settings.x_positions.push(x_position);
                    settings.y_positions.push(y_position);
                }
                form.find("#pfrm_x_position input, #pfrm_y_position input").val("");
                form.find("#pfrm_x_position, #pfrm_y_position").removeClass("error");
            } else {
                if (x_position === "") {
                    form.find("#pfrm_x_position").addClass("error");
                }
                if (y_position === "") {
                    form.find("#pfrm_y_position").addClass("error");
                }
            }
        };

        self.remove_position = function(idx) {
            const settings = self.pluginSettings();
            settings.x_positions.splice(idx, 1);
            settings.y_positions.splice(idx, 1);
        };

        self.onDataUpdaterPluginMessage = function (plugin, data) {
            if (plugin !== pluginId) {
                return;
            }

            const popup = data.missing_tools || data.clear_preflight ? "preflightPopup" : "popup";
            if (typeof self[popup] !== "undefined") {
                self[popup].remove();
                self[popup] = undefined;
            }

            if (data.filamentrunout) {
                const message = data.missing_tools
                    ? gettext('Print blocked. Load filament in %s, then retry the print.')
                        .replace('%s', data.missing_tools.join(', '))
                    : gettext('Filament runout has occurred, please replace filament and resume printing when ready.');
                self[popup] = new PNotify({
                    title: 'Prusa Filament Runout - Customized',
                    text: message,
                    type: 'info',
                    hide: false
                });
            }
        };
    }

    OCTOPRINT_VIEWMODELS.push({
        construct: PrusafilamentrunoutmonitorViewModel,
        dependencies: ["settingsViewModel"],
        elements: [settingsSelector]
    });
});
