#pragma once

// LVGL Now screen: state, shot timer, head and boiler, live curve.
// No vendor logos. The word is "shot", never "pull".

struct NowView {
  const char* label;
  const char* detail;
  double head_bar;
  double boiler_bar;
  double seconds;
  bool show_timer;
  const double* curve_head;
  int curve_count;
};

void now_screen_build();
void now_screen_set(const NowView& view);
