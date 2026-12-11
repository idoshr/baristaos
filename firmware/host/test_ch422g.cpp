#include "barista/ads1115.hpp"
#include "barista/board_pins.hpp"
#include "barista/ch422g.hpp"
#include "barista/display_detect.hpp"
#include "doctest.h"

TEST_CASE("CH422G IO direction is one bit for every EXIO pin") {
  const barista::Ch422PanelConfig panel = barista::ch422_panel_on();
  CHECK(panel.sys == barista::kCh422IoOe);
  CHECK(panel.di_are_inputs == false);
  CHECK((panel.io & barista::kExioTpRst) != 0);
  CHECK((panel.io & barista::kExioDisp) != 0);
  CHECK((panel.io & barista::kExioLcdRst) != 0);
  CHECK((panel.io & barista::kExioSdCs) != 0);
  // DI latch bits are clear. The pins are still outputs while IO_OE is set.
  CHECK((panel.io & barista::kExioDi0) == 0);
  CHECK((panel.io & barista::kExioDi1) == 0);
}

TEST_CASE("ADS1115 PGA is the 6.144 V range") {
  const uint8_t msb = barista::ads1115_config_msb(0x4);
  CHECK(msb == 0xC1);
  CHECK(barista::ads1115_pga_is_6v144(msb));
  const float full = barista::ads1115_counts_to_volts(32767);
  CHECK(full > 6.1f);
  CHECK(full < barista::kAdcFullScaleVolts);
  const int counts = static_cast<int>(4.5f / barista::kAdcFullScaleVolts * 32768.0f);
  CHECK(counts < 32767);
  CHECK(barista::ads1115_counts_to_volts(static_cast<int16_t>(counts)) > 4.4f);
}

TEST_CASE("flow pulse is on by default on TF MISO") {
  // Host builds have no sdkconfig.h and mirror the Kconfig default.
  CHECK(BARISTA_FLOW_GPIO_ASSIGNED == 1);
  CHECK(BARISTA_PIN_FLOW == BARISTA_PIN_TF_MISO);
  CHECK(BARISTA_PIN_TF_MISO == 13);
  CHECK(BARISTA_PIN_TF_MOSI == 11);
  CHECK(BARISTA_PIN_TF_SCK == 12);
}

TEST_CASE("touch reset sequence keeps the backlight off and the TF card deselected") {
  const barista::Ch422PanelConfig hold = barista::ch422_touch_reset_hold();
  const barista::Ch422PanelConfig released = barista::ch422_touch_released();
  CHECK(hold.sys == barista::kCh422IoOe);
  CHECK(released.sys == barista::kCh422IoOe);
  CHECK((hold.io & barista::kExioTpRst) == 0);
  CHECK((released.io & barista::kExioTpRst) != 0);
  CHECK((hold.io & barista::kExioDisp) == 0);
  CHECK((released.io & barista::kExioDisp) == 0);
  // SD_CS high: a card in the socket never drives MISO, the flow input.
  CHECK((hold.io & barista::kExioSdCs) != 0);
  CHECK((released.io & barista::kExioSdCs) != 0);
  CHECK((barista::ch422_panel_on().io & barista::kExioSdCs) != 0);
}

TEST_CASE("screen starts in auto mode only when the CH422G and the GT911 answer") {
  using barista::DisplayMode;
  using barista::DisplayProbe;
  const DisplayProbe none{false, false};
  const DisplayProbe expander_only{true, false};
  const DisplayProbe both{true, true};
  CHECK(barista::display_should_start(DisplayMode::Auto, both));
  CHECK_FALSE(barista::display_should_start(DisplayMode::Auto, expander_only));
  CHECK_FALSE(barista::display_should_start(DisplayMode::Auto, none));
  CHECK(barista::display_should_start(DisplayMode::Always, none));
  CHECK_FALSE(barista::display_should_start(DisplayMode::Never, both));
  CHECK(barista::kGt911AddrPrimary == 0x5D);
  CHECK(barista::kGt911AddrBackup == 0x14);
}
