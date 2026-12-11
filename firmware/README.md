# BaristaOS Lite

A second tier, not a replacement for the Pi version. This folder is the
ESP-IDF firmware for the Waveshare ESP32-S3-Touch-LCD-4.3B. M1 is the
shot timer and the Now screen. There is no Wi-Fi yet.

Defaults: flow counting is on (GPIO13), and the screen starts only when
it is detected. Both are under `idf.py menuconfig`, "BaristaOS Lite".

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
  Head on A0, boiler on A1. The schematic places an NDC7002N between
  SDA and D_SDA, and between SCL and D_SCL, with pull-ups on both
  sides, so the terminal is already level-shifted. No external
  shifter is required for that connector.
- The ADS1115 in this firmware uses the ±6.144 V PGA (config
  PGA[2:0] = 000). A 0.5–4.5 V signal fits in that code range, so
  there is no divider. The ADS1115 is powered from the I2C
  terminal's VOUT, which must be set to 5 V. Inputs are then fine
  up to 5 V. TI ADS1115 datasheet (SBAS444), Absolute Maximum
  Ratings: GND−0.3 V to VDD+0.3 V, which is 5.3 V at that supply.
- **Before connecting the transducers:** wiki overview item 14 says
  VOUT is 5 V or 3.3 V, chosen by an on-board resistor. Power the
  board, measure VOUT to GND at the I2C terminal, and only connect
  the 0.5–4.5 V signals if it reads 5 V. At 3.3 V the inputs'
  limit is 3.6 V and a 4.5 V signal can damage the converter: move
  the resistor to 5 V, or add a divider and change the voltage ends
  in `sensors.cpp`.
- TF card SPI is GPIO11 MOSI, GPIO12 SCK, GPIO13 MISO, with CS on
  CH422G EXIO4. Wiki, Pinouts, "TF card interface". The schematic
  shows 0 ohm R106, R107 and R108 in series on MOSI, SCK and MISO,
  and 10k R50, R49 and R48 on those same nets. The text does not
  name the other end of the 10k parts, so this is not called a
  pull-up. GPIO13 (MISO) is the flow-pulse input: the TF interface
  already uses it as an input, and Lite does not use the card. MOSI
  and SCK are the host's outputs.
- Flow pulses go to GPIO13 and are counted by PCNT. This is on by
  default (`BARISTA_FLOW_ON_TF`), because a shot cannot open without
  flow. GPIO13 is a 3.3 V pin and is not 5 V tolerant: drive it from
  the PC817 optocoupler's collector (emitter to GND), not straight
  from a 5 V meter. The firmware enables the internal pull-up. The
  TF card CS (EXIO4) is held high so a card cannot drive MISO; leave
  the socket empty anyway. Wiki, Pinouts does not list a spare GPIO.
  Schematic net IO6 / RTC_INT is GPIO6, which the plain 4.3 build
  used for the pulse, so that pin is not reused. DI0 is not assigned
  either. The CH422G cannot make DI0 an input while EXIO1–EXIO4 stay
  outputs: IO_OE is one bit for IO0–IO7 (WCH CH422G datasheet,
  set-system-parameter command). The panel config keeps IO_OE set
  so the backlight and resets stay driven, and does not read DI.
- Power. Wiki, Specifications: USB-C 5 V, or DC 7–36 V.

## Screen detection

At boot the firmware pulses the GT911 touch reset through the CH422G
(EXIO1), then probes I2C 0x5D and 0x14. The RGB data lines cannot tell
whether a panel is plugged in, and the touch controller is on the same
ribbon, so its answer is the signal.

- Screen found: the RGB panel, LVGL and the Now screen start.
- No screen: headless. Sensors and the shot rules still run, and each
  saved shot is printed on the serial console as one JSON line:

  ```text
  {"event":"shot","uptime_s":812.4,"seconds":28.3,"ml":36.0,"peak_head_bar":9.10,"peak_boiler_bar":1.21,"peak_flow_mls":1.36}
  ```

The JSON line is printed with the screen on too. menuconfig, BaristaOS
Lite, Screen: "Auto-detect" (default), "Always on" for a panel without
touch, or "Never". The backlight stays off until the panel starts.
