#include "barista/machine.hpp"
#include "barista/now_screen.hpp"
#include "json_min.hpp"

#include "lvgl.h"

#include <SDL2/SDL.h>

#include <cmath>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace {

struct Sample {
  double t, head, boiler, flow;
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
  if (!in) throw std::runtime_error("missing " + path);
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
      // [t, head_bar, boiler_bar, flow_mls], all numbers.
      bool valid = row.kind == barista_json::Value::Kind::Array && row.a.size() == 4;
      for (size_t i = 0; valid && i < 4; ++i) {
        valid = row.a[i].kind == barista_json::Value::Kind::Number;
      }
      if (!valid) {
        throw std::runtime_error("sequence " + sequence.name + ", row " +
                                 std::to_string(sequence.samples.size()) +
                                 ": expected four numbers");
      }
      sequence.samples.push_back(Sample{row.a[0].n, row.a[1].n, row.a[2].n, row.a[3].n});
    }
    sequences.push_back(std::move(sequence));
  }
  return sequences;
}

size_t play_until(barista::Machine& machine, Clock& clock, double& total, const Sequence& sequence,
                  size_t index, double stop_at, double* head, double* boiler) {
  double previous = index == 0 ? 0 : sequence.samples[index - 1].t;
  for (; index < sequence.samples.size(); ++index) {
    const Sample& sample = sequence.samples[index];
    *head = sample.head;
    *boiler = sample.boiler;
    if (index == 0) {
      clock.advance(1.0);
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
    machine.update(clock.now(), reading);
    if (sample.t >= stop_at) return index + 1;
  }
  return index;
}

bool save_png_via_bmp(SDL_Renderer* renderer, const std::string& path) {
  // Size the surface from the renderer, so a resized window cannot read
  // back more pixels than the surface holds.
  int width = 0;
  int height = 0;
  if (!renderer || SDL_GetRendererOutputSize(renderer, &width, &height) != 0) return false;
  if (width <= 0 || height <= 0) return false;
  SDL_Surface* surface =
      SDL_CreateRGBSurfaceWithFormat(0, width, height, 32, SDL_PIXELFORMAT_ARGB8888);
  if (!surface) return false;
  const SDL_Rect area{0, 0, width, height};
  const int rc = SDL_RenderReadPixels(renderer, &area, SDL_PIXELFORMAT_ARGB8888, surface->pixels,
                                      surface->pitch);
  if (rc != 0) {
    SDL_FreeSurface(surface);
    return false;
  }
  const std::string bmp = path + ".bmp";
  const int saved = SDL_SaveBMP(surface, bmp.c_str());
  SDL_FreeSurface(surface);
  return saved == 0;
}

void fill_curve(const std::vector<barista::CurvePoint>& points, CurveSample* out, int cap,
                int* count) {
  int n = static_cast<int>(points.size());
  if (n > cap) n = cap;
  for (int i = 0; i < n; ++i) {
    out[i].t = points[i].t;
    out[i].head_bar = points[i].head_bar;
  }
  *count = n;
}

bool present(const char* label, const char* detail, bool brewing, bool heating, double head,
             double boiler, double seconds, double flow, double volume, bool has_last,
             double last_ml, double last_seconds, const CurveSample* live, int live_count,
             const CurveSample* last, int last_count, const std::string& path) {
  NowView view{};
  view.label = label;
  view.detail = detail;
  view.brewing = brewing;
  view.heating = heating;
  view.head_bar = head;
  view.boiler_bar = boiler;
  view.seconds = seconds;
  view.flow_mls = flow;
  view.volume_ml = volume;
  view.has_last_shot = has_last;
  view.last_shot_ml = last_ml;
  view.last_shot_seconds = last_seconds;
  view.live = live;
  view.live_count = live_count;
  view.last = last;
  view.last_count = last_count;
  now_screen_set(view);
  for (int i = 0; i < 5; ++i) {
    lv_timer_handler();
    SDL_Delay(10);
  }
  lv_refr_now(nullptr);
  SDL_Renderer* renderer = static_cast<SDL_Renderer*>(
      lv_sdl_window_get_renderer(lv_display_get_default()));
  if (!save_png_via_bmp(renderer, path)) {
    std::cerr << "screenshot failed for " << path << ": " << SDL_GetError() << "\n";
    return false;
  }
  std::cout << path << ".bmp " << label << "\n";
  return true;
}

}  // namespace

int main(int argc, char** argv) {
  const std::string replay = argc > 1 ? argv[1] : "contracts/replay/appartamento_2026_12_08.json";
  const std::string out_dir = argc > 2 ? argv[2] : "/opt/cursor/artifacts";
  std::vector<Sequence> sequences;
  try {
    sequences = load_sequences(replay);
  } catch (const std::exception& error) {
    std::cerr << replay << ": " << error.what() << "\n";
    return 1;
  }
  // Off, heating, warm-up and the shot, in that order.
  if (sequences.size() < 4) {
    std::cerr << replay << ": expected 4 sequences, found " << sequences.size() << "\n";
    return 1;
  }
  std::error_code made;
  std::filesystem::create_directories(out_dir, made);
  if (made) {
    std::cerr << out_dir << ": " << made.message() << "\n";
    return 1;
  }

  SDL_SetHint(SDL_HINT_RENDER_DRIVER, "software");
  lv_init();
  lv_display_t* display = lv_sdl_window_create(800, 480);
  lv_sdl_window_set_title(display, "BaristaOS Lite");
  now_screen_build();

  barista::Machine machine;
  Clock clock;
  double total = 0;
  double head = 0;
  double boiler = 0;
  play_until(machine, clock, total, sequences[0], 0, 1e9, &head, &boiler);
  play_until(machine, clock, total, sequences[1], 0, 1e9, &head, &boiler);
  size_t warm = play_until(machine, clock, total, sequences[2], 0, 250, &head, &boiler);
  const double heat_head = head;
  const double heat_boiler = boiler;
  play_until(machine, clock, total, sequences[2], warm, 540, &head, &boiler);
  const double ready_head = head;
  const double ready_boiler = boiler;

  bool brewing = false;
  bool first = true;
  double previous = 0;
  double shot_flow = 0;
  for (const Sample& sample : sequences[3].samples) {
    if (first) {
      clock.advance(1.0);
      first = false;
    } else {
      clock.advance(sample.t - previous);
      total += sample.flow * (sample.t - previous);
    }
    previous = sample.t;
    barista::Reading reading;
    reading.head_bar = sample.head;
    reading.boiler_bar = sample.boiler;
    reading.flow_mls = sample.flow;
    reading.total_ml = total;
    machine.update(clock.now(), reading);
    head = sample.head;
    boiler = sample.boiler;
    shot_flow = sample.flow;
    if (machine.state() == barista::MachineState::Brewing && machine.shot_seconds() >= 18.0) {
      brewing = true;
      break;
    }
  }
  if (!brewing) {
    std::cerr << "shot never reached 18 s, state " << machine.label() << "\n";
    return 1;
  }
  CurveSample live_curve[480];
  int live_count = 0;
  fill_curve(machine.curve(), live_curve, 480, &live_count);
  const double shot_seconds = machine.shot_seconds();
  const double shot_ml = machine.shot_ml();
  char heat_detail[64];
  std::snprintf(heat_detail, sizeof(heat_detail), "%.1f of 0.8 bar", heat_boiler);

  // Finish the shot so the idle screens can show its curve, faded.
  for (const Sample& sample : sequences[3].samples) {
    if (sample.t <= previous) continue;
    clock.advance(sample.t - previous);
    total += sample.flow * (sample.t - previous);
    previous = sample.t;
    barista::Reading reading;
    reading.head_bar = sample.head;
    reading.boiler_bar = sample.boiler;
    reading.flow_mls = sample.flow;
    reading.total_ml = total;
    machine.update(clock.now(), reading);
  }
  CurveSample last_curve[480];
  int last_count = 0;
  // The saved shot's curve: a flush after it would replace curve().
  fill_curve(machine.last_curve(), last_curve, 480, &last_count);

  if (machine.saved().empty()) {
    std::cerr << "replay ended before a shot was saved, state " << machine.label() << "\n";
    return 1;
  }
  const barista::SavedShot& saved = machine.saved().back();
  bool ok = true;
  ok &= present("Heating", heat_detail, false, true, heat_head, heat_boiler, 0, 0, 0, false, 0, 0,
                nullptr, 0, last_curve, last_count, out_dir + "/lite-now-heating");
  ok &= present("Ready for a shot", "", false, false, ready_head, ready_boiler, 0, 0, 0, true,
                saved.ml, saved.seconds, nullptr, 0, last_curve, last_count,
                out_dir + "/lite-now-ready");
  ok &= present("Shot running", "Aiming for 25 to 30 s", true, false, head, boiler, shot_seconds,
                shot_flow, shot_ml, false, 0, 0, live_curve, live_count, nullptr, 0,
                out_dir + "/lite-now-shot");
  return ok ? 0 : 1;
}
