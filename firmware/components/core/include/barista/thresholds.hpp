#pragma once

// Same names and values as MachineStateClassifier in baristaos/machine_state.py.
// baristaos/test/test_contracts.py fails if the two sides drift.
// A shot needs brew-band head pressure, flow that has held, and a ready boiler.
// Head pressure with no flow is never a shot. See issues #126 and #127.

namespace barista {

static constexpr double OFF_BAR = 0.15;
static constexpr double BREW_HEAD_BAR = 2.0;
static constexpr double BREW_FLOW_MLS = 0.3;
static constexpr double FLOW_BREW_DEBOUNCE_SECONDS = 1.0;
static constexpr double MACHINE_ON_HEAD_BAR = 0.5;
static constexpr double READY_MIN_BAR = 0.8;
static constexpr double READY_MAX_BAR = 1.6;
static constexpr double STEAM_DROP_BAR_PER_S = 0.02;
static constexpr double DWELL_SECONDS = 0.8;
static constexpr double MIN_SHOT_ML = 5.0;
static constexpr double MIN_SHOT_SECONDS = 2.0;
static constexpr double SHOT_VENT_BAR = 0.5;
static constexpr double SHOT_MERGE_SECONDS = 10.0;
static constexpr int BREW_PULSE_COUNT = 2;
static constexpr double BREW_PULSE_WINDOW = 1.0;

}  // namespace barista
