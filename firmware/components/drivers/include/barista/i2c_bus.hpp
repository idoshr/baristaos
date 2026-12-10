#pragma once

#include "esp_err.h"
#include "driver/i2c_master.h"

namespace barista {

// One I2C_NUM_0 bus for the ADS1115 and the CH422G. A second
// i2c_new_master_bus on the same port fails, so both drivers share this.
esp_err_t i2c_bus_start();
i2c_master_bus_handle_t i2c_bus();

}  // namespace barista
