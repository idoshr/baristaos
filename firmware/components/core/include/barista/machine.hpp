#pragma once

#include <optional>
#include <string>
#include <vector>

namespace barista {

enum class MachineState {
  Off,
  Heating,
  Ready,
  Brewing,
  Steaming,
  Overpressure,
  Unknown,
};

const char* state_id(MachineState state);
const char* state_label(MachineState state);

struct Reading {
  std::optional<double> head_bar;
  std::optional<double> boiler_bar;
  double flow_mls = 0.0;
  double total_ml = 0.0;
  // True when a meter already saw two pulses inside one second.
  bool flow_from_pulses = false;
};

struct SavedShot {
  double seconds = 0.0;
  double ml = 0.0;
  double peak_head_bar = 0.0;
  double peak_boiler_bar = 0.0;
  double peak_flow_mls = 0.0;
};

struct CurvePoint {
  double t = 0.0;
  double head_bar = 0.0;
  double boiler_bar = 0.0;
  double flow_mls = 0.0;
};

// Portable shot rules. No ESP-IDF headers. The host replay and the firmware
// both call update() with a monotonic time in seconds.
class Machine {
 public:
  MachineState update(double now_s, const Reading& reading);

  MachineState state() const { return state_; }
  const char* label() const { return state_label(state_); }
  bool shot_open() const { return shot_start_.has_value(); }
  double shot_seconds() const { return shot_seconds_; }
  double shot_ml() const { return shot_ml_; }
  const std::vector<SavedShot>& saved() const { return saved_; }
  const std::vector<CurvePoint>& curve() const { return curve_; }
  // The curve of the newest saved shot. A flush or blip does not replace it.
  const std::vector<CurvePoint>& last_curve() const { return last_curve_; }

 private:
  std::string classify(double now_s, const Reading& reading);
  bool flow_is_sustained(double flow_mls, double now_s, bool from_pulses);
  std::string thermal(const Reading& reading) const;
  void note_boiler_rate(const Reading& reading, double now_s);
  void on_state_change(const std::string& next, double now_s, const Reading& reading);
  void take_shot_outcome();
  void clear_open_shot();
  void sample_curve(double now_s, const Reading& reading);

  MachineState state_ = MachineState::Unknown;
  std::string candidate_;
  bool have_candidate_ = false;
  double candidate_since_ = 0.0;
  double state_since_ = 0.0;

  double boiler_rate_ = 0.0;
  std::optional<double> last_boiler_;
  std::optional<double> last_boiler_time_;
  std::optional<double> flow_above_since_;

  std::optional<double> shot_start_;
  double shot_seconds_ = 0.0;
  double shot_ml_ = 0.0;
  std::optional<double> shot_prev_;
  double shot_prev_ml_ = 0.0;
  std::optional<double> shot_peak_head_;
  double shot_peak_boiler_ = 0.0;
  double shot_peak_flow_ = 0.0;
  bool shot_head_vented_ = false;
  std::optional<double> shot_suspended_at_;
  std::vector<SavedShot> saved_;
  std::vector<CurvePoint> curve_;
  std::vector<CurvePoint> last_curve_;
};

MachineState state_from_id(const std::string& id);

}  // namespace barista
