#pragma once

#include <cstdint>

#include "esp_err.h"

namespace barista {

struct Pressures {
  float head_bar = 0;
  float boiler_bar = 0;
  bool ok = false;
};

struct Flow {
  // Rate over the last second of pulses, like the Pi's 1 s window. A 100 ms
  // loop tick sees zero pulses on many ticks of an espresso (about 9 per
  // second at 5880 per litre), which would read as no flow.
  float ml_per_s = 0;
  // Lifetime volume, from the pulse count in double, so it does not lose
  // precision as uptime grows.
  double total_ml = 0;
  // Lifetime pulse count. The core times shots from this.
  int64_t pulses = 0;
  double ml_per_pulse = 0;
  // Pulses in the last second, for the classifier's two-pulse gate.
  int window_pulses = 0;
  bool ok = false;
};

// ADS1115 channels A0 (head) and A1 (boiler), PGA ±6.144 V.
// TODO(hardware): V_MIN and V_MAX are the plan's nominal 0.5–4.5 V span.
// Calibrate each transducer before trusting the bar reading. 0-5 V
// inputs are safe only with the I2C terminal's VOUT set to 5 V, which
// is the converter's VDD. Check it first; see firmware/README.md.
esp_err_t sensors_start();
Pressures sensors_read_pressure();
Flow sensors_read_flow();

}  // namespace barista
