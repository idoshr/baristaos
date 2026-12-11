#include "barista/board_pins.hpp"
#include "barista/display.hpp"
#include "barista/machine.hpp"
#include "barista/now_screen.hpp"
#include "barista/sensors.hpp"
#include "barista/thresholds.hpp"

#include "esp_heap_caps.h"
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

// The RGB driver copies a drawn area into its PSRAM framebuffer before
// draw_bitmap returns, so the buffer is free as soon as the call ends.
void lvgl_flush(lv_display_t* display, const lv_area_t* area, uint8_t* pixels) {
  auto panel = static_cast<esp_lcd_panel_handle_t>(lv_display_get_user_data(display));
  esp_lcd_panel_draw_bitmap(panel, area->x1, area->y1, area->x2 + 1, area->y2 + 1, pixels);
  lv_display_flush_ready(display);
}

bool lvgl_attach_panel(esp_lcd_panel_handle_t panel) {
  // Two partial buffers of 40 lines each, RGB565.
  constexpr size_t kLines = 40;
  constexpr size_t kBytes = BARISTA_LCD_H_RES * kLines * sizeof(uint16_t);
  void* first = heap_caps_malloc(kBytes, MALLOC_CAP_SPIRAM);
  void* second = heap_caps_malloc(kBytes, MALLOC_CAP_SPIRAM);
  lv_display_t* display = lv_display_create(BARISTA_LCD_H_RES, BARISTA_LCD_V_RES);
  if (first == nullptr || second == nullptr || display == nullptr) return false;
  lv_display_set_user_data(display, panel);
  lv_display_set_flush_cb(display, lvgl_flush);
  lv_display_set_buffers(display, first, second, kBytes, LV_DISPLAY_RENDER_MODE_PARTIAL);
  return true;
}

// One JSON line per saved shot on the serial console. With no screen this
// is the only output, and it is what a side-by-side run against the Pi reads.
void log_new_shots(const barista::Machine& machine, size_t* logged) {
  const auto& saved = machine.saved();
  for (; *logged < saved.size(); ++*logged) {
    const barista::SavedShot& shot = saved[*logged];
    std::printf(
        "{\"event\":\"shot\",\"uptime_s\":%.1f,\"seconds\":%.1f,\"ml\":%.1f,"
        "\"peak_head_bar\":%.2f,\"peak_boiler_bar\":%.2f,\"peak_flow_mls\":%.2f}\n",
        esp_timer_get_time() / 1e6, shot.seconds, shot.ml, shot.peak_head_bar,
        shot.peak_boiler_bar, shot.peak_flow_mls);
  }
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
  if (sensors != ESP_OK) {
    ESP_LOGW(kTag, "sensors %s", esp_err_to_name(sensors));
  }

  // Probe even in "never" mode: the reset sequence also holds the TF card
  // deselected, which keeps MISO (the flow input) free.
  const barista::DisplayMode mode = barista::display_mode_from_config();
  const barista::DisplayProbe probe = barista::display_probe();
  bool screen = barista::display_should_start(mode, probe);
  ESP_LOGI(kTag, "screen mode %s: %s", barista::display_mode_name(mode),
           screen ? "starting panel" : "headless");

  if (screen) {
    const esp_err_t panel = barista::display_start();
    if (panel != ESP_OK) {
      ESP_LOGW(kTag, "panel %s, running headless", esp_err_to_name(panel));
      screen = false;
    }
  }

  if (screen) {
    lv_init();
    if (!lvgl_attach_panel(barista::display_panel())) {
      ESP_LOGW(kTag, "LVGL display buffers did not allocate, running headless");
      screen = false;
    }
  }

  if (screen) {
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
    now_screen_build();
  }

  barista::Machine machine;
  double last_total_ml = 0.0;
  size_t shots_logged = 0;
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
    log_new_shots(machine, &shots_logged);
    if (screen) {
      push_view(machine, pressure, flow.ml_per_s);
      lv_timer_handler();
    }
    vTaskDelay(pdMS_TO_TICKS(100));
  }
}
