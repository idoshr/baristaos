#pragma once

#include "esp_err.h"
#include "esp_lcd_panel_ops.h"

namespace barista {

// RGB panel for the Waveshare 4.3 inch board. See board_pins.hpp for the
// source of the pin map. Not verified on hardware.
esp_err_t display_start();
esp_lcd_panel_handle_t display_panel();

}  // namespace barista
