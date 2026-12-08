#pragma once

#include "esp_err.h"

namespace barista {

struct Pressures {
  float head_bar = 0;
  float boiler_bar = 0;
  bool ok = false;
};

struct Flow {
  float ml_per_s = 0;
  float total_ml = 0;
  bool ok = false;
};

// Grove ADS1115 at 5 V, channels A0 (head) and A1 (boiler), gain 1.
// TODO(hardware): V_MIN and V_MAX are the plan's nominal 0.5–4.5 V span.
// Calibrate each transducer before trusting the bar reading.
esp_err_t sensors_start();
Pressures sensors_read_pressure();
Flow sensors_read_flow();

}  // namespace barista
