idf_component_register(
    SRCS "sensors.cpp" "display.cpp"
    INCLUDE_DIRS "include"
    REQUIRES esp_lcd driver esp_timer
)
