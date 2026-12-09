#include "barista/display.hpp"
#include "barista/machine.hpp"
#include "barista/now_screen.hpp"
#include "barista/sensors.hpp"
#include "barista/thresholds.hpp"

#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lvgl.h"

#include <algorithm>
#include <cstdio>

namespace {

constexpr const char* kTag = "lite";

void lvgl_tick(void* arg) {
  (void)arg;
  lv_tick_inc(2);
}

void push_view(const barista::Machine& machine, const barista::Pressures& pressure,
               float flow_mls) {
  NowView view{};
  view.label = machine.label();
  view.head_bar = pressure.head_bar;
  view.boiler_bar = pressure.boiler_bar;
  const float flow_for_view = flow_mls;
  const bool brewing = machine.state() == barista::MachineState::Brewing;
  view.brewing = brewing;
  view.heating = machine.state() == barista::MachineState::Heating;
  view.seconds = machine.shot_seconds();
  if (!brewing && !view.heating && !machine.saved().empty()) {
    const barista::SavedShot& last = machine.saved().back();
    view.has_last_shot = true;
    view.last_shot_ml = last.ml;
    view.last_shot_seconds = last.seconds;
  }
  view.flow_mls = flow_for_view;
  view.volume_ml = machine.shot_ml();
  static char detail[48];
  if (machine.state() == barista::MachineState::Heating) {
    std::snprintf(detail, sizeof(detail), "%.1f of 0.8 bar", pressure.boiler_bar);
    view.detail = detail;
  } else if (brewing) {
    view.detail = "Aiming for 25 to 30 s";
  } else {
    view.detail = "";
  }
  static CurveSample curve[480];
  // Between shots, the last saved shot's curve. The working curve can be
  // a flush or a blip that was not saved.
  const auto& points = brewing ? machine.curve() : machine.last_curve();
  int count = static_cast<int>(points.size());
  if (count > 480) count = 480;
  const int start = static_cast<int>(points.size()) - count;
  for (int i = 0; i < count; ++i) {
    curve[i].t = points[start + i].t;
    curve[i].head_bar = points[start + i].head_bar;
  }
  if (brewing) {
    view.live = curve;
    view.live_count = count;
  } else {
    view.last = curve;
    view.last_count = count;
  }
  now_screen_set(view);
}

}  // namespace

extern "C" void app_main(void) {
  ESP_LOGI(kTag, "BaristaOS Lite M1. No Wi-Fi. Hardware is not verified.");
  const esp_err_t sensors = barista::sensors_start();
  const esp_err_t panel = barista::display_start();
  if (sensors != ESP_OK || panel != ESP_OK) {
    ESP_LOGW(kTag, "sensor %s, panel %s", esp_err_to_name(sensors), esp_err_to_name(panel));
  }

  lv_init();
  const esp_timer_create_args_t tick_args = {
      .callback = lvgl_tick,
      .arg = nullptr,
      .dispatch_method = ESP_TIMER_TASK,
      .name = "lvgl",
      .skip_unhandled_events = true,
  };
  esp_timer_handle_t tick = nullptr;
  esp_timer_create(&tick_args, &tick);
  esp_timer_start_periodic(tick, 2000);

  // The RGB framebuffer is flushed by the panel driver once LVGL has a
  // display. Until the hardware is on the bench, the host SDL build is the
  // screen we can look at. See firmware/sim.
  now_screen_build();

  barista::Machine machine;
  double last_total_ml = 0.0;
  while (true) {
    const barista::Pressures pressure = barista::sensors_read_pressure();
    const barista::Flow flow = barista::sensors_read_flow();
    barista::Reading reading;
    if (pressure.ok) {
      reading.head_bar = pressure.head_bar;
      reading.boiler_bar = pressure.boiler_bar;
    }
    if (flow.ok) {
      // Same gate as MachineStateClassifier._gate_flow: two pulses inside
      // the window are flow, even before the rate catches up; none is none.
      reading.flow_from_pulses = flow.window_pulses >= barista::BREW_PULSE_COUNT;
      reading.flow_mls = reading.flow_from_pulses
                             ? std::max<double>(flow.ml_per_s, barista::BREW_FLOW_MLS)
                             : 0.0;
      last_total_ml = flow.total_ml;
    }
    // A failed read keeps the last total, so it is not a volume of zero.
    reading.total_ml = last_total_ml;
    machine.update(esp_timer_get_time() / 1e6, reading);
    push_view(machine, pressure, flow.ml_per_s);
    lv_timer_handler();
    vTaskDelay(pdMS_TO_TICKS(100));
  }
}
