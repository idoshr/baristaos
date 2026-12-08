#pragma once

// The Now chart is a fixed 0–12 bar by 0–40 s plot, the same window as the
// Pi dashboard. Values outside that range are clamped onto the axis. The
// number next to the chart still shows the real reading.

namespace barista {

constexpr double kChartBarMin = 0.0;
constexpr double kChartBarMax = 12.0;
constexpr double kChartSecondsMax = 40.0;

inline double clamp_chart_bar(double bar) {
  if (bar < kChartBarMin) return kChartBarMin;
  if (bar > kChartBarMax) return kChartBarMax;
  return bar;
}

}  // namespace barista
