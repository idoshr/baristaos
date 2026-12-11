#pragma once

#include "barista/display_detect.hpp"
#include "esp_err.h"
#include "esp_lcd_panel_ops.h"

namespace barista {

// The Screen choice in menuconfig (BaristaOS Lite > Screen).
DisplayMode display_mode_from_config();

// Resets the GT911 through the CH422G and probes the shared I2C bus.
// Leaves the backlight off. Needs nothing started first.
DisplayProbe display_probe();

// RGB panel for the Waveshare 4.3 inch board. See board_pins.hpp for the
// source of the pin map. Not verified on hardware.
// Returns an error, with the panel released, when the backlight could not
// be switched on; the caller then runs headless.
esp_err_t display_start();
// Undo display_start: backlight off and the panel released.
void display_stop();
esp_lcd_panel_handle_t display_panel();

}  // namespace barista
