#include "barista/sensors.hpp"

#include "barista/board_pins.hpp"

#include "barista/i2c_bus.hpp"

#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

namespace barista {
namespace {

constexpr const char* kTag = "sensors";

// TODO(hardware): measure one litre through the meter and replace this.
// 5880 is the Pi build's unverified default, not a Lite calibration.
constexpr int kPulsesPerLitre = 5880;

// TODO(hardware): per-transducer calibration. These are the plan's nominal
// 0.5–4.5 V ratiometric ends, not a measured zero.
constexpr float kVoltageMin = 0.5f;
constexpr float kVoltageMax = 4.5f;
constexpr float kHeadFullScaleBar = 20.0f;  // 0–2 MPa head transducer
constexpr float kBoilerFullScaleBar = 5.0f;  // 0–0.5 MPa boiler transducer
constexpr float kAdcFullScaleVolts = 4.096f;  // ADS1115 gain 1

i2c_master_dev_handle_t adc = nullptr;

float volts_to_bar(float volts, float full_scale_bar) {
  const float span = kVoltageMax - kVoltageMin;
  float fraction = (volts - kVoltageMin) / span;
  if (fraction < 0) fraction = 0;
  if (fraction > 1) fraction = 1;
  return fraction * full_scale_bar;
}

esp_err_t read_channel(int channel, float* volts) {
  // Single-shot, PGA ±4.096 V (gain 1), 128 SPS. MUX 4 is AIN0, 5 is AIN1.
  const uint8_t mux = channel == 0 ? 0x4 : 0x5;
  const uint8_t msb = static_cast<uint8_t>(0x80 | (mux << 4) | (0x1 << 1) | 0x1);
  const uint8_t cfg[3] = {0x01, msb, 0x83};
  esp_err_t err = i2c_master_transmit(adc, cfg, sizeof(cfg), 50);
  if (err != ESP_OK) return err;
  vTaskDelay(pdMS_TO_TICKS(10));
  const uint8_t reg = 0x00;
  uint8_t raw[2] = {0, 0};
  err = i2c_master_transmit_receive(adc, &reg, 1, raw, 2, 50);
  if (err != ESP_OK) return err;
  const int16_t counts = static_cast<int16_t>((raw[0] << 8) | raw[1]);
  *volts = counts * (kAdcFullScaleVolts / 32768.0f);
  return ESP_OK;
}

}  // namespace

esp_err_t sensors_start() {
  esp_err_t err = i2c_bus_start();
  if (err != ESP_OK) return err;

  i2c_device_config_t dev = {};
  dev.dev_addr_length = I2C_ADDR_BIT_LEN_7;
  dev.device_address = BARISTA_ADS1115_ADDR;
  dev.scl_speed_hz = 400000;
  err = i2c_master_bus_add_device(i2c_bus(), &dev, &adc);
  if (err != ESP_OK) return err;

  // Wiki pinout has no spare GPIO. GPIO6 is schematic net RTC_INT.
  // The flow pulse is not assigned, including not to DI0. See README.
  ESP_LOGW(kTag, "ADS1115 on I2C 0x%02x; flow PCNT is not started (%d pulses/L pending a pin)",
           BARISTA_ADS1115_ADDR, kPulsesPerLitre);
  return ESP_OK;
}

Pressures sensors_read_pressure() {
  Pressures out;
  float head_v = 0;
  float boiler_v = 0;
  if (read_channel(0, &head_v) != ESP_OK || read_channel(1, &boiler_v) != ESP_OK) {
    return out;
  }
  out.head_bar = volts_to_bar(head_v, kHeadFullScaleBar);
  out.boiler_bar = volts_to_bar(boiler_v, kBoilerFullScaleBar);
  out.ok = true;
  return out;
}

Flow sensors_read_flow() {
  // No pulse input is assigned. DI0 is on hold. The result stays not-ok
  // so a caller does not treat a zero as a measured stop.
  Flow out;
  return out;
}

}  // namespace barista
