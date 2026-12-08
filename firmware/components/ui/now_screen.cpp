#include "barista/now_screen.hpp"

#include "lvgl.h"

#include <cstdio>

namespace {

lv_obj_t* label_state = nullptr;
lv_obj_t* label_detail = nullptr;
lv_obj_t* label_timer = nullptr;
lv_obj_t* label_head = nullptr;
lv_obj_t* label_boiler = nullptr;
lv_obj_t* chart = nullptr;
lv_chart_series_t* series = nullptr;

// BaristaOS dashboard palette, light scheme.
constexpr uint32_t kBg = 0xF2EBE1;
constexpr uint32_t kCard = 0xFBF8F3;
constexpr uint32_t kInk = 0x3A2A20;
constexpr uint32_t kAcc = 0xA04620;

void style_card(lv_obj_t* card) {
  lv_obj_set_style_bg_color(card, lv_color_hex(kCard), 0);
  lv_obj_set_style_bg_opa(card, LV_OPA_COVER, 0);
  lv_obj_set_style_radius(card, 16, 0);
  lv_obj_set_style_border_width(card, 0, 0);
  lv_obj_set_style_pad_all(card, 16, 0);
}

}  // namespace

void now_screen_build() {
  lv_obj_t* screen = lv_screen_active();
  lv_obj_set_style_bg_color(screen, lv_color_hex(kBg), 0);
  lv_obj_set_style_bg_opa(screen, LV_OPA_COVER, 0);
  lv_obj_set_style_text_color(screen, lv_color_hex(kInk), 0);
  lv_obj_set_style_pad_all(screen, 16, 0);

  lv_obj_t* title = lv_label_create(screen);
  lv_label_set_text(title, "BaristaOS");
  lv_obj_set_style_text_font(title, &lv_font_montserrat_28, 0);
  lv_obj_align(title, LV_ALIGN_TOP_LEFT, 8, 0);

  lv_obj_t* card = lv_obj_create(screen);
  style_card(card);
  lv_obj_set_size(card, 360, 200);
  lv_obj_align(card, LV_ALIGN_TOP_LEFT, 0, 48);

  label_state = lv_label_create(card);
  lv_obj_set_style_text_font(label_state, &lv_font_montserrat_28, 0);
  lv_obj_set_style_text_color(label_state, lv_color_hex(kAcc), 0);
  lv_label_set_text(label_state, "Heating");

  label_detail = lv_label_create(card);
  lv_obj_set_style_text_font(label_detail, &lv_font_montserrat_14, 0);
  lv_obj_align(label_detail, LV_ALIGN_TOP_LEFT, 0, 40);

  label_timer = lv_label_create(card);
  lv_obj_set_style_text_font(label_timer, &lv_font_montserrat_48, 0);
  lv_obj_align(label_timer, LV_ALIGN_BOTTOM_LEFT, 0, 0);
  lv_label_set_text(label_timer, "");

  lv_obj_t* meters = lv_obj_create(screen);
  style_card(meters);
  lv_obj_set_size(meters, 390, 200);
  lv_obj_align(meters, LV_ALIGN_TOP_RIGHT, 0, 48);

  label_head = lv_label_create(meters);
  lv_obj_set_style_text_font(label_head, &lv_font_montserrat_28, 0);
  label_boiler = lv_label_create(meters);
  lv_obj_set_style_text_font(label_boiler, &lv_font_montserrat_28, 0);
  lv_obj_align(label_boiler, LV_ALIGN_TOP_LEFT, 0, 80);

  chart = lv_chart_create(screen);
  lv_obj_set_size(chart, 768, 180);
  lv_obj_align(chart, LV_ALIGN_BOTTOM_MID, 0, 0);
  lv_chart_set_type(chart, LV_CHART_TYPE_LINE);
  lv_chart_set_range(chart, LV_CHART_AXIS_PRIMARY_Y, 0, 120);
  lv_chart_set_point_count(chart, 40);
  lv_obj_set_style_bg_color(chart, lv_color_hex(kCard), 0);
  lv_obj_set_style_line_color(chart, lv_color_hex(kAcc), LV_PART_ITEMS);
  series = lv_chart_add_series(chart, lv_color_hex(kAcc), LV_CHART_AXIS_PRIMARY_Y);
}

void now_screen_set(const NowView& view) {
  if (!label_state) return;
  lv_label_set_text(label_state, view.label ? view.label : "");
  lv_label_set_text(label_detail, view.detail ? view.detail : "");
  char line[48];
  if (view.show_timer) {
    std::snprintf(line, sizeof(line), "%.0fs", view.seconds);
    lv_label_set_text(label_timer, line);
  } else {
    lv_label_set_text(label_timer, "");
  }
  std::snprintf(line, sizeof(line), "Head  %.1f bar", view.head_bar);
  lv_label_set_text(label_head, line);
  std::snprintf(line, sizeof(line), "Boiler  %.1f bar", view.boiler_bar);
  lv_label_set_text(label_boiler, line);

  lv_chart_set_point_count(chart, view.curve_count > 1 ? view.curve_count : 2);
  if (view.curve_count > 0 && view.curve_head) {
    for (int i = 0; i < view.curve_count; ++i) {
      const int y = static_cast<int>(view.curve_head[i] * 10.0);
      lv_chart_set_value_by_id(chart, series, i, y);
    }
  }
  lv_chart_refresh(chart);
}
