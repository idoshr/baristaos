#include "barista/display.hpp"

#include "barista/board_pins.hpp"
#include "barista/ch422g.hpp"
#include "barista/i2c_bus.hpp"

#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "esp_lcd_panel_ops.h"
#include "esp_lcd_panel_rgb.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

namespace barista {
namespace {

constexpr const char* kTag = "display";

esp_lcd_panel_handle_t panel = nullptr;
i2c_master_dev_handle_t ch422_sys = nullptr;
i2c_master_dev_handle_t ch422_io = nullptr;

esp_err_t cached_device(uint8_t addr, i2c_master_dev_handle_t* slot) {
  if (*slot != nullptr) return ESP_OK;
  i2c_device_config_t dev = {};
  dev.dev_addr_length = I2C_ADDR_BIT_LEN_7;
  dev.device_address = addr;
  dev.scl_speed_hz = 400000;
  return i2c_master_bus_add_device(i2c_bus(), &dev, slot);
}

esp_err_t write_cached(i2c_master_dev_handle_t device, uint8_t value) {
  return i2c_master_transmit(device, &value, 1, 50);
}

// Both writes are attempted even if the first fails, as before. The first
// error is returned.
esp_err_t ch422_write(const Ch422PanelConfig& config) {
  esp_err_t sys = cached_device(kCh422SetSys, &ch422_sys);
  if (sys == ESP_OK) sys = write_cached(ch422_sys, config.sys);
  esp_err_t io = cached_device(kCh422WriteIo, &ch422_io);
  if (io == ESP_OK) io = write_cached(ch422_io, config.io);
  return sys != ESP_OK ? sys : io;
}

bool answers(uint8_t addr) {
  return i2c_master_probe(i2c_bus(), addr, 50) == ESP_OK;
}

}  // namespace

DisplayMode display_mode_from_config() {
#if defined(CONFIG_BARISTA_DISPLAY_ALWAYS) && CONFIG_BARISTA_DISPLAY_ALWAYS
  return DisplayMode::Always;
#elif defined(CONFIG_BARISTA_DISPLAY_NEVER) && CONFIG_BARISTA_DISPLAY_NEVER
  return DisplayMode::Never;
#else
  return DisplayMode::Auto;
#endif
}

DisplayProbe display_probe() {
  DisplayProbe probe;
  if (i2c_bus_start() != ESP_OK || i2c_bus() == nullptr) return probe;

  // GT911 reset. INT (GPIO4) low while TP_RST rises selects 0x5D; both
  // addresses are probed anyway. A failed CH422G write means the panel
  // and touch resets cannot be driven, so the screen cannot start.
  gpio_reset_pin(static_cast<gpio_num_t>(BARISTA_PIN_TP_IRQ));
  gpio_set_direction(static_cast<gpio_num_t>(BARISTA_PIN_TP_IRQ), GPIO_MODE_OUTPUT);
  gpio_set_level(static_cast<gpio_num_t>(BARISTA_PIN_TP_IRQ), 0);
  probe.ch422g = ch422_write(ch422_touch_reset_hold()) == ESP_OK;
  if (probe.ch422g) {
    vTaskDelay(pdMS_TO_TICKS(10));
    ch422_write(ch422_touch_released());
    // GT911 datasheet: at least 50 ms after reset before I2C.
    vTaskDelay(pdMS_TO_TICKS(100));
  }
  gpio_set_direction(static_cast<gpio_num_t>(BARISTA_PIN_TP_IRQ), GPIO_MODE_INPUT);

  probe.gt911 = probe.ch422g && (answers(kGt911AddrPrimary) || answers(kGt911AddrBackup));
  ESP_LOGI(kTag, "probe: CH422G %s, GT911 %s", probe.ch422g ? "yes" : "no",
           probe.gt911 ? "yes" : "no");
  return probe;
}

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

  // Same bus as the ADS1115. Creating I2C_NUM_0 again fails.
  // IO_OE is global, so DI0 and DI1 are outputs in this mode and are
  // not read. See ch422g.hpp.
  // Without this write the backlight stays off, so the screen would be
  // dark: report it and release the panel so main runs headless.
  err = i2c_bus_start();
  if (err == ESP_OK && i2c_bus() == nullptr) err = ESP_ERR_INVALID_STATE;
  if (err == ESP_OK) err = ch422_write(ch422_panel_on());
  if (err != ESP_OK) {
    // One of the two writes may have landed and switched DISP on. Try to
    // switch it off again, as display_stop() does, and say if that failed.
    const esp_err_t off =
        i2c_bus() != nullptr ? ch422_write(ch422_touch_released()) : ESP_ERR_INVALID_STATE;
    if (off == ESP_OK) {
      ESP_LOGW(kTag, "CH422G panel-on write failed (%s); backlight is off",
               esp_err_to_name(err));
    } else {
      ESP_LOGE(kTag, "CH422G panel-on write failed (%s), backlight-off write failed (%s)",
               esp_err_to_name(err), esp_err_to_name(off));
    }
    esp_lcd_panel_del(panel);
    panel = nullptr;
    return err;
  }
  ESP_LOGI(kTag, "CH422G panel outputs on the shared I2C bus; DI pins are not inputs");
  ESP_LOGI(kTag, "RGB panel %dx%d", BARISTA_LCD_H_RES, BARISTA_LCD_V_RES);
  return ESP_OK;
}

void display_stop() {
  // Backlight off, touch out of reset, TF card still deselected.
  if (i2c_bus() != nullptr) ch422_write(ch422_touch_released());
  if (panel != nullptr) {
    esp_lcd_panel_del(panel);
    panel = nullptr;
  }
}

esp_lcd_panel_handle_t display_panel() { return panel; }

}  // namespace barista
