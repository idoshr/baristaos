idf_component_register(
    SRCS "sensors.cpp" "display.cpp" "i2c_bus.cpp"
    INCLUDE_DIRS "include"
    REQUIRES esp_lcd driver esp_timer freertos
)
