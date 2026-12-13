#pragma once

// LVGL Now screen: state, shot timer, head and boiler, live curve.
// No vendor logos. The word is "shot", never "pull".

struct CurveSample {
  double t;
  double head_bar;
};

struct NowView {
  const char* label;
  const char* detail;
  double head_bar;
  double boiler_bar;
  // True when the last pressure read failed: the labels show dashes,
  // not a measured 0.0 bar.
  bool pressure_missing;
  double seconds;
  double flow_mls;
  double volume_ml;
  bool brewing;
  bool heating;
  bool has_last_shot;
  double last_shot_ml;
  double last_shot_seconds;
  const CurveSample* live;
  int live_count;
  const CurveSample* last;
  int last_count;
};

void now_screen_build();
void now_screen_set(const NowView& view);
