#include "barista/machine.hpp"
#include "barista/now_screen.hpp"
#include "json_min.hpp"

#include "lvgl.h"

#include <SDL2/SDL.h>

#include <cmath>
#include <cstdio>
#include <fstream>
#include <iostream>
#include <sstream>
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
  SDL_Surface* surface = SDL_CreateRGBSurfaceWithFormat(0, 800, 480, 32, SDL_PIXELFORMAT_ARGB8888);
  if (!surface) return false;
  const int rc = SDL_RenderReadPixels(renderer, nullptr, SDL_PIXELFORMAT_ARGB8888, surface->pixels,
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

void present(const barista::Machine& machine, double head, double boiler, const std::string& path) {
  static double curve[120];
  const auto& points = machine.curve();
  int count = 0;
  if (!points.empty()) {
    const int step = std::max(1, static_cast<int>(points.size()) / 80);
    for (size_t i = 0; i < points.size() && count < 80; i += step) {
      curve[count++] = points[i].head_bar;
    }
  }
  NowView view{};
  view.label = machine.label();
  view.head_bar = head;
  view.boiler_bar = boiler;
  view.show_timer = machine.state() == barista::MachineState::Brewing;
  view.seconds = machine.shot_seconds();
  static char detail[64];
  if (machine.state() == barista::MachineState::Heating) {
    std::snprintf(detail, sizeof(detail), "%.1f of 0.8 bar", boiler);
    view.detail = detail;
  } else if (view.show_timer) {
    view.detail = "Aiming for 25 to 30 s";
  } else {
    view.detail = "";
  }
  view.curve_head = curve;
  view.curve_count = count;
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
  } else {
    std::cout << path << ".bmp " << machine.label() << "\n";
  }
}

}  // namespace

int main(int argc, char** argv) {
  const std::string replay = argc > 1 ? argv[1] : "contracts/replay/appartamento_2026_12_08.json";
  const std::string out_dir = argc > 2 ? argv[2] : "/opt/cursor/artifacts";
  const auto sequences = load_sequences(replay);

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
  present(machine, head, boiler, out_dir + "/lite-now-heating");
  play_until(machine, clock, total, sequences[2], warm, 540, &head, &boiler);
  present(machine, head, boiler, out_dir + "/lite-now-ready");

  bool brewing = false;
  bool first = true;
  double previous = 0;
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
    if (machine.state() == barista::MachineState::Brewing && machine.shot_seconds() >= 18.0) {
      brewing = true;
      break;
    }
  }
  if (!brewing) {
    std::cerr << "shot never reached 18 s, state " << machine.label() << "\n";
    return 1;
  }
  present(machine, head, boiler, out_dir + "/lite-now-shot");
  return 0;
}
