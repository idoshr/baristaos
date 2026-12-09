#include "barista/machine.hpp"

#include "barista/thresholds.hpp"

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

MachineState Machine::update(double now_s, const Reading& reading) {
  const bool flow_known = true;
  note_boiler_rate(reading, now_s);
  // Same as MachineStateClassifier._note_shot_head: no reading counts as
  // vented, and the first head reading of a pull sets the peak.
  if (shot_start_) {
    if (!reading.head_bar || *reading.head_bar <= SHOT_VENT_BAR) {
      shot_head_vented_ = true;
    } else if (!shot_peak_head_ || *reading.head_bar > *shot_peak_head_) {
      shot_peak_head_ = *reading.head_bar;
    }
  }

  if (shot_suspended_at_) {
    const bool resume = !shot_head_vented_ && shot_start_ &&
                        (now_s - *shot_suspended_at_ <= SHOT_MERGE_SECONDS) &&
                        reading.flow_mls >= BREW_FLOW_MLS;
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
  const bool promote =
      candidate == "brewing" || (now_s - candidate_since_ >= DWELL_SECONDS);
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
  return state_;
}

std::string Machine::classify(double now_s, const Reading& reading) {
  if (!reading.head_bar && !reading.boiler_bar) return "unknown";
  const bool sustained =
      flow_is_sustained(reading.flow_mls, now_s, reading.flow_from_pulses);
  const bool head_up = reading.head_bar && *reading.head_bar >= BREW_HEAD_BAR;
  // Only for opening a shot: one already running keeps going while the
  // boiler sags under the draw, or it would end as Heating mid-pour.
  const bool boiler_ready = !reading.boiler_bar || *reading.boiler_bar >= READY_MIN_BAR ||
                            state_ == MachineState::Brewing;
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

void Machine::on_state_change(const std::string& next, double now_s, const Reading& reading) {
  if (next == "brewing") {
    const bool resume = shot_suspended_at_ && shot_start_ && !shot_head_vented_ &&
                        (now_s - *shot_suspended_at_ <= SHOT_MERGE_SECONDS) &&
                        reading.flow_mls >= BREW_FLOW_MLS;
    if (resume) {
      shot_suspended_at_.reset();
    } else {
      shot_start_ = now_s;
      shot_seconds_ = 0.0;
      shot_ml_ = 0.0;
      shot_prev_ = now_s;
      shot_prev_ml_ = reading.total_ml;
      shot_peak_head_ = reading.head_bar;
      shot_peak_boiler_ = reading.boiler_bar.value_or(0.0);
      shot_peak_flow_ = reading.flow_mls;
      shot_head_vented_ = !reading.head_bar || *reading.head_bar <= SHOT_VENT_BAR;
      shot_suspended_at_.reset();
      curve_.clear();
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
  const double peak = shot_peak_head_.value_or(0.0);
  const bool qualifies = shot_seconds_ >= MIN_SHOT_SECONDS && shot_ml_ >= MIN_SHOT_ML &&
                         shot_peak_head_ && peak >= BREW_HEAD_BAR;
  if (!qualifies) return;
  // A group flush: short, and the head never reached brew pressure.
  if (shot_seconds_ < FLUSH_MAX_SECONDS && peak < FLUSH_MAX_HEAD_BAR) return;
  SavedShot shot;
  shot.seconds = round1(shot_seconds_);
  shot.ml = round1(shot_ml_);
  shot.peak_head_bar = peak;
  shot.peak_boiler_bar = shot_peak_boiler_;
  shot.peak_flow_mls = shot_peak_flow_;
  saved_.push_back(shot);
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
}

void Machine::sample_curve(double now_s, const Reading& reading) {
  if (!shot_start_) return;
  CurvePoint point;
  point.t = now_s - *shot_start_;
  point.head_bar = reading.head_bar.value_or(0.0);
  point.boiler_bar = reading.boiler_bar.value_or(0.0);
  point.flow_mls = reading.flow_mls;
  curve_.push_back(point);
}

}  // namespace barista
