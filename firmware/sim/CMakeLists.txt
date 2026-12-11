cmake_minimum_required(VERSION 3.16)
project(barista_now_sim CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

include(FetchContent)
FetchContent_Declare(
    lvgl
    GIT_REPOSITORY https://github.com/lvgl/lvgl.git
    GIT_TAG v9.2.2
    GIT_SHALLOW TRUE
)
set(LV_CONF_PATH ${CMAKE_CURRENT_SOURCE_DIR}/lv_conf.h CACHE STRING "" FORCE)
set(LV_CONF_BUILD_DISABLE_EXAMPLES ON CACHE BOOL "" FORCE)
set(LV_CONF_BUILD_DISABLE_DEMOS ON CACHE BOOL "" FORCE)
FetchContent_MakeAvailable(lvgl)

find_package(SDL2 REQUIRED)
# LVGL compiles its own SDL driver, so it needs the SDL2 headers as well
# when SDL2 is not installed under a system prefix.
target_include_directories(lvgl PRIVATE ${SDL2_INCLUDE_DIRS})

add_executable(now_sim
    main.cpp
    ../components/ui/now_screen.cpp
    ../components/core/machine.cpp
)
target_include_directories(now_sim PRIVATE
    ../components/ui/include
    ../components/core/include
    ../host
    ${SDL2_INCLUDE_DIRS}
)
target_compile_definitions(now_sim PRIVATE LV_CONF_INCLUDE_SIMPLE)
target_include_directories(now_sim BEFORE PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})
target_link_libraries(now_sim PRIVATE lvgl ${SDL2_LIBRARIES})
