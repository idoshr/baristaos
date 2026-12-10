#include "barista/display.hpp"

#include "barista/board_pins.hpp"

#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "esp_lcd_panel_ops.h"
#include "esp_lcd_panel_rgb.h"
#include "esp_log.h"

namespace barista {
namespace {

constexpr const char* kTag = "display";

// CH422G addresses 0x24 and 0x38 are in the 4.3B wiki address map
// (Precautions). The byte 0x1E is the previous demo's value. The wiki
// names EXIO1 TP_RST, EXIO2 DISP, EXIO3 LCD_RST and EXIO4 SD_CS, and
// does not publish this byte.
constexpr uint8_t kCh422Io = 0x24;
constexpr uint8_t kCh422Ctrl = 0x38;

esp_lcd_panel_handle_t panel = nullptr;
i2c_master_bus_handle_t bus = nullptr;

esp_err_t write_addr(uint8_t addr, uint8_t value) {
  i2c_device_config_t dev = {};
  dev.dev_addr_length = I2C_ADDR_BIT_LEN_7;
  dev.device_address = addr;
  dev.scl_speed_hz = 400000;
  i2c_master_dev_handle_t device = nullptr;
  esp_err_t err = i2c_master_bus_add_device(bus, &dev, &device);
  if (err != ESP_OK) return err;
  return i2c_master_transmit(device, &value, 1, 50);
}

}  // namespace

esp_err_t display_start() {
  // Timings for the 800x480 panel, from the Waveshare demo cited above.
  esp_lcd_rgb_panel_config_t config = {};
  config.clk_src = LCD_CLK_SRC_DEFAULT;
  config.timings.pclk_hz = BARISTA_LCD_PCLK_HZ;
  config.timings.h_res = BARISTA_LCD_H_RES;
  config.timings.v_res = BARISTA_LCD_V_RES;
  config.timings.hsync_pulse_width = 4;
  config.timings.hsync_back_porch = 8;
  config.timings.hsync_front_porch = 8;
  config.timings.vsync_pulse_width = 4;
  config.timings.vsync_back_porch = 8;
  config.timings.vsync_front_porch = 8;
  config.timings.flags.pclk_active_neg = 1;
  config.data_width = 16;
  config.bits_per_pixel = 16;
  config.num_fbs = 1;
  config.bounce_buffer_size_px = BARISTA_LCD_H_RES * 10;
  config.sram_trans_align = 4;
  config.psram_trans_align = 64;
  config.hsync_gpio_num = static_cast<gpio_num_t>(BARISTA_PIN_HSYNC);
  config.vsync_gpio_num = static_cast<gpio_num_t>(BARISTA_PIN_VSYNC);
  config.de_gpio_num = static_cast<gpio_num_t>(BARISTA_PIN_DE);
  config.pclk_gpio_num = static_cast<gpio_num_t>(BARISTA_PIN_PCLK);
  config.disp_gpio_num = GPIO_NUM_NC;
  const int data[16] = {
      BARISTA_PIN_DATA0,  BARISTA_PIN_DATA1,  BARISTA_PIN_DATA2,  BARISTA_PIN_DATA3,
      BARISTA_PIN_DATA4,  BARISTA_PIN_DATA5,  BARISTA_PIN_DATA6,  BARISTA_PIN_DATA7,
      BARISTA_PIN_DATA8,  BARISTA_PIN_DATA9,  BARISTA_PIN_DATA10, BARISTA_PIN_DATA11,
      BARISTA_PIN_DATA12, BARISTA_PIN_DATA13, BARISTA_PIN_DATA14, BARISTA_PIN_DATA15};
  for (int i = 0; i < 16; ++i) config.data_gpio_nums[i] = data[i];
  config.flags.fb_in_psram = 1;

  esp_err_t err = esp_lcd_new_rgb_panel(&config, &panel);
  if (err != ESP_OK) return err;
  err = esp_lcd_panel_reset(panel);
  if (err != ESP_OK) return err;
  err = esp_lcd_panel_init(panel);
  if (err != ESP_OK) return err;

  i2c_master_bus_config_t bus_config = {};
  bus_config.i2c_port = I2C_NUM_0;
  bus_config.sda_io_num = static_cast<gpio_num_t>(BARISTA_PIN_SDA);
  bus_config.scl_io_num = static_cast<gpio_num_t>(BARISTA_PIN_SCL);
  bus_config.clk_source = I2C_CLK_SRC_DEFAULT;
  bus_config.glitch_ignore_cnt = 7;
  bus_config.flags.enable_internal_pullup = true;
  // The sensor driver may already own the bus. A second install fails on
  // hardware; the panel itself does not need I2C to scan out.
  if (i2c_new_master_bus(&bus_config, &bus) == ESP_OK) {
    // Waveshare backlight and GT911 reset. Not verified on this board.
    write_addr(kCh422Io, 0x01);
    write_addr(kCh422Ctrl, 0x1E);
    ESP_LOGI(kTag, "GT911 shares I2C with the ADS1115; touch read is not verified");
  }
  ESP_LOGI(kTag, "RGB panel %dx%d", BARISTA_LCD_H_RES, BARISTA_LCD_V_RES);
  return ESP_OK;
}

esp_lcd_panel_handle_t display_panel() { return panel; }

}  // namespace barista
