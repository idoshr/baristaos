#pragma once

#include <cstdint>

// Screen auto-detection. Plain C++ so the host tests cover the decision.
//
// The RGB data lines are outputs and cannot tell whether a panel is on
// the ribbon. The GT911 touch controller is on that ribbon and answers
// on the shared I2C bus, at 0x5D or 0x14 depending on the INT level when
// its reset is released. Wiki, Precautions lists 0x5D as occupied.
// The CH422G (0x24) drives the panel and touch resets; without it there
// is no way to bring the panel up, so it is required too.

namespace barista {

constexpr uint8_t kGt911AddrPrimary = 0x5D;
constexpr uint8_t kGt911AddrBackup = 0x14;

enum class DisplayMode { Auto, Always, Never };

struct DisplayProbe {
  bool ch422g = false;
  bool gt911 = false;
};

inline bool display_should_start(DisplayMode mode, const DisplayProbe& probe) {
  switch (mode) {
    case DisplayMode::Never:
      return false;
    case DisplayMode::Always:
      return true;
    case DisplayMode::Auto:
      return probe.ch422g && probe.gt911;
  }
  return false;
}

inline const char* display_mode_name(DisplayMode mode) {
  switch (mode) {
    case DisplayMode::Never:
      return "never";
    case DisplayMode::Always:
      return "always";
    case DisplayMode::Auto:
      return "auto";
  }
  return "?";
}

}  // namespace barista
