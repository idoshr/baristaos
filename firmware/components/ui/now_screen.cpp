#include "barista/now_screen.hpp"

#include "barista/chart_scale.hpp"
#include "barista/thresholds.hpp"

#include "lvgl.h"

#include <cmath>
#include <cstdio>

namespace {

lv_obj_t* label_state = nullptr;
lv_obj_t* label_detail = nullptr;
lv_obj_t* label_summary = nullptr;
lv_obj_t* heat_bar = nullptr;
lv_obj_t* label_timer = nullptr;
lv_obj_t* label_head = nullptr;
lv_obj_t* label_idle = nullptr;
lv_obj_t* label_boiler = nullptr;
lv_obj_t* label_flow = nullptr;
lv_obj_t* label_volume = nullptr;
lv_obj_t* label_last = nullptr;
lv_obj_t* chart = nullptr;
lv_chart_series_t* live_series = nullptr;
lv_chart_series_t* last_series = nullptr;

constexpr uint32_t kBg = 0xF2EBE1;
constexpr uint32_t kCard = 0xFBF8F3;
constexpr uint32_t kInk = 0x3A2A20;
constexpr uint32_t kAcc = 0xA04620;
constexpr uint32_t kIdle = 0xA8988C;
constexpr uint32_t kFaded = 0xC4B5A6;

// One bar is 10 chart counts so a 9.1 bar reading sits at 91 of 0–120,
// which is 9.1/12 of the axis. The tick labels still read 0, 4, 8 and 12.
constexpr int kCountsPerBar = 10;
constexpr int kPointCount = 41;

void style_card(lv_obj_t* card) {
  lv_obj_set_style_bg_color(card, lv_color_hex(kCard), 0);
  lv_obj_set_style_bg_opa(card, LV_OPA_COVER, 0);
  lv_obj_set_style_radius(card, 16, 0);
  lv_obj_set_style_border_width(card, 0, 0);
  lv_obj_set_style_pad_all(card, 14, 0);
  lv_obj_remove_flag(card, LV_OBJ_FLAG_SCROLLABLE);
}

int counts_for(double bar) {
  return static_cast<int>(std::lround(barista::clamp_chart_bar(bar) * kCountsPerBar));
}

void paint_series(lv_chart_series_t* series, const CurveSample* samples, int count) {
  for (int i = 0; i < kPointCount; ++i) {
    lv_chart_set_value_by_id(chart, series, i, LV_CHART_POINT_NONE);
  }
  if (!samples || count <= 0) return;
  for (int i = 0; i < count; ++i) {
    double t = samples[i].t;
    if (t < 0) t = 0;
    if (t > barista::kChartSecondsMax) t = barista::kChartSecondsMax;
    const int index = static_cast<int>(std::lround(t));
    if (index < 0 || index >= kPointCount) continue;
    lv_chart_set_value_by_id(chart, series, index, counts_for(samples[i].head_bar));
  }
}

}  // namespace

void now_screen_build() {
  lv_obj_t* screen = lv_screen_active();
  lv_obj_set_style_bg_color(screen, lv_color_hex(kBg), 0);
  lv_obj_set_style_bg_opa(screen, LV_OPA_COVER, 0);
  lv_obj_set_style_text_color(screen, lv_color_hex(kInk), 0);
  lv_obj_set_style_pad_all(screen, 12, 0);
  lv_obj_remove_flag(screen, LV_OBJ_FLAG_SCROLLABLE);

  lv_obj_t* title = lv_label_create(screen);
  lv_label_set_text(title, "BaristaOS");
  lv_obj_set_style_text_font(title, &lv_font_montserrat_28, 0);
  lv_obj_align(title, LV_ALIGN_TOP_LEFT, 4, 0);

  lv_obj_t* card = lv_obj_create(screen);
  style_card(card);
  lv_obj_set_size(card, 370, 214);
  lv_obj_align(card, LV_ALIGN_TOP_LEFT, 0, 42);
  label_state = lv_label_create(card);
  lv_obj_set_style_text_font(label_state, &lv_font_montserrat_28, 0);
  lv_obj_set_style_text_color(label_state, lv_color_hex(kAcc), 0);
  // Card width, so a long warning wraps inside the card.
  lv_obj_set_width(label_state, lv_pct(100));
  lv_label_set_long_mode(label_state, LV_LABEL_LONG_WRAP);
  lv_obj_set_style_text_align(label_state, LV_TEXT_ALIGN_CENTER, 0);
  lv_label_set_text(label_state, "Heating");
  lv_obj_align(label_state, LV_ALIGN_TOP_MID, 0, 4);

  label_timer = lv_label_create(card);
  lv_obj_set_style_text_font(label_timer, &lv_font_montserrat_48, 0);
  lv_label_set_text(label_timer, "0s");
  lv_obj_align(label_timer, LV_ALIGN_CENTER, 0, 8);

  label_detail = lv_label_create(card);
  lv_obj_set_style_text_font(label_detail, &lv_font_montserrat_14, 0);
  lv_label_set_text(label_detail, "");
  lv_obj_align_to(label_detail, label_state, LV_ALIGN_OUT_BOTTOM_MID, 0, 6);

  heat_bar = lv_bar_create(card);
  lv_obj_set_size(heat_bar, 220, 8);
  lv_bar_set_range(heat_bar, 0, 100);
  // Dark enough to read on the card when the boiler is still at 0.
  lv_obj_set_style_bg_color(heat_bar, lv_color_hex(0xC4B09A), LV_PART_MAIN);
  lv_obj_set_style_bg_color(heat_bar, lv_color_hex(kAcc), LV_PART_INDICATOR);
  lv_obj_set_style_radius(heat_bar, 4, LV_PART_MAIN);
  lv_obj_set_style_radius(heat_bar, 4, LV_PART_INDICATOR);
  lv_obj_align_to(heat_bar, label_detail, LV_ALIGN_OUT_BOTTOM_MID, 0, 8);
  lv_obj_add_flag(heat_bar, LV_OBJ_FLAG_HIDDEN);

  label_summary = lv_obj_create(card);
  lv_obj_set_height(label_summary, LV_SIZE_CONTENT);
  lv_obj_set_width(label_summary, LV_SIZE_CONTENT);
  lv_obj_set_flex_flow(label_summary, LV_FLEX_FLOW_ROW);
  lv_obj_set_flex_align(label_summary, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER,
                        LV_FLEX_ALIGN_CENTER);
  lv_obj_set_style_pad_column(label_summary, 6, 0);
  lv_obj_set_style_pad_all(label_summary, 0, 0);
  lv_obj_set_style_bg_opa(label_summary, LV_OPA_TRANSP, 0);
  lv_obj_set_style_border_width(label_summary, 0, 0);
  lv_obj_remove_flag(label_summary, LV_OBJ_FLAG_SCROLLABLE);
  lv_obj_align_to(label_summary, label_state, LV_ALIGN_OUT_BOTTOM_MID, 0, 8);
  lv_obj_add_flag(label_summary, LV_OBJ_FLAG_HIDDEN);
  lv_obj_t* summary_ml = lv_label_create(label_summary);
  lv_obj_set_style_text_font(summary_ml, &lv_font_montserrat_14, 0);
  lv_obj_t* summary_dot = lv_obj_create(label_summary);
  lv_obj_set_size(summary_dot, 4, 4);
  lv_obj_set_style_bg_color(summary_dot, lv_color_hex(kInk), 0);
  lv_obj_set_style_radius(summary_dot, LV_RADIUS_CIRCLE, 0);
  lv_obj_set_style_border_width(summary_dot, 0, 0);
  lv_obj_set_style_pad_all(summary_dot, 0, 0);
  lv_obj_t* summary_s = lv_label_create(label_summary);
  lv_obj_set_style_text_font(summary_s, &lv_font_montserrat_14, 0);

  lv_obj_t* meters = lv_obj_create(screen);
  style_card(meters);
  lv_obj_set_size(meters, 386, 214);
  lv_obj_align(meters, LV_ALIGN_TOP_RIGHT, 0, 42);
  lv_obj_set_flex_flow(meters, LV_FLEX_FLOW_COLUMN);
  lv_obj_set_flex_align(meters, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_START);
  lv_obj_set_style_pad_row(meters, 14, 0);

  lv_obj_t* head_row = lv_obj_create(meters);
  lv_obj_set_width(head_row, LV_PCT(100));
  lv_obj_set_height(head_row, LV_SIZE_CONTENT);
  lv_obj_set_flex_flow(head_row, LV_FLEX_FLOW_ROW);
  lv_obj_set_flex_align(head_row, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_CENTER, LV_FLEX_ALIGN_CENTER);
  lv_obj_set_style_pad_column(head_row, 8, 0);
  lv_obj_set_style_pad_all(head_row, 0, 0);
  lv_obj_set_style_bg_opa(head_row, LV_OPA_TRANSP, 0);
  lv_obj_set_style_border_width(head_row, 0, 0);
  lv_obj_remove_flag(head_row, LV_OBJ_FLAG_SCROLLABLE);
  label_head = lv_label_create(head_row);
  lv_obj_set_style_text_font(label_head, &lv_font_montserrat_28, 0);
  label_idle = lv_label_create(head_row);
  lv_obj_set_style_text_font(label_idle, &lv_font_montserrat_14, 0);
  lv_obj_set_style_text_color(label_idle, lv_color_hex(kIdle), 0);
  lv_label_set_text(label_idle, "idle");

  label_boiler = lv_label_create(meters);
  lv_obj_set_style_text_font(label_boiler, &lv_font_montserrat_28, 0);
  label_flow = lv_label_create(meters);
  lv_obj_set_style_text_font(label_flow, &lv_font_montserrat_28, 0);
  label_volume = lv_label_create(meters);
  lv_obj_set_style_text_font(label_volume, &lv_font_montserrat_28, 0);

  constexpr int kPlotW = 700;
  constexpr int kPlotH = 150;
  lv_obj_t* plot = lv_obj_create(screen);
  lv_obj_set_size(plot, kPlotW, kPlotH);
  lv_obj_align(plot, LV_ALIGN_BOTTOM_MID, 16, -28);
  lv_obj_set_style_bg_color(plot, lv_color_hex(kCard), 0);
  lv_obj_set_style_bg_opa(plot, LV_OPA_COVER, 0);
  lv_obj_set_style_border_width(plot, 0, 0);
  lv_obj_set_style_radius(plot, 12, 0);
  lv_obj_set_style_pad_all(plot, 0, 0);
  lv_obj_remove_flag(plot, LV_OBJ_FLAG_SCROLLABLE);

  // 25–30 s target, the same window the Pi draws on the shot track.
  lv_obj_t* band = lv_obj_create(plot);
  lv_obj_set_pos(band, kPlotW * 25 / 40, 0);
  lv_obj_set_size(band, kPlotW * 5 / 40, kPlotH);
  lv_obj_set_style_bg_color(band, lv_color_hex(kAcc), 0);
  lv_obj_set_style_bg_opa(band, LV_OPA_20, 0);
  lv_obj_set_style_border_width(band, 0, 0);
  lv_obj_set_style_radius(band, 0, 0);
  lv_obj_remove_flag(band, LV_OBJ_FLAG_SCROLLABLE);

  chart = lv_chart_create(plot);
  lv_obj_set_size(chart, kPlotW, kPlotH);
  lv_chart_set_type(chart, LV_CHART_TYPE_LINE);
  lv_chart_set_point_count(chart, kPointCount);
  lv_chart_set_range(chart, LV_CHART_AXIS_PRIMARY_Y, 0, 12 * kCountsPerBar);
  // Horizontal lines at 0, 4, 8 and 12 bar. No vertical lines from the
  // chart: a line at 30 s would sit on the right edge of the target band.
  lv_chart_set_div_line_count(chart, 4, 0);
  for (int sec = 10; sec <= 20; sec += 10) {
    lv_obj_t* grid = lv_obj_create(plot);
    lv_obj_set_pos(grid, kPlotW * sec / 40, 0);
    lv_obj_set_size(grid, 1, kPlotH);
    lv_obj_set_style_bg_color(grid, lv_color_hex(0xE4D9CC), 0);
    lv_obj_set_style_bg_opa(grid, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(grid, 0, 0);
    lv_obj_set_style_radius(grid, 0, 0);
    lv_obj_set_style_pad_all(grid, 0, 0);
    lv_obj_remove_flag(grid, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_move_background(grid);
  }
  lv_obj_set_style_bg_opa(chart, LV_OPA_TRANSP, 0);
  lv_obj_set_style_border_width(chart, 0, 0);
  lv_obj_set_style_pad_all(chart, 0, 0);
  lv_obj_set_style_size(chart, 0, 0, LV_PART_INDICATOR);
  lv_obj_set_style_line_width(chart, 3, LV_PART_ITEMS);
  lv_obj_set_style_line_color(chart, lv_color_hex(0xE4D9CC), LV_PART_MAIN);
  lv_obj_remove_flag(chart, LV_OBJ_FLAG_SCROLLABLE);
  last_series = lv_chart_add_series(chart, lv_color_hex(kFaded), LV_CHART_AXIS_PRIMARY_Y);
  live_series = lv_chart_add_series(chart, lv_color_hex(kAcc), LV_CHART_AXIS_PRIMARY_Y);

  label_last = lv_label_create(plot);
  lv_label_set_text(label_last, "Last shot");
  lv_obj_set_style_text_font(label_last, &lv_font_montserrat_14, 0);
  lv_obj_set_style_text_color(label_last, lv_color_hex(kIdle), 0);
  lv_obj_align(label_last, LV_ALIGN_TOP_LEFT, 8, 6);

  const char* y_marks[] = {"12", "8", "4", "0"};
  for (int i = 0; i < 4; ++i) {
    lv_obj_t* tick = lv_label_create(screen);
    lv_label_set_text(tick, y_marks[i]);
    lv_obj_set_style_text_font(tick, &lv_font_montserrat_14, 0);
    lv_obj_align_to(tick, plot, LV_ALIGN_OUT_LEFT_TOP, -4, kPlotH * i / 3 - 6);
  }
  const char* x_marks[] = {"0 s", "10", "20", "30", "40 s"};
  for (int i = 0; i < 5; ++i) {
    lv_obj_t* tick = lv_label_create(screen);
    lv_label_set_text(tick, x_marks[i]);
    lv_obj_set_style_text_font(tick, &lv_font_montserrat_14, 0);
    const int shift = i == 0 ? 0 : (i == 4 ? -24 : -8);
    lv_obj_align_to(tick, plot, LV_ALIGN_OUT_BOTTOM_LEFT, kPlotW * i / 4 + shift, 2);
  }
}

void now_screen_set(const NowView& view) {
  if (!label_state) return;
  lv_label_set_text(label_state, view.label ? view.label : "");
  lv_label_set_text(label_detail, view.detail ? view.detail : "");

  char line[64];
  if (view.brewing) {
    std::snprintf(line, sizeof(line), "%.0fs", view.seconds);
    lv_label_set_text(label_timer, line);
    lv_obj_remove_flag(label_timer, LV_OBJ_FLAG_HIDDEN);
    lv_obj_align(label_timer, LV_ALIGN_CENTER, 0, 10);
    lv_obj_align_to(label_detail, label_timer, LV_ALIGN_OUT_TOP_MID, 0, -2);
  } else {
    lv_label_set_text(label_timer, "");
    lv_obj_add_flag(label_timer, LV_OBJ_FLAG_HIDDEN);
    lv_obj_align_to(label_detail, label_state, LV_ALIGN_OUT_BOTTOM_MID, 0, 8);
  }

  // No bar without a boiler reading: zero would read as progress lost.
  if (view.heating && !view.pressure_missing) {
    const double span = barista::READY_MIN_BAR;
    double fraction = span > 0.0 ? view.boiler_bar / span : 0.0;
    if (fraction < 0.0) fraction = 0.0;
    if (fraction > 1.0) fraction = 1.0;
    lv_bar_set_value(heat_bar, static_cast<int>(std::lround(fraction * 100.0)), LV_ANIM_OFF);
    lv_obj_remove_flag(heat_bar, LV_OBJ_FLAG_HIDDEN);
    lv_obj_align_to(heat_bar, label_detail, LV_ALIGN_OUT_BOTTOM_MID, 0, 8);
  } else {
    lv_obj_add_flag(heat_bar, LV_OBJ_FLAG_HIDDEN);
  }

  if (!view.brewing && !view.heating && view.has_last_shot) {
    // Montserrat 14 has no middle dot, so the separator is a drawn dot.
    lv_obj_t* summary_ml = lv_obj_get_child(label_summary, 0);
    lv_obj_t* summary_s = lv_obj_get_child(label_summary, 2);
    std::snprintf(line, sizeof(line), "Last shot %.1f ml", view.last_shot_ml);
    lv_label_set_text(summary_ml, line);
    std::snprintf(line, sizeof(line), "%.1f s", view.last_shot_seconds);
    lv_label_set_text(summary_s, line);
    lv_obj_remove_flag(label_summary, LV_OBJ_FLAG_HIDDEN);
    lv_obj_align_to(label_summary, label_state, LV_ALIGN_OUT_BOTTOM_MID, 0, 8);
  } else {
    lv_obj_add_flag(label_summary, LV_OBJ_FLAG_HIDDEN);
  }

  if (view.pressure_missing) {
    std::snprintf(line, sizeof(line), "Head  -- bar");
  } else {
    std::snprintf(line, sizeof(line), "Head  %.1f bar", view.head_bar);
  }
  lv_label_set_text(label_head, line);
  const uint32_t head_color = view.brewing ? kInk : kIdle;
  lv_obj_set_style_text_color(label_head, lv_color_hex(head_color), 0);
  if (view.brewing) {
    lv_obj_add_flag(label_idle, LV_OBJ_FLAG_HIDDEN);
  } else {
    lv_obj_remove_flag(label_idle, LV_OBJ_FLAG_HIDDEN);
  }

  if (view.pressure_missing) {
    std::snprintf(line, sizeof(line), "Boiler  -- bar");
  } else {
    std::snprintf(line, sizeof(line), "Boiler  %.1f bar", view.boiler_bar);
  }
  lv_label_set_text(label_boiler, line);
  if (view.brewing) {
    std::snprintf(line, sizeof(line), "Flow  %.1f ml/s", view.flow_mls);
    lv_label_set_text(label_flow, line);
    std::snprintf(line, sizeof(line), "Volume  %.0f ml", view.volume_ml);
    lv_label_set_text(label_volume, line);
    lv_obj_remove_flag(label_flow, LV_OBJ_FLAG_HIDDEN);
    lv_obj_remove_flag(label_volume, LV_OBJ_FLAG_HIDDEN);
  } else {
    lv_label_set_text(label_flow, "");
    lv_label_set_text(label_volume, "");
    lv_obj_add_flag(label_flow, LV_OBJ_FLAG_HIDDEN);
    lv_obj_add_flag(label_volume, LV_OBJ_FLAG_HIDDEN);
  }

  const bool show_last = !view.brewing && view.last && view.last_count > 0;
  paint_series(live_series, view.brewing ? view.live : nullptr, view.brewing ? view.live_count : 0);
  paint_series(last_series, show_last ? view.last : nullptr, show_last ? view.last_count : 0);
  if (show_last) {
    lv_obj_remove_flag(label_last, LV_OBJ_FLAG_HIDDEN);
  } else {
    lv_obj_add_flag(label_last, LV_OBJ_FLAG_HIDDEN);
  }
  lv_chart_refresh(chart);
}
