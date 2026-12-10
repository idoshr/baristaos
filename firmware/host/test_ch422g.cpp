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
