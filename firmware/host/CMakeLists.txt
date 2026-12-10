cmake_minimum_required(VERSION 3.16)
project(barista_core_tests CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

add_executable(barista_core_tests
    test_main.cpp
    test_replay.cpp
    test_ch422g.cpp
    ../components/core/machine.cpp
)
target_include_directories(barista_core_tests PRIVATE
    ../components/core/include
    ../components/drivers/include
    ../components/ui/include
    third_party
)
target_compile_options(barista_core_tests PRIVATE -Wall -Wextra -Wpedantic)

enable_testing()
add_test(NAME replay COMMAND barista_core_tests
    WORKING_DIRECTORY ${CMAKE_SOURCE_DIR}/../..)
