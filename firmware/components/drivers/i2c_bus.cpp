#include "barista/i2c_bus.hpp"

#include "barista/board_pins.hpp"

#include "driver/gpio.h"

namespace barista {
namespace {

i2c_master_bus_handle_t bus = nullptr;

}  // namespace

esp_err_t i2c_bus_start() {
  if (bus != nullptr) return ESP_OK;
  i2c_master_bus_config_t config = {};
  config.i2c_port = I2C_NUM_0;
  config.sda_io_num = static_cast<gpio_num_t>(BARISTA_PIN_SDA);
  config.scl_io_num = static_cast<gpio_num_t>(BARISTA_PIN_SCL);
  config.clk_source = I2C_CLK_SRC_DEFAULT;
  config.glitch_ignore_cnt = 7;
  config.flags.enable_internal_pullup = true;
  return i2c_new_master_bus(&config, &bus);
}

i2c_master_bus_handle_t i2c_bus() { return bus; }

}  // namespace barista
