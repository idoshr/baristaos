#pragma once

#include <cstdint>
#include <deque>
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
  // True when a meter already saw two pulses inside one second. Ignored
  // when `pulses` is set: the core then gates flow itself.
  bool flow_from_pulses = false;
  // Lifetime pulse count from the meter, when one is attached. Same role
  // as the Python classifier's flow_sensor: the pulse window gates flow,
  // and an open shot's seconds and volume come from the pulses, starting
  // one pulse window before it opened.
  std::optional<int64_t> pulses;
  double ml_per_pulse = 0.0;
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
  // The newest shots only, oldest first; see MAX_SAVED_SHOTS.
  const std::vector<SavedShot>& saved() const { return saved_; }
  // Every shot saved since boot, including those dropped from saved().
  uint64_t saved_total() const { return saved_total_; }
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
  bool vented_while_brewing(const Reading& reading, bool flow_stopped) const;
  bool flow_stopped(double now_s, const Reading& input) const;
  bool held_pull_open(double now_s) const;
  void note_pending_peak(const Reading& reading, double now_s);
  void note_shot_head(const Reading& reading, bool flow_stopped);
  void begin_shot(double now_s, const Reading& reading);
  double flush_seconds() const;
  void note_pulses(double now_s, const Reading& reading);
  int64_t pulses_within(double now_s, double window_s) const;
  int64_t count_before(double instant_s) const;
  void advance_pulse_clock(double t);
  void measure_pulses();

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
  // Head peak and flow onset seen while flow debounces, before a shot opens.
  std::optional<double> pending_peak_head_;
  std::optional<double> flow_onset_at_;

  // Pulse path. A mark is one update() on which the count went up; all of
  // that update's pulses take its time, so timing resolution is the loop
  // period. Marks older than a few pulse windows are dropped.
  struct PulseMark {
    double t;
    int64_t before;
    int64_t count;
  };
  std::deque<PulseMark> pulse_marks_;
  std::optional<int64_t> last_pulses_;
  double ml_per_pulse_ = 0.0;
  std::optional<double> shot_pulse_from_;
  int64_t shot_pulse_base_ = 0;
  // Newest pulse mark a closed pull counted (_pulses_claimed_at). The next
  // pull's gate and back-dated start skip it and everything before.
  std::optional<double> pulses_claimed_at_;
  double shot_pulse_seconds_ = 0.0;
  std::optional<double> shot_pulse_last_t_;

  std::vector<SavedShot> saved_;
  uint64_t saved_total_ = 0;
  std::vector<CurvePoint> curve_;
  std::vector<CurvePoint> last_curve_;
};

MachineState state_from_id(const std::string& id);

}  // namespace barista
