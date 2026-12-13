#include "barista/chart_scale.hpp"
#include "barista/machine.hpp"
#include "barista/thresholds.hpp"
#include "doctest.h"
#include "json_min.hpp"

#include <cmath>
#include <fstream>
#include <map>
#include <sstream>
#include <string>

namespace {

struct Sample {
  double t;
  double head;
  double boiler;
  double flow;
};

struct Sequence {
  std::string name;
  std::vector<Sample> samples;
};

struct Clock {
  int ms = 500000;
  double now() const { return ms / 1000.0; }
  void advance(double seconds) { ms += static_cast<int>(std::lround(seconds * 1000.0)); }
};

std::string read_file(const std::string& path) {
  std::ifstream in(path);
  REQUIRE(in.good());
  std::ostringstream buffer;
  buffer << in.rdbuf();
  return buffer.str();
}

std::vector<Sequence> load_sequences(const std::string& path) {
  const barista_json::Value root = barista_json::Parser(read_file(path)).parse();
  std::vector<Sequence> sequences;
  for (const auto& item : root.at("sequences").a) {
    Sequence sequence;
    sequence.name = item.at("name").s;
    for (const auto& row : item.at("samples").a) {
      // [t, head_bar, boiler_bar, flow_mls], all numbers, as the simulator reads it.
      REQUIRE(row.kind == barista_json::Value::Kind::Array);
      REQUIRE(row.a.size() == 4);
      for (const auto& cell : row.a) REQUIRE(cell.kind == barista_json::Value::Kind::Number);
      sequence.samples.push_back(
          Sample{row.a[0].n, row.a[1].n, row.a[2].n, row.a[3].n});
    }
    sequences.push_back(std::move(sequence));
  }
  return sequences;
}

// Same driver as TestAppartamentoWarmup.play: the first sample of a sequence
// advances one second and adds no volume. Later samples add flow * dt.
void play(barista::Machine& machine, Clock& clock, double& total, const Sequence& sequence,
          std::vector<std::pair<double, std::string>>* states) {
  bool first = true;
  double previous = 0.0;
  for (const Sample& sample : sequence.samples) {
    if (first) {
      clock.advance(1.0);
      first = false;
    } else {
      const double dt = sample.t - previous;
      clock.advance(dt);
      total += sample.flow * dt;
    }
    previous = sample.t;
    barista::Reading reading;
    reading.head_bar = sample.head;
    reading.boiler_bar = sample.boiler;
    reading.flow_mls = sample.flow;
    reading.total_ml = total;
    const barista::MachineState state = machine.update(clock.now(), reading);
    if (states) states->emplace_back(sample.t, barista::state_id(state));
  }
}

}  // namespace

TEST_CASE("chart values clamp onto the 0 to 12 bar axis") {
  CHECK(barista::clamp_chart_bar(-0.4) == doctest::Approx(0.0));
  CHECK(barista::clamp_chart_bar(0.0) == doctest::Approx(0.0));
  CHECK(barista::clamp_chart_bar(9.1) == doctest::Approx(9.1));
  CHECK(barista::clamp_chart_bar(12.0) == doctest::Approx(12.0));
  CHECK(barista::clamp_chart_bar(12.3) == doctest::Approx(12.0));
}

TEST_CASE("thresholds match the names the Python classifier publishes") {
  CHECK(barista::BREW_FLOW_MLS == doctest::Approx(0.3));
  CHECK(barista::FLOW_BREW_DEBOUNCE_SECONDS == doctest::Approx(1.0));
  CHECK(barista::BREW_HEAD_BAR == doctest::Approx(2.0));
  CHECK(barista::MACHINE_ON_HEAD_BAR == doctest::Approx(0.5));
  CHECK(barista::READY_MIN_BAR == doctest::Approx(0.8));
  CHECK(barista::state_label(barista::MachineState::Heating) == std::string("Heating"));
  CHECK(barista::state_label(barista::MachineState::Brewing) == std::string("Shot running"));
}

TEST_CASE("appartamento replay: fill is not a shot, warm-up is never brewing") {
  const char* path = "contracts/replay/appartamento_2026_12_08.json";
  std::ifstream probe(path);
  if (!probe.good()) path = "../../contracts/replay/appartamento_2026_12_08.json";
  const auto sequences = load_sequences(path);
  REQUIRE(sequences.size() == 4);

  barista::Machine machine;
  Clock clock;
  double total = 0.0;
  std::vector<std::pair<double, std::string>> states;
  play(machine, clock, total, sequences[0], &states);
  play(machine, clock, total, sequences[1], &states);
  play(machine, clock, total, sequences[2], &states);

  std::map<double, std::string> by_t;
  bool saw_brewing = false;
  for (const auto& item : states) {
    by_t[item.first] = item.second;
    if (item.second == "brewing") saw_brewing = true;
  }
  CHECK(by_t[10] == "off");
  CHECK(by_t[85] == "heating");
  CHECK(by_t[213] == "heating");
  CHECK(by_t[498] == "heating");
  CHECK(by_t[531] == "ready");
  CHECK_FALSE(saw_brewing);
  CHECK(machine.saved().empty());

  play(machine, clock, total, sequences[3], nullptr);
  REQUIRE(machine.saved().size() == 1);
  CHECK(machine.saved()[0].seconds == doctest::Approx(36.7).epsilon(0.001));
  CHECK(machine.saved()[0].ml == doctest::Approx(17.5).epsilon(0.001));
  CHECK(machine.state() == barista::MachineState::Ready);
  CHECK_FALSE(machine.shot_open());
}

namespace {

// One reading per step. Volume follows flow, like the replay driver.
void pour(barista::Machine& machine, Clock& clock, double& total, int steps, double step,
          double head, double boiler, double flow) {
  for (int i = 0; i < steps; ++i) {
    clock.advance(step);
    total += flow * step;
    barista::Reading reading;
    reading.head_bar = head;
    reading.boiler_bar = boiler;
    reading.flow_mls = flow;
    reading.total_ml = total;
    machine.update(clock.now(), reading);
  }
}

}  // namespace

TEST_CASE("a running shot keeps going while the boiler sags under the draw") {
  barista::Machine machine;
  Clock clock;
  double total = 0.0;
  pour(machine, clock, total, 10, 0.5, 0.0, 1.2, 0.0);
  REQUIRE(machine.state() == barista::MachineState::Ready);
  pour(machine, clock, total, 10, 0.5, 9.0, 1.2, 1.4);
  REQUIRE(machine.state() == barista::MachineState::Brewing);
  // The boiler drops under ready pressure mid-pour. Still the same shot.
  pour(machine, clock, total, 40, 0.5, 9.0, 0.7, 1.4);
  CHECK(machine.state() == barista::MachineState::Brewing);
  CHECK(machine.shot_open());
  pour(machine, clock, total, 10, 0.5, 0.2, 0.7, 0.0);
  REQUIRE(machine.saved().size() == 1);
  CHECK(machine.saved()[0].seconds > 20.0);
}

TEST_CASE("a short low-head pump event is a flush, not a shot") {
  barista::Machine machine;
  Clock clock;
  double total = 0.0;
  pour(machine, clock, total, 10, 0.5, 0.0, 1.2, 0.0);
  // Shot 78: under 5 s with the head under 3 bar.
  pour(machine, clock, total, 8, 0.5, 2.5, 1.2, 5.6);
  pour(machine, clock, total, 10, 0.5, 0.2, 1.2, 0.0);
  CHECK(machine.saved().empty());
  // The same length at brew pressure is a shot.
  pour(machine, clock, total, 8, 0.5, 9.0, 1.2, 5.6);
  pour(machine, clock, total, 10, 0.5, 0.2, 1.2, 0.0);
  CHECK(machine.saved().size() == 1);
}

namespace {

// Pulse path: the meter's lifetime count goes on every reading, like the
// firmware loop. Pulses are whole; the remainder carries to the next step.
struct Meter {
  double ml_per_pulse = 1000.0 / 5880.0;
  double carry = 0.0;
  int64_t pulses = 0;
};

void pour_pulses(barista::Machine& machine, Clock& clock, Meter& meter, int steps, double step,
                 double head, double boiler, double flow) {
  for (int i = 0; i < steps; ++i) {
    clock.advance(step);
    meter.carry += flow * step / meter.ml_per_pulse;
    const auto whole = static_cast<int64_t>(meter.carry);
    meter.carry -= static_cast<double>(whole);
    meter.pulses += whole;
    barista::Reading reading;
    reading.head_bar = head;
    reading.boiler_bar = boiler;
    reading.flow_mls = flow;
    reading.pulses = meter.pulses;
    reading.ml_per_pulse = meter.ml_per_pulse;
    reading.total_ml = static_cast<double>(meter.pulses) * meter.ml_per_pulse;
    machine.update(clock.now(), reading);
  }
}

}  // namespace

// The expected values below are what MachineStateClassifier on main saves
// for the same samples (pulses at the same instants).

TEST_CASE("head that rises after the pump stops does not lift a flush into a shot") {
  barista::Machine machine;
  Clock clock;
  double total = 0.0;
  pour(machine, clock, total, 10, 0.5, 0.0, 1.2, 0.0);
  pour(machine, clock, total, 9, 0.5, 2.7, 1.2, 3.0);
  // Pump off, group still charged and rising. Not part of the pour.
  pour(machine, clock, total, 4, 0.5, 3.2, 1.2, 0.0);
  pour(machine, clock, total, 10, 0.5, 0.2, 1.2, 0.0);
  CHECK(machine.saved().empty());
}

TEST_CASE("the flush clock includes the debounce before the shot opened") {
  barista::Machine machine;
  Clock clock;
  double total = 0.0;
  pour(machine, clock, total, 10, 0.5, 0.0, 1.2, 0.0);
  // 5.5 s of flow: 4.0 s on the shot timer plus 1.0 s of debounce.
  pour(machine, clock, total, 11, 0.5, 2.7, 1.2, 3.0);
  pour(machine, clock, total, 10, 0.5, 0.2, 1.2, 0.0);
  REQUIRE(machine.saved().size() == 1);
  CHECK(machine.saved()[0].seconds == doctest::Approx(4.0));
  CHECK(machine.saved()[0].ml == doctest::Approx(12.0));
}

TEST_CASE("pulse path counts the pulses that opened the shot") {
  barista::Machine machine;
  Clock clock;
  Meter meter;
  pour_pulses(machine, clock, meter, 50, 0.1, 0.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 280, 0.1, 9.0, 1.2, 1.36);
  pour_pulses(machine, clock, meter, 50, 0.1, 0.2, 1.2, 0.0);
  REQUIRE(machine.saved().size() == 1);
  CHECK(machine.saved()[0].seconds == doctest::Approx(27.7));
  CHECK(machine.saved()[0].ml == doctest::Approx(37.9));
}

TEST_CASE("pulse path: a short low-head shot is saved, a short flush is not") {
  barista::Machine machine;
  Clock clock;
  Meter meter;
  pour_pulses(machine, clock, meter, 50, 0.1, 0.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 40, 0.1, 2.5, 1.2, 5.6);
  pour_pulses(machine, clock, meter, 50, 0.1, 0.2, 1.2, 0.0);
  CHECK(machine.saved().empty());
  pour_pulses(machine, clock, meter, 55, 0.1, 2.7, 1.2, 3.0);
  pour_pulses(machine, clock, meter, 50, 0.1, 0.2, 1.2, 0.0);
  REQUIRE(machine.saved().size() == 1);
  CHECK(machine.saved()[0].seconds == doctest::Approx(5.4));
  CHECK(machine.saved()[0].ml == doctest::Approx(16.5));
}

TEST_CASE("a pause that keeps the head charged is one shot on the pulse path") {
  barista::Machine machine;
  Clock clock;
  Meter meter;
  pour_pulses(machine, clock, meter, 50, 0.1, 0.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 30, 0.1, 4.0, 1.2, 1.0);
  pour_pulses(machine, clock, meter, 30, 0.1, 4.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 200, 0.1, 9.0, 1.2, 1.3);
  pour_pulses(machine, clock, meter, 50, 0.1, 0.2, 1.2, 0.0);
  REQUIRE(machine.saved().size() == 1);
  CHECK(machine.saved()[0].seconds == doctest::Approx(22.6));
  CHECK(machine.saved()[0].ml == doctest::Approx(28.9));
}

TEST_CASE("a state stuck on brewing keeps the curve bounded") {
  barista::Machine machine;
  Clock clock;
  double total = 0.0;
  pour(machine, clock, total, 10, 0.5, 0.0, 1.2, 0.0);
  // An hour of chattering flow at 10 Hz with the head above brew band.
  pour(machine, clock, total, 36000, 0.1, 2.3, 1.2, 0.6);
  CHECK(machine.state() == barista::MachineState::Brewing);
  CHECK(machine.curve().size() <= static_cast<size_t>(barista::MAX_CURVE_POINTS));
  CHECK(machine.curve().front().t == doctest::Approx(0.0));
}

TEST_CASE("only the newest shots stay in memory, and every one is counted") {
  barista::Machine machine;
  Clock clock;
  Meter meter;
  const int shots = barista::MAX_SAVED_SHOTS + 3;
  pour_pulses(machine, clock, meter, 50, 0.1, 0.0, 1.2, 0.0);
  for (int i = 0; i < shots; ++i) {
    // Each pull a little longer, so the kept ones can be told apart.
    pour_pulses(machine, clock, meter, 250 + i * 10, 0.1, 9.0, 1.2, 1.36);
    pour_pulses(machine, clock, meter, 50, 0.1, 0.2, 1.2, 0.0);
  }
  CHECK(machine.saved_total() == static_cast<uint64_t>(shots));
  REQUIRE(machine.saved().size() == static_cast<size_t>(barista::MAX_SAVED_SHOTS));
  for (size_t i = 1; i < machine.saved().size(); ++i) {
    CHECK(machine.saved()[i].seconds > machine.saved()[i - 1].seconds);
  }
  // The oldest kept shot is the fourth one poured.
  CHECK(machine.saved()[0].seconds > 27.0);
}

TEST_CASE("the replay parser rejects what it cannot read exactly") {
  using barista_json::Parser;
  CHECK_THROWS(Parser("[2.5.0]").parse());
  CHECK_THROWS(Parser("[1, 2] [3]").parse());
  CHECK_THROWS(Parser("[01]").parse());
  CHECK_THROWS(Parser("[\"\\x\"]").parse());
  CHECK(Parser("[-0.5e1]").parse().a[0].n == doctest::Approx(-5.0));
  const barista_json::Value keyed = Parser("{\"\\u0073equences\": 1}").parse();
  CHECK(keyed.o.count("sequences") == 1);
  CHECK(Parser("[\"\\u00e9\\ud83d\\ude00\"]").parse().a[0].s == "\xc3\xa9\xf0\x9f\x98\x80");
  // Only the four JSON whitespace bytes, and no raw control bytes in strings.
  CHECK_THROWS(Parser("\v[1]").parse());
  CHECK_THROWS(Parser("[1]\f").parse());
  CHECK_THROWS(Parser("[\"a\nb\"]").parse());
  CHECK(Parser(" \t\r\n[1]\n").parse().a.size() == 1);
  CHECK(Parser("[\"a\\nb\"]").parse().a[0].s == "a\nb");
}

// The cases below mirror TestPulseGatedShots in
// baristaos/test/test_machine_state.py: the same scenarios, poured at
// 1.7 ml/s here and one pulse per tick there.
TEST_CASE("a vent inside the dwell closes the pull") {
  barista::Machine machine;
  Clock clock;
  Meter meter;
  pour_pulses(machine, clock, meter, 30, 0.1, 0.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 200, 0.1, 9.0, 1.2, 1.7);
  // 0.7 s of a vented head: long enough for the meter to show the water
  // stopped, less than the 0.8 s dwell. The next pull follows at once.
  pour_pulses(machine, clock, meter, 7, 0.1, 0.2, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 200, 0.1, 9.0, 1.2, 1.7);
  pour_pulses(machine, clock, meter, 40, 0.1, 0.0, 1.2, 0.0);
  REQUIRE(machine.saved().size() == 2);
  for (const barista::SavedShot& shot : machine.saved()) CHECK(shot.seconds < 21.0);
}

TEST_CASE("a low head sample while water flows does not split the pull") {
  barista::Machine machine;
  Clock clock;
  Meter meter;
  pour_pulses(machine, clock, meter, 30, 0.1, 0.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 100, 0.1, 9.0, 1.2, 1.7);
  // One valid low reading mid-pour. The meter still counts: not a vent.
  pour_pulses(machine, clock, meter, 1, 0.1, 0.2, 1.2, 1.7);
  pour_pulses(machine, clock, meter, 100, 0.1, 9.0, 1.2, 1.7);
  // A pause that keeps the head charged still holds.
  pour_pulses(machine, clock, meter, 30, 0.1, 8.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 100, 0.1, 9.0, 1.2, 1.7);
  pour_pulses(machine, clock, meter, 40, 0.1, 0.0, 1.2, 0.0);
  REQUIRE(machine.saved().size() == 1);
  CHECK(machine.saved()[0].seconds > 29.0);
}

TEST_CASE("a short vent with the water just stopped waits for the dwell") {
  barista::Machine machine;
  Clock clock;
  Meter meter;
  pour_pulses(machine, clock, meter, 30, 0.1, 0.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 100, 0.1, 9.0, 1.2, 1.7);
  // 0.4 s: the meter has not yet shown the water stopped, and the dwell
  // has not passed, so the pour that follows is the same pull.
  pour_pulses(machine, clock, meter, 4, 0.1, 0.2, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 100, 0.1, 9.0, 1.2, 1.7);
  pour_pulses(machine, clock, meter, 40, 0.1, 0.0, 1.2, 0.0);
  CHECK(machine.saved().size() == 1);
}

TEST_CASE("a failed head read inside the dwell does not split the pull") {
  barista::Machine machine;
  Clock clock;
  Meter meter;
  pour_pulses(machine, clock, meter, 30, 0.1, 0.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 200, 0.1, 9.0, 1.2, 1.7);
  // One sample with no head reading: not a measured vent.
  clock.advance(0.1);
  meter.pulses += 1;
  barista::Reading missing;
  missing.boiler_bar = 1.2;
  missing.flow_mls = 1.7;
  missing.pulses = meter.pulses;
  missing.ml_per_pulse = meter.ml_per_pulse;
  missing.total_ml = static_cast<double>(meter.pulses) * meter.ml_per_pulse;
  machine.update(clock.now(), missing);
  pour_pulses(machine, clock, meter, 200, 0.1, 9.0, 1.2, 1.7);
  pour_pulses(machine, clock, meter, 40, 0.1, 0.0, 1.2, 0.0);
  CHECK(machine.saved().size() == 1);
}

TEST_CASE("a held pull resumes while the boiler is below ready") {
  barista::Machine machine;
  Clock clock;
  Meter meter;
  pour_pulses(machine, clock, meter, 30, 0.1, 0.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 100, 0.1, 9.0, 0.85, 1.7);
  // The head stays charged while the boiler sags: Heating is published
  // and the pull is held.
  pour_pulses(machine, clock, meter, 30, 0.1, 8.0, 0.7, 0.0);
  CHECK(machine.state() == barista::MachineState::Heating);
  bool resumed = false;
  for (int i = 0; i < 100; ++i) {
    pour_pulses(machine, clock, meter, 1, 0.1, 9.0, 0.7, 1.7);
    resumed = resumed || machine.state() == barista::MachineState::Brewing;
  }
  CHECK(resumed);
  pour_pulses(machine, clock, meter, 40, 0.1, 0.0, 1.2, 0.0);
  REQUIRE(machine.saved().size() == 1);
  CHECK(machine.saved()[0].seconds > 18.0);
}

namespace {

// One sample with no head reading, pulses still counted.
void no_head_sample(barista::Machine& machine, Clock& clock, Meter& meter, double flow) {
  clock.advance(0.1);
  meter.carry += flow * 0.1 / meter.ml_per_pulse;
  const auto whole = static_cast<int64_t>(meter.carry);
  meter.carry -= static_cast<double>(whole);
  meter.pulses += whole;
  barista::Reading reading;
  reading.boiler_bar = 1.2;
  reading.flow_mls = flow;
  reading.pulses = meter.pulses;
  reading.ml_per_pulse = meter.ml_per_pulse;
  reading.total_ml = static_cast<double>(meter.pulses) * meter.ml_per_pulse;
  machine.update(clock.now(), reading);
}

}  // namespace

TEST_CASE("a dropped head read does not stop a later pause from holding") {
  barista::Machine machine;
  Clock clock;
  Meter meter;
  pour_pulses(machine, clock, meter, 30, 0.1, 0.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 100, 0.1, 9.0, 1.2, 1.7);
  no_head_sample(machine, clock, meter, 1.7);
  pour_pulses(machine, clock, meter, 100, 0.1, 9.0, 1.2, 1.7);
  // A pause that keeps the head charged, then the same pour again.
  pour_pulses(machine, clock, meter, 30, 0.1, 8.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 100, 0.1, 9.0, 1.2, 1.7);
  pour_pulses(machine, clock, meter, 40, 0.1, 0.0, 1.2, 0.0);
  REQUIRE(machine.saved().size() == 1);
  CHECK(machine.saved()[0].seconds > 29.0);
}

TEST_CASE("a pause with no head reading ends at the merge window") {
  barista::Machine machine;
  Clock clock;
  Meter meter;
  pour_pulses(machine, clock, meter, 30, 0.1, 0.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 200, 0.1, 9.0, 1.2, 1.7);
  // The pull holds from the sample that leaves Brewing. No reading cannot
  // confirm a vent, so it stays open until the merge window, then saves.
  std::optional<double> held_at;
  bool checked_before = false;
  bool checked_after = false;
  for (int i = 0; i < 140; ++i) {
    if (i < 20) {
      pour_pulses(machine, clock, meter, 1, 0.1, 8.0, 1.2, 0.0);
    } else {
      no_head_sample(machine, clock, meter, 0.0);
    }
    if (!held_at && machine.state() != barista::MachineState::Brewing) held_at = clock.now();
    if (!held_at) continue;
    const double held = clock.now() - *held_at;
    if (held > 9.75 && held < 9.95) {
      CHECK(machine.shot_open());
      CHECK(machine.saved().empty());
      checked_before = true;
    }
    if (held > 10.05 && held < 10.25) {
      CHECK_FALSE(machine.shot_open());
      CHECK(machine.saved().size() == 1);
      checked_after = true;
    }
  }
  REQUIRE(checked_before);
  REQUIRE(checked_after);
  CHECK(machine.saved().size() == 1);
  pour_pulses(machine, clock, meter, 200, 0.1, 9.0, 1.2, 1.7);
  pour_pulses(machine, clock, meter, 40, 0.1, 0.0, 1.2, 0.0);
  CHECK(machine.saved().size() == 2);
}

TEST_CASE("a vented pull keeps its pulses out of the next") {
  barista::Machine machine;
  Clock clock;
  Meter meter;
  pour_pulses(machine, clock, meter, 30, 0.1, 0.0, 1.2, 0.0);
  const int64_t before = meter.pulses;
  pour_pulses(machine, clock, meter, 200, 0.1, 9.0, 1.2, 1.7);
  const int64_t first = meter.pulses - before;
  pour_pulses(machine, clock, meter, 7, 0.1, 0.2, 1.2, 0.0);
  const int64_t between = meter.pulses;
  pour_pulses(machine, clock, meter, 200, 0.1, 9.0, 1.2, 1.7);
  const int64_t second = meter.pulses - between;
  pour_pulses(machine, clock, meter, 40, 0.1, 0.0, 1.2, 0.0);
  REQUIRE(machine.saved().size() == 2);
  // Each pull is its own pulses, at most one 0.1 s step short of it.
  const double ml_per_pulse = meter.ml_per_pulse;
  CHECK(machine.saved()[0].ml <= static_cast<double>(first) * ml_per_pulse + 0.05);
  CHECK(machine.saved()[1].ml <= static_cast<double>(second) * ml_per_pulse + 0.05);
  CHECK(machine.saved()[1].ml >= static_cast<double>(second) * ml_per_pulse - 0.25);
  // One pulse per 0.1 s step: first pulse to last is (pulses - 1) steps.
  CHECK(machine.saved()[1].seconds <= static_cast<double>(second - 1) * 0.1 + 0.05);
}

TEST_CASE("a closed pull's last pulses do not open the next") {
  barista::Machine machine;
  Clock clock;
  Meter meter;
  pour_pulses(machine, clock, meter, 30, 0.1, 0.0, 1.2, 0.0);
  pour_pulses(machine, clock, meter, 200, 0.1, 9.0, 1.2, 1.7);
  pour_pulses(machine, clock, meter, 7, 0.1, 0.2, 1.2, 0.0);
  REQUIRE_FALSE(machine.shot_open());
  // One new pulse with the head high again. The window still holds the
  // last pull's pulses, but one pulse is not flow.
  barista::Reading reading;
  reading.head_bar = 9.0;
  reading.boiler_bar = 1.2;
  reading.flow_mls = 1.7;
  reading.ml_per_pulse = meter.ml_per_pulse;
  clock.advance(0.1);
  meter.pulses += 1;
  reading.pulses = meter.pulses;
  reading.total_ml = static_cast<double>(meter.pulses) * meter.ml_per_pulse;
  machine.update(clock.now(), reading);
  CHECK_FALSE(machine.shot_open());
  clock.advance(0.1);
  meter.pulses += 1;
  reading.pulses = meter.pulses;
  reading.total_ml = static_cast<double>(meter.pulses) * meter.ml_per_pulse;
  machine.update(clock.now(), reading);
  CHECK(machine.shot_open());
}
