#include "barista/sensors.hpp"

#include "barista/board_pins.hpp"

#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "driver/pulse_cnt.h"
#include "esp_log.h"
#include "esp_timer.h"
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
pcnt_unit_handle_t counter = nullptr;
int last_pulses = 0;
int64_t pulses_seen = 0;
float total_ml = 0;

// (time, pulses_seen) once per read, enough for a 1 s window at 100 ms reads.
constexpr int64_t kWindowUs = 1000000;
constexpr int kMarks = 32;
struct Mark {
  int64_t us;
  int64_t pulses;
};
Mark marks[kMarks];
int mark_next = 0;
int mark_count = 0;

void note_mark(int64_t now_us, int64_t pulses) {
  marks[mark_next] = Mark{now_us, pulses};
  mark_next = (mark_next + 1) % kMarks;
  if (mark_count < kMarks) ++mark_count;
}

// The newest mark at or before the start of the window, else the oldest.
Mark window_base(int64_t now_us) {
  Mark base = marks[(mark_next - 1 + kMarks) % kMarks];
  for (int i = 0; i < mark_count; ++i) {
    const Mark& mark = marks[(mark_next - 1 - i + kMarks) % kMarks];
    base = mark;
    if (now_us - mark.us >= kWindowUs) break;
  }
  return base;
}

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
  i2c_master_bus_config_t bus_config = {};
  bus_config.i2c_port = I2C_NUM_0;
  bus_config.sda_io_num = static_cast<gpio_num_t>(BARISTA_PIN_SDA);
  bus_config.scl_io_num = static_cast<gpio_num_t>(BARISTA_PIN_SCL);
  bus_config.clk_source = I2C_CLK_SRC_DEFAULT;
  bus_config.glitch_ignore_cnt = 7;
  bus_config.flags.enable_internal_pullup = true;
  i2c_master_bus_handle_t bus = nullptr;
  esp_err_t err = i2c_new_master_bus(&bus_config, &bus);
  if (err != ESP_OK) return err;

  i2c_device_config_t dev = {};
  dev.dev_addr_length = I2C_ADDR_BIT_LEN_7;
  dev.device_address = BARISTA_ADS1115_ADDR;
  dev.scl_speed_hz = 400000;
  err = i2c_master_bus_add_device(bus, &dev, &adc);
  if (err != ESP_OK) return err;

#if !BARISTA_FLOW_GPIO_ASSIGNED
  // Wiki pinout has no spare GPIO. GPIO6 is schematic net RTC_INT.
  // DI0/DI1 are CH422G inputs, not a pulse counter. See firmware/README.md.
  ESP_LOGW(kTag, "ADS1115 on I2C 0x%02x; flow PCNT is not started", BARISTA_ADS1115_ADDR);
  note_mark(esp_timer_get_time(), 0);
  return ESP_OK;
#else
  pcnt_unit_config_t unit = {};
  unit.low_limit = -1;
  unit.high_limit = 30000;
  err = pcnt_new_unit(&unit, &counter);
  if (err != ESP_OK) return err;
  pcnt_chan_config_t chan = {};
  chan.edge_gpio_num = static_cast<gpio_num_t>(BARISTA_PIN_FLOW);
  chan.level_gpio_num = GPIO_NUM_NC;
  pcnt_channel_handle_t channel = nullptr;
  err = pcnt_new_channel(counter, &chan, &channel);
  if (err != ESP_OK) return err;
  // PC817 output is a rising edge per pulse into GPIO6.
  err = pcnt_channel_set_edge_action(
      channel, PCNT_CHANNEL_EDGE_ACTION_INCREASE, PCNT_CHANNEL_EDGE_ACTION_HOLD);
  if (err != ESP_OK) return err;
  pcnt_glitch_filter_config_t filter = {};
  filter.max_glitch_ns = 1000;
  err = pcnt_unit_set_glitch_filter(counter, &filter);
  if (err != ESP_OK) return err;
  err = pcnt_unit_enable(counter);
  if (err != ESP_OK) return err;
  pcnt_unit_clear_count(counter);
  err = pcnt_unit_start(counter);
  note_mark(esp_timer_get_time(), 0);
  ESP_LOGI(kTag, "ADS1115 on I2C 0x%02x, flow PCNT on GPIO%d", BARISTA_ADS1115_ADDR,
           BARISTA_PIN_FLOW);
  return err;
#endif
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
  Flow out;
  if (counter == nullptr) return out;
  int pulses = 0;
  if (pcnt_unit_get_count(counter, &pulses) != ESP_OK) return out;
  const int64_t now = esp_timer_get_time();
  int delta = pulses - last_pulses;
  if (delta < 0) delta += 30000;  // the counter wrapped
  last_pulses = pulses;
  pulses_seen += delta;
  const float ml_per_pulse = 1000.0f / kPulsesPerLitre;
  total_ml += static_cast<float>(delta) * ml_per_pulse;

  const Mark base = window_base(now);
  note_mark(now, pulses_seen);
  const int64_t in_window = pulses_seen - base.pulses;
  const double span = (now - base.us) / 1e6;
  out.window_pulses = static_cast<int>(in_window);
  if (span > 0) {
    out.ml_per_s = static_cast<float>(in_window * ml_per_pulse / span);
  }
  out.total_ml = total_ml;
  out.ok = true;
  return out;
}

}  // namespace barista
