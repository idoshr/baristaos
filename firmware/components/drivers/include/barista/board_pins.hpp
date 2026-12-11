#pragma once

// Waveshare ESP32-S3-Touch-LCD-4.3B (the B variant).
// Pins below are copied from the wiki pinout and the schematic net names.
// The plain ESP32-S3-Touch-LCD-4.3 map is not a source.
// Wiki: https://www.waveshare.com/wiki/ESP32-S3-Touch-LCD-4.3B
// Schematic: https://files.waveshare.com/wiki/ESP32-S3-Touch-LCD-4.3B/ESP32-S3-Touch-LCD-4.3B-Sch.pdf
// Hardware is not verified on a Lite board yet.

#define BARISTA_LCD_H_RES 800
#define BARISTA_LCD_V_RES 480
// The wiki's LVGL note mentions PCLK 21 MHz as a benchmark, not as the
// panel timing. 16 MHz is unchanged until that timing is specified.
#define BARISTA_LCD_PCLK_HZ (16 * 1000 * 1000)

// Wiki, Pinouts, "LCD interface".
#define BARISTA_PIN_HSYNC 46  // HSYNC
#define BARISTA_PIN_VSYNC 3   // VSYNC
#define BARISTA_PIN_DE 5      // DE
#define BARISTA_PIN_PCLK 7    // PCLK

// Same section, RGB565 order B3..B7, G2..G7, R3..R7.
#define BARISTA_PIN_DATA0 14   // B3
#define BARISTA_PIN_DATA1 38   // B4
#define BARISTA_PIN_DATA2 18   // B5
#define BARISTA_PIN_DATA3 17   // B6
#define BARISTA_PIN_DATA4 10   // B7
#define BARISTA_PIN_DATA5 39   // G2
#define BARISTA_PIN_DATA6 0    // G3
#define BARISTA_PIN_DATA7 45   // G4
#define BARISTA_PIN_DATA8 48   // G5
#define BARISTA_PIN_DATA9 47   // G6
#define BARISTA_PIN_DATA10 21  // G7
#define BARISTA_PIN_DATA11 1   // R3
#define BARISTA_PIN_DATA12 2   // R4
#define BARISTA_PIN_DATA13 42  // R5
#define BARISTA_PIN_DATA14 41  // R6
#define BARISTA_PIN_DATA15 40  // R7

// Wiki, Pinouts, "I2C interface" and "Touch screen interface".
// GPIO8/GPIO9 are the one bus for the CH422G, the GT911, the PCF85063,
// and the external I2C terminal. The ADS1115 uses that terminal.
// Wiki, Precautions: occupied addresses include 0x20-0x27, 0x30-0x3F,
// 0x51 and 0x5D. 0x48 is not in that list.
#define BARISTA_PIN_SDA 8
#define BARISTA_PIN_SCL 9
#define BARISTA_ADS1115_ADDR 0x48

// Wiki, Pinouts, "Touch screen interface". On the board, not a free GPIO.
#define BARISTA_PIN_TP_IRQ 4

// Schematic net IO6 / RTC_INT. Not listed in the wiki pinout, and not a
// terminal. The plain 4.3 build used GPIO6 for the flow pulse. That net
// is the RTC interrupt here, so it is not reused.
#define BARISTA_PIN_RTC_INT 6

// Wiki, Pinouts, "Isolated IO interface". CH422G inputs, not ESP32 GPIOs.
// EXIO5 is DI1 in that table and on schematic net EXIO5 / DI1. The
// SD_Test write-up also names a USB_SEL pin, so EXIO5 is not assigned.
#define BARISTA_EXIO_DI0 0
#define BARISTA_EXIO_TP_RST 1
#define BARISTA_EXIO_DISP 2
#define BARISTA_EXIO_LCD_RST 3
#define BARISTA_EXIO_SD_CS 4
#define BARISTA_EXIO_DI1 5

// Wiki, Pinouts, "TF card interface". SD_CS is EXIO4, above.
// Schematic: 0 ohm R106 (MOSI), R107 (SCK) and R108 (MISO), and 10k
// R50, R49 and R48 on those nets. GPIO13 (MISO) is the flow-pulse
// input because the TF interface already treats it as an input.
// On by default (BARISTA_FLOW_ON_TF). GPIO13 is 3.3 V only. See Kconfig.
#define BARISTA_PIN_TF_MOSI 11
#define BARISTA_PIN_TF_SCK 12
#define BARISTA_PIN_TF_MISO 13

#if __has_include("sdkconfig.h")
#include "sdkconfig.h"
#define BARISTA_HAS_SDKCONFIG 1
#endif

// Firmware: follows menuconfig, where the default is on. Host tests have
// no sdkconfig.h and mirror that default.
#if defined(BARISTA_HAS_SDKCONFIG)
#if defined(CONFIG_BARISTA_FLOW_ON_TF) && CONFIG_BARISTA_FLOW_ON_TF
#define BARISTA_FLOW_GPIO_ASSIGNED 1
#else
#define BARISTA_FLOW_GPIO_ASSIGNED 0
#endif
#else
#define BARISTA_FLOW_GPIO_ASSIGNED 1
#endif

#if BARISTA_FLOW_GPIO_ASSIGNED
#define BARISTA_PIN_FLOW BARISTA_PIN_TF_MISO
#endif
