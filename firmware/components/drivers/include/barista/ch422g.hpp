#pragma once

#include <cstdint>

// WCH CH422G datasheet, set-system-parameter command. The I2C address is
// the command: 0x24 writes the system byte, 0x38 writes IO7..IO0, 0x26
// reads IO7..IO0.
// https://www.wch-ic.com/downloads/CH422DS1_PDF.html
// Bit 0 of the system byte is IO_OE. 0: IO7..IO0 are inputs. 1: they are
// outputs. The bit covers all eight pins. There is no per-pin direction.
//
// Waveshare ESP32-S3-Touch-LCD-4.3B wiki, Pinouts:
// EXIO1 TP_RST, EXIO2 DISP, EXIO3 LCD_RST, EXIO4 SD_CS are board outputs.
// EXIO0 is DI0 and EXIO5 is DI1.
// The IO_Test section reads DI only after setting IO0-IO7 to input mode,
// which is the opposite of the output mode the panel controls need.
// https://www.waveshare.com/wiki/ESP32-S3-Touch-LCD-4.3B

namespace barista {

constexpr uint8_t kCh422SetSys = 0x24;
constexpr uint8_t kCh422WriteIo = 0x38;
constexpr uint8_t kCh422ReadIo = 0x26;
constexpr uint8_t kCh422IoOe = 0x01;

constexpr uint8_t kExioDi0 = 1u << 0;
constexpr uint8_t kExioTpRst = 1u << 1;
constexpr uint8_t kExioDisp = 1u << 2;
constexpr uint8_t kExioLcdRst = 1u << 3;
constexpr uint8_t kExioSdCs = 1u << 4;
constexpr uint8_t kExioDi1 = 1u << 5;

struct Ch422PanelConfig {
  uint8_t sys;
  uint8_t io;
  // False while IO_OE is set: DI0 and DI1 are outputs and cannot be read.
  bool di_are_inputs;
};

// Panel on. EXIO1-4 are driven high. DI0 and DI1 cannot be inputs at the
// same time, so this mode does not claim they can be read. Their latch
// bits stay clear; they are still driven because IO_OE is global.
inline Ch422PanelConfig ch422_panel_on() {
  constexpr uint8_t io = static_cast<uint8_t>(kExioTpRst | kExioDisp | kExioLcdRst | kExioSdCs);
  return Ch422PanelConfig{kCh422IoOe, io, false};
}

// First half of the touch reset used for screen detection: TP_RST low,
// backlight off. SD_CS stays high so a card in the socket never drives
// MISO, which is the flow input.
inline Ch422PanelConfig ch422_touch_reset_hold() {
  constexpr uint8_t io = static_cast<uint8_t>(kExioLcdRst | kExioSdCs);
  return Ch422PanelConfig{kCh422IoOe, io, false};
}

// Second half: TP_RST released so the GT911 can answer, backlight still
// off until the panel is known to be there.
inline Ch422PanelConfig ch422_touch_released() {
  constexpr uint8_t io = static_cast<uint8_t>(kExioTpRst | kExioLcdRst | kExioSdCs);
  return Ch422PanelConfig{kCh422IoOe, io, false};
}

}  // namespace barista
