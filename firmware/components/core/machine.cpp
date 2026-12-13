#include "barista/machine.hpp"

#include "barista/thresholds.hpp"

#include <algorithm>
#include <cmath>

namespace barista {
namespace {

double round1(double value) { return std::round(value * 10.0) / 10.0; }

MachineState parse_state(const std::string& id) {
  if (id == "off") return MachineState::Off;
  if (id == "heating") return MachineState::Heating;
  if (id == "ready") return MachineState::Ready;
  if (id == "brewing") return MachineState::Brewing;
  if (id == "steaming") return MachineState::Steaming;
  if (id == "overpressure") return MachineState::Overpressure;
  return MachineState::Unknown;
}

}  // namespace

const char* state_id(MachineState state) {
  switch (state) {
    case MachineState::Off:
      return "off";
    case MachineState::Heating:
      return "heating";
    case MachineState::Ready:
      return "ready";
    case MachineState::Brewing:
      return "brewing";
    case MachineState::Steaming:
      return "steaming";
    case MachineState::Overpressure:
      return "overpressure";
    case MachineState::Unknown:
      return "unknown";
  }
  return "unknown";
}

const char* state_label(MachineState state) {
  switch (state) {
    case MachineState::Off:
      return "Off";
    case MachineState::Heating:
      return "Heating";
    case MachineState::Ready:
      return "Ready for a shot";
    case MachineState::Brewing:
      return "Shot running";
    case MachineState::Steaming:
      return "Steaming milk";
    case MachineState::Overpressure:
      return "Pressure high. Check the pressurestat.";
    case MachineState::Unknown:
      return "No sensor reading";
  }
  return "No sensor reading";
}

MachineState state_from_id(const std::string& id) { return parse_state(id); }

MachineState Machine::update(double now_s, const Reading& input) {
  const bool flow_known = true;
  Reading reading = input;
  note_pulses(now_s, reading);
  const bool stopped = flow_stopped(now_s, input);
  if (reading.pulses) {
    // Same as MachineStateClassifier._gate_flow: enough pulses in the window
    // are flow even while the rate is still zero; none is none.
    // A closed pull's last pulses cannot open the next one.
    double window = BREW_PULSE_WINDOW;
    if (pulses_claimed_at_ && now_s - *pulses_claimed_at_ < window) {
      window = now_s - *pulses_claimed_at_;
    }
    const bool flowing = pulses_within(now_s, window) >= BREW_PULSE_COUNT;
    reading.flow_from_pulses = flowing;
    reading.flow_mls = flowing ? std::max(reading.flow_mls, BREW_FLOW_MLS) : 0.0;
  }
  note_boiler_rate(reading, now_s);
  note_pending_peak(reading, now_s);
  note_shot_head(reading, stopped);

  if (shot_suspended_at_) {
    const bool resume = held_pull_open(now_s) && reading.flow_mls >= BREW_FLOW_MLS;
    const bool ended =
        !resume && (shot_head_vented_ || now_s - *shot_suspended_at_ > SHOT_MERGE_SECONDS);
    if (ended) {
      take_shot_outcome();
      clear_open_shot();
    }
  }

  const std::string candidate = classify(now_s, reading);
  if (!have_candidate_ || candidate != candidate_) {
    candidate_ = candidate;
    candidate_since_ = now_s;
    have_candidate_ = true;
  }
  // MachineStateClassifier: a measured vent with the water stopped ends the
  // pull at once, so the next pull cannot start inside the dwell and join it.
  const bool promote = candidate == "brewing" || (now_s - candidate_since_ >= DWELL_SECONDS) ||
                       vented_while_brewing(reading, stopped);
  if (promote && parse_state(candidate) != state_) {
    on_state_change(candidate, now_s, reading);
  }

  if (candidate == "brewing" && shot_start_) {
    if (flow_known && reading.flow_mls >= BREW_FLOW_MLS && shot_prev_) {
      shot_seconds_ += now_s - *shot_prev_;
      shot_ml_ = std::max(shot_ml_ + (reading.total_ml - shot_prev_ml_), 0.0);
    }
    if (flow_known) {
      shot_prev_ = now_s;
      shot_prev_ml_ = reading.total_ml;
    }
    sample_curve(now_s, reading);
    if (reading.boiler_bar) {
      shot_peak_boiler_ = std::max(shot_peak_boiler_, *reading.boiler_bar);
    }
    shot_peak_flow_ = std::max(shot_peak_flow_, reading.flow_mls);
  } else if (shot_start_ && flow_known && shot_prev_) {
    shot_prev_ = now_s;
    shot_prev_ml_ = reading.total_ml;
  }
  if (shot_pulse_from_) measure_pulses();
  return state_;
}

// MachineStateClassifier._note_pending_peak. Keyed off the gated flow
// reading. The same window is when the flush clock starts.
void Machine::note_pending_peak(const Reading& reading, double now_s) {
  if (shot_start_) return;
  if (reading.flow_mls < BREW_FLOW_MLS) {
    pending_peak_head_.reset();
    flow_onset_at_.reset();
    return;
  }
  if (!flow_onset_at_) flow_onset_at_ = now_s;
  if (!reading.head_bar) return;
  if (!pending_peak_head_ || *reading.head_bar > *pending_peak_head_) {
    pending_peak_head_ = *reading.head_bar;
  }
}

// MachineStateClassifier._note_shot_head. Venting does not depend on flow.
// The peak does: pressure after the pump has stopped is not the pour.
void Machine::note_shot_head(const Reading& reading, bool flow_stopped) {
  if (!shot_start_) return;
  // Only a reading marks a vent; a missing one leaves the flag as it was.
  if (!reading.head_bar) return;
  if (*reading.head_bar <= SHOT_VENT_BAR) {
    // A low head while the meter still counts is a glitch, not a vent.
    if (flow_stopped) shot_head_vented_ = true;
    return;
  }
  if (reading.flow_mls < BREW_FLOW_MLS) return;
  if (!shot_peak_head_ || *reading.head_bar > *shot_peak_head_) {
    shot_peak_head_ = *reading.head_bar;
  }
}

// MachineStateClassifier._begin_shot.
void Machine::begin_shot(double now_s, const Reading& reading) {
  shot_start_ = now_s;
  shot_seconds_ = 0.0;
  shot_ml_ = 0.0;
  shot_prev_ = now_s;
  shot_prev_ml_ = reading.total_ml;
  std::optional<double> peak = reading.head_bar;
  if (pending_peak_head_ && (!peak || *pending_peak_head_ > *peak)) peak = pending_peak_head_;
  pending_peak_head_.reset();
  shot_peak_head_ = peak;
  shot_peak_boiler_ = reading.boiler_bar.value_or(0.0);
  shot_peak_flow_ = reading.flow_mls;
  shot_head_vented_ = reading.head_bar && *reading.head_bar <= SHOT_VENT_BAR;
  shot_suspended_at_.reset();
  shot_pulse_from_.reset();
  curve_.clear();
  if (reading.pulses) {
    // The pulses that opened the gate are already behind this sample.
    const double from = now_s - BREW_PULSE_WINDOW;
    // Only marks after the last pull's, so its water is not counted twice.
    const std::optional<double> claimed =
        pulses_claimed_at_ && *pulses_claimed_at_ >= from ? pulses_claimed_at_ : std::nullopt;
    shot_pulse_from_ = from;
    shot_pulse_base_ = count_before(from);
    shot_pulse_seconds_ = 0.0;
    shot_pulse_last_t_.reset();
    for (const PulseMark& mark : pulse_marks_) {
      if (claimed && mark.t <= *claimed) {
        shot_pulse_base_ = mark.before + mark.count;
        continue;
      }
      if (mark.t >= from && mark.t <= now_s) advance_pulse_clock(mark.t);
    }
    measure_pulses();
  }
}

// MachineStateClassifier._flush_seconds: the whole pump event, including
// the debounce before the shot opened. Pulse totals already start before
// the open, so that path adds nothing.
double Machine::flush_seconds() const {
  if (shot_pulse_from_) return shot_seconds_;
  if (!flow_onset_at_ || !shot_start_) return shot_seconds_;
  return shot_seconds_ + std::max(0.0, *shot_start_ - *flow_onset_at_);
}

void Machine::note_pulses(double now_s, const Reading& reading) {
  if (!reading.pulses) return;
  ml_per_pulse_ = reading.ml_per_pulse;
  const int64_t pulses = *reading.pulses;
  if (last_pulses_ && pulses > *last_pulses_) {
    pulse_marks_.push_back(PulseMark{now_s, *last_pulses_, pulses - *last_pulses_});
    if (shot_pulse_from_) advance_pulse_clock(now_s);
  }
  last_pulses_ = pulses;
  // Enough for the gate window and the back-dated shot start.
  const double keep = 4.0 * BREW_PULSE_WINDOW;
  while (!pulse_marks_.empty() && pulse_marks_.front().t < now_s - keep) {
    pulse_marks_.pop_front();
  }
}

// Pulses in (now - window, now], like FlowSensor.pulses_within.
int64_t Machine::pulses_within(double now_s, double window_s) const {
  const double cutoff = now_s - window_s;
  int64_t count = 0;
  for (auto it = pulse_marks_.rbegin(); it != pulse_marks_.rend(); ++it) {
    if (it->t <= cutoff) break;
    if (it->t <= now_s) count += it->count;
  }
  return count;
}

// Lifetime pulses strictly earlier than the instant, like count_before.
int64_t Machine::count_before(double instant_s) const {
  for (const PulseMark& mark : pulse_marks_) {
    if (mark.t >= instant_s) return mark.before;
  }
  return last_pulses_.value_or(0);
}

// FlowSensor.flowing_seconds, kept as a running sum: first pulse to last,
// leaving out gaps longer than FLOW_GAP_SECONDS.
void Machine::advance_pulse_clock(double t) {
  if (shot_pulse_last_t_) {
    const double step = t - *shot_pulse_last_t_;
    if (step <= FLOW_GAP_SECONDS) shot_pulse_seconds_ += step;
  }
  shot_pulse_last_t_ = t;
}

void Machine::measure_pulses() {
  shot_seconds_ = shot_pulse_seconds_;
  const int64_t count = std::max<int64_t>(last_pulses_.value_or(0) - shot_pulse_base_, 0);
  shot_ml_ = static_cast<double>(count) * ml_per_pulse_;
}

std::string Machine::classify(double now_s, const Reading& reading) {
  if (!reading.head_bar && !reading.boiler_bar) return "unknown";
  const bool sustained =
      flow_is_sustained(reading.flow_mls, now_s, reading.flow_from_pulses);
  const bool head_up = reading.head_bar && *reading.head_bar >= BREW_HEAD_BAR;
  // Only for opening a shot: one already running keeps going while the
  // boiler sags under the draw, or it would end as Heating mid-pour.
  // A held pull is the same shot, so its resume skips the gate too.
  const bool boiler_ready = !reading.boiler_bar || *reading.boiler_bar >= READY_MIN_BAR ||
                            state_ == MachineState::Brewing || held_pull_open(now_s);
  if (sustained && head_up && boiler_ready) return "brewing";
  return thermal(reading);
}

bool Machine::flow_is_sustained(double flow_mls, double now_s, bool from_pulses) {
  if (from_pulses) {
    if (!flow_above_since_) flow_above_since_ = now_s - FLOW_BREW_DEBOUNCE_SECONDS;
    return true;
  }
  if (flow_mls >= BREW_FLOW_MLS) {
    if (!flow_above_since_) flow_above_since_ = now_s;
    return (now_s - *flow_above_since_) >= FLOW_BREW_DEBOUNCE_SECONDS;
  }
  flow_above_since_.reset();
  return false;
}

std::string Machine::thermal(const Reading& reading) const {
  const bool powered =
      reading.flow_mls >= BREW_FLOW_MLS ||
      (reading.head_bar && *reading.head_bar >= MACHINE_ON_HEAD_BAR);
  if (!reading.boiler_bar) return "ready";
  const double boiler = *reading.boiler_bar;
  if (boiler < OFF_BAR && !powered) return "off";
  if (boiler >= OFF_BAR && boiler_rate_ <= -STEAM_DROP_BAR_PER_S) return "steaming";
  if (boiler < READY_MIN_BAR) return "heating";
  if (boiler > READY_MAX_BAR) return "overpressure";
  return "ready";
}

void Machine::note_boiler_rate(const Reading& reading, double now_s) {
  if (!reading.boiler_bar) return;
  if (last_boiler_ && last_boiler_time_) {
    const double elapsed = now_s - *last_boiler_time_;
    if (elapsed >= 0.25) {
      const double rate = (*reading.boiler_bar - *last_boiler_) / elapsed;
      boiler_rate_ += (rate - boiler_rate_) * 0.4;
      last_boiler_ = *reading.boiler_bar;
      last_boiler_time_ = now_s;
    }
  } else {
    last_boiler_ = *reading.boiler_bar;
    last_boiler_time_ = now_s;
  }
}

// MachineStateClassifier._vented_while_brewing. Only a reading counts: a
// failed head read is not a vent here, so a dropped sample cannot split a pull.
// Nor is a low head while the meter still counts.
bool Machine::vented_while_brewing(const Reading& reading, bool flow_stopped) const {
  return state_ == MachineState::Brewing && shot_start_ && reading.head_bar &&
         *reading.head_bar <= SHOT_VENT_BAR && flow_stopped;
}

// MachineStateClassifier._flow_stopped: with pulses, none for as long as one
// pulse takes at BREW_FLOW_MLS; without, the reported rate. Call after
// note_pulses, so this sample's pulses are already marked.
bool Machine::flow_stopped(double now_s, const Reading& input) const {
  if (input.pulses) {
    if (pulse_marks_.empty()) return true;
    const double quiet = input.ml_per_pulse / BREW_FLOW_MLS;
    return now_s - pulse_marks_.back().t > quiet;
  }
  return input.flow_mls < BREW_FLOW_MLS;
}

// MachineStateClassifier._held_pull_open.
bool Machine::held_pull_open(double now_s) const {
  return shot_suspended_at_ && shot_start_ && !shot_head_vented_ &&
         now_s - *shot_suspended_at_ <= SHOT_MERGE_SECONDS;
}

void Machine::on_state_change(const std::string& next, double now_s, const Reading& reading) {
  if (next == "brewing") {
    const bool resume = held_pull_open(now_s) && reading.flow_mls >= BREW_FLOW_MLS;
    if (resume) {
      shot_suspended_at_.reset();
    } else {
      begin_shot(now_s, reading);
    }
  } else if (state_ == MachineState::Brewing) {
    const bool hold = shot_start_ && !shot_head_vented_ && reading.head_bar &&
                      *reading.head_bar > SHOT_VENT_BAR;
    if (hold) {
      shot_suspended_at_ = now_s;
    } else {
      take_shot_outcome();
      clear_open_shot();
    }
  }
  state_ = parse_state(next);
  state_since_ = now_s;
}

void Machine::take_shot_outcome() {
  if (shot_pulse_from_) {
    measure_pulses();
    if (!pulse_marks_.empty()) pulses_claimed_at_ = pulse_marks_.back().t;
  }
  const double peak = shot_peak_head_.value_or(0.0);
  const bool qualifies = shot_seconds_ >= MIN_SHOT_SECONDS && shot_ml_ >= MIN_SHOT_ML &&
                         shot_peak_head_ && peak >= BREW_HEAD_BAR;
  if (!qualifies) return;
  // A group flush: short, and the head never reached brew pressure.
  if (flush_seconds() < FLUSH_MAX_SECONDS && peak < FLUSH_MAX_HEAD_BAR) return;
  SavedShot shot;
  shot.seconds = round1(shot_seconds_);
  shot.ml = round1(shot_ml_);
  shot.peak_head_bar = peak;
  shot.peak_boiler_bar = shot_peak_boiler_;
  shot.peak_flow_mls = shot_peak_flow_;
  saved_.push_back(shot);
  ++saved_total_;
  if (saved_.size() > static_cast<size_t>(MAX_SAVED_SHOTS)) {
    saved_.erase(saved_.begin(), saved_.end() - MAX_SAVED_SHOTS);
  }
  last_curve_ = curve_;
}

void Machine::clear_open_shot() {
  shot_start_.reset();
  shot_prev_.reset();
  shot_seconds_ = 0.0;
  shot_ml_ = 0.0;
  shot_peak_head_.reset();
  shot_head_vented_ = false;
  shot_suspended_at_.reset();
  shot_pulse_from_.reset();
  shot_pulse_last_t_.reset();
  flow_onset_at_.reset();
}

void Machine::sample_curve(double now_s, const Reading& reading) {
  if (!shot_start_) return;
  CurvePoint point;
  point.t = now_s - *shot_start_;
  point.head_bar = reading.head_bar.value_or(0.0);
  point.boiler_bar = reading.boiler_bar.value_or(0.0);
  point.flow_mls = reading.flow_mls;
  if (curve_.size() >= static_cast<size_t>(MAX_CURVE_POINTS)) {
    // Keep the whole shot's shape at half the resolution.
    size_t kept = 0;
    for (size_t i = 0; i < curve_.size(); i += 2) curve_[kept++] = curve_[i];
    curve_.resize(kept);
  }
  curve_.push_back(point);
}

}  // namespace barista
