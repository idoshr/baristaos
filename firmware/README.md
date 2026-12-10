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
  Head on A0, boiler on A1. The schematic places an NDC7002N between
  SDA and D_SDA, and between SCL and D_SCL, with pull-ups on both
  sides, so the terminal is already level-shifted. No external
  shifter is required for that connector.
- The ADS1115 in this firmware uses the ±6.144 V PGA (config
  PGA[2:0] = 000). A 0.5–4.5 V signal fits in that code range, so
  there is no divider. TI ADS1115 datasheet (SBAS444), Absolute
  Maximum Ratings: an analog input must stay within GND−0.3 V to
  VDD+0.3 V. 4.5 V is inside that window only if the converter's
  VDD is high enough (a 5 V supply). The ±6.144 V range does not
  raise the pin limit.
- TF card SPI is GPIO11 MOSI, GPIO12 SCK, GPIO13 MISO, with CS on
  CH422G EXIO4. Wiki, Pinouts, "TF card interface". The schematic
  shows 0 ohm R106, R107 and R108 in series on MOSI, SCK and MISO,
  and 10k R50, R49 and R48 on those same nets. The text does not
  name the other end of the 10k parts, so this is not called a
  pull-up. GPIO13 (MISO) is the flow-pulse candidate: the TF
  interface already uses it as an input, and Lite does not use the
  card. MOSI and SCK are the host's outputs. `BARISTA_FLOW_ON_TF`
  defaults off, so PCNT is not started and the pin is not wired.
- Flow is not wired. Wiki, Pinouts does not list a spare GPIO.
  Schematic net IO6 / RTC_INT is GPIO6, which the plain 4.3 build
  used for the pulse, so that pin is not reused. DI0 is not assigned
  either. The CH422G cannot make DI0 an input while EXIO1–EXIO4 stay
  outputs: IO_OE is one bit for IO0–IO7 (WCH CH422G datasheet,
  set-system-parameter command). The panel config keeps IO_OE set
  so the backlight and resets stay driven, and does not read DI.
- Power. Wiki, Specifications: USB-C 5 V, or DC 7–36 V.

Open, because the 4.3B docs do not confirm the ADS1115 supply:

- Wiki overview item 14 says the I2C terminal VOUT can be 5 V or
  3.3 V, switched by an on-board resistor. It does not say which way
  the board ships. The schematic names I2C_VCC on the terminal side
  of the level shifter. It does not show an ADS1115, and it does not
  say that VOUT is that converter's VDD. A 4.5 V sensor output is
  therefore not claimed to be inside the ADS1115 absolute maximum.
