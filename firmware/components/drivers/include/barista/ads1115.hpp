#pragma once

#include <cstdint>

// TI ADS1115 datasheet (SBAS444), config register.
// PGA[2:0] = 000 selects the ±6.144 V full-scale range.
// That range does not change the absolute maximum: an analog input
// must stay within GND−0.3 V to VDD+0.3 V.

namespace barista {

constexpr float kAdcFullScaleVolts = 6.144f;
constexpr int kAdcPositiveFullCount = 32768;

// OS=1, MUX in bits 6:4, PGA bits 3:1 clear, MODE=1 (single-shot).
inline uint8_t ads1115_config_msb(uint8_t mux) {
  return static_cast<uint8_t>(0x80u | static_cast<uint8_t>(mux << 4) | 0x01u);
}

inline bool ads1115_pga_is_6v144(uint8_t msb) { return (msb & 0x0eu) == 0; }

inline float ads1115_counts_to_volts(int16_t counts) {
  return static_cast<float>(counts) * (kAdcFullScaleVolts / static_cast<float>(kAdcPositiveFullCount));
}

}  // namespace barista
