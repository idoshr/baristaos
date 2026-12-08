# BaristaOS Lite

A second tier, not a replacement for the Pi version. This folder is the
ESP-IDF firmware for the Waveshare ESP32-S3-Touch-LCD-4.3. M1 is the shot
timer and the Now screen. There is no Wi-Fi yet.

The hardware has not been verified. Pins, the RGB timings and the GT911
reset sequence come from Waveshare's ESP-IDF demo and are cited in
`components/drivers/include/barista/board_pins.hpp`. Pulses per litre and
the transducer voltage ends are marked TODO until a litre is measured and
each sensor is calibrated.

## Build

ESP-IDF is pinned at **v5.4.2**. The CI job uses `espressif/idf:v5.4.2`.

```bash
# From a shell where ESP-IDF v5.4.2 is exported.
cd firmware
idf.py set-target esp32s3
idf.py build
```

## Flash

The board's USB-C port is the serial console. Hold BOOT if the download
does not start on its own.

```bash
idf.py -p /dev/ttyACM0 flash monitor
```

## Host tests

The shot rules in `components/core` are plain C++17. They do not include
ESP-IDF headers. On a laptop:

```bash
cmake -S firmware/host -B firmware/host/build
cmake --build firmware/host/build
ctest --test-dir firmware/host/build --output-on-failure
```

The replay is `contracts/replay/appartamento_2026_12_08.json`, the same
samples as `tests/fixtures/appartamento_2026_12_08.py`.

## Screen without hardware

`firmware/sim` builds the Now screen with LVGL's SDL driver at 800x480,
the panel's resolution. It needs SDL2 and a network fetch of LVGL 9.2.2
the first time.

```bash
cmake -S firmware/sim -B firmware/sim/build
cmake --build firmware/sim/build
SDL_VIDEODRIVER=dummy firmware/sim/build/now_sim \
  contracts/replay/appartamento_2026_12_08.json /tmp/lite-shots
```

## Wiring the code expects

- Grove ADS1115 at 5 V, I2C address 0x48, through a bidirectional level
  shifter onto GPIO8 (SDA) and GPIO9 (SCL). Head on A0, boiler on A1.
- Flow meter at 5 V. Its pulse crosses a PC817 optocoupler and lands on
  GPIO6, counted by the PCNT peripheral.
