idf_component_register(
    SRCS "now_screen.cpp"
    INCLUDE_DIRS "include"
    REQUIRES lvgl__lvgl core
)

# The registry component is lvgl__lvgl. It includes lv_conf.h only when
# LV_CONF_INCLUDE_SIMPLE is set while that library is compiled.
idf_component_get_property(lvgl_lib lvgl__lvgl COMPONENT_LIB)
target_compile_options(${lvgl_lib} PUBLIC -DLV_CONF_INCLUDE_SIMPLE)
target_include_directories(${lvgl_lib} PUBLIC "${CMAKE_SOURCE_DIR}/main")
