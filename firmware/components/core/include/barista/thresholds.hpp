#pragma once

// Same names and values as MachineStateClassifier in baristaos/machine_state.py.
// baristaos/test/test_contracts.py fails if the two sides drift.
// A shot needs brew-band head pressure, flow that has held, and a ready boiler
// to open. Once running it keeps going while the boiler sags under the draw.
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
// A pump event shorter than this whose head never reaches the bar below is
// a group flush, logged and not saved (shot 78: 3.8 s at 2.73 bar).
static constexpr double FLUSH_MAX_SECONDS = 5.0;
static constexpr double FLUSH_MAX_HEAD_BAR = 3.0;
static constexpr double SHOT_VENT_BAR = 0.5;
static constexpr double SHOT_MERGE_SECONDS = 10.0;
static constexpr int BREW_PULSE_COUNT = 2;
static constexpr double BREW_PULSE_WINDOW = 1.0;
// Pulse gaps longer than this are pauses and stay out of the shot seconds.
static constexpr double FLOW_GAP_SECONDS = 1.0;
// Points kept on an open shot's curve. Past this the curve is thinned to
// every other point, so a state stuck on brewing cannot exhaust the heap.
static constexpr int MAX_CURVE_POINTS = 1200;
// Saved shots kept in memory, like ShotHistory's SHOT_HISTORY_MAX on the Pi.
// The serial log still gets one line per shot.
static constexpr int MAX_SAVED_SHOTS = 12;

}  // namespace barista
