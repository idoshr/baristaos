#pragma once

// Waveshare ESP32-S3-Touch-LCD-4.3.
// Pin map and RGB timings are from Waveshare's ESP-IDF demo:
// https://github.com/waveshareteam/ESP32-S3-Touch-LCD-4.3/blob/master/examples/ESP-IDF/09_lvgl_v9_demo/components/waveshare_rgb_lcd_port.h
// Hardware is not verified on a Lite board yet.

#define BARISTA_LCD_H_RES 800
#define BARISTA_LCD_V_RES 480
#define BARISTA_LCD_PCLK_HZ (16 * 1000 * 1000)

#define BARISTA_PIN_HSYNC 46
#define BARISTA_PIN_VSYNC 3
#define BARISTA_PIN_DE 5
#define BARISTA_PIN_PCLK 7

#define BARISTA_PIN_DATA0 14
#define BARISTA_PIN_DATA1 38
#define BARISTA_PIN_DATA2 18
#define BARISTA_PIN_DATA3 17
#define BARISTA_PIN_DATA4 10
#define BARISTA_PIN_DATA5 39
#define BARISTA_PIN_DATA6 0
#define BARISTA_PIN_DATA7 45
#define BARISTA_PIN_DATA8 48
#define BARISTA_PIN_DATA9 47
#define BARISTA_PIN_DATA10 21
#define BARISTA_PIN_DATA11 1
#define BARISTA_PIN_DATA12 2
#define BARISTA_PIN_DATA13 42
#define BARISTA_PIN_DATA14 41
#define BARISTA_PIN_DATA15 40

// Board I2C connector: SDA GPIO8, SCL GPIO9. Shared with the GT911 touch
// controller. The Grove ADS1115 sits on this bus through a bidirectional
// level shifter. Address 0x48 is free (avoid 0x20-0x27, 0x30-0x3F, 0x5D).
#define BARISTA_PIN_SDA 8
#define BARISTA_PIN_SCL 9
#define BARISTA_ADS1115_ADDR 0x48

// Sensor AD connector, HY2.0 3-pin. The flow meter's 5 V pulse crosses a
// PC817 optocoupler and arrives here at 3.3 V.
#define BARISTA_PIN_FLOW 6
