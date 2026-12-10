# BaristaOS Lite

A second tier, not a replacement for the Pi version. This folder is the
ESP-IDF firmware for the Waveshare ESP32-S3-Touch-LCD-4.3B. M1 is the
shot timer and the Now screen. There is no Wi-Fi yet.

The hardware has not been verified. Pins are cited in
`components/drivers/include/barista/board_pins.hpp` from the 4.3B
wiki and schematic. The plain 4.3 map is not used.

```text
https://www.waveshare.com/wiki/ESP32-S3-Touch-LCD-4.3B
https://files.waveshare.com/wiki/ESP32-S3-Touch-LCD-4.3B/ESP32-S3-Touch-LCD-4.3B-Sch.pdf
```

Pulses per litre and the transducer voltage ends are marked TODO until
a litre is measured and each sensor is calibrated.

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

Sources are the 4.3B wiki section named in each line, plus the schematic
where the wiki does not name the net. The URLs are at the top of this file.

- ADS1115 at I2C address 0x48 on the board's external I2C terminal.
  Wiki, Pinouts, "I2C interface": SDA is GPIO8 and SCL is GPIO9, the
  same bus as the touch controller, the CH422G, and the PCF85063.
  Wiki, Precautions: 0x48 is not one of the occupied addresses.
  Head on A0, boiler on A1. The terminal's VOUT is 5 V or 3.3 V,
  selected by an on-board resistor (wiki overview, item 14). Which of
  those the ADS1115 should use is not decided here.
- Flow is not wired to a GPIO. Wiki, Pinouts does not list a spare
  GPIO. Schematic net IO6 / RTC_INT is GPIO6, which the plain 4.3
  build used for the pulse, so that pin is not reused. Wiki, Pinouts,
  "Isolated IO interface": DI0 is CH422G EXIO0 and DI1 is EXIO5.
  Those are 5–36 V isolated inputs, read by polling the expander, not
  by the pulse counter. The firmware does not count pulses until a
  pin is chosen.
- Power. Wiki, Specifications: USB-C 5 V, or DC 7–36 V.
