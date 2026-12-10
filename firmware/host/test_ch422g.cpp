#include "barista/ads1115.hpp"
#include "barista/board_pins.hpp"
#include "barista/ch422g.hpp"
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

TEST_CASE("flow pulse stays off and names TF MISO as the candidate") {
  CHECK(BARISTA_FLOW_GPIO_ASSIGNED == 0);
  CHECK(BARISTA_PIN_TF_MISO == 13);
  CHECK(BARISTA_PIN_TF_MOSI == 11);
  CHECK(BARISTA_PIN_TF_SCK == 12);
}
