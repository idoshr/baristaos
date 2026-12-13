cmake_minimum_required(VERSION 3.16)

# ESP-IDF v5.4.2, pinned in .github/workflows/firmware.yml and firmware/README.md.
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(barista_lite)
