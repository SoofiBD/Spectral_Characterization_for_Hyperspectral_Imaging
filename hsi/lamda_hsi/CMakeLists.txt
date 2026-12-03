cmake_minimum_required(VERSION 3.20)
project(asi_camd VERSION 1.0.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release CACHE STRING "Build type" FORCE)
endif()

# -----------------------------------------------------------------------------
# Platform detection: which ASI lib variant to link
# -----------------------------------------------------------------------------
set(ASI_SDK_ROOT "${CMAKE_SOURCE_DIR}/ASI_linux_mac_SDK_V1.41")
set(ASI_INCLUDE_DIR "${ASI_SDK_ROOT}/include")

if(APPLE)
  if(CMAKE_SYSTEM_PROCESSOR MATCHES "arm64|aarch64")
    set(ASI_LIB_DIR "${ASI_SDK_ROOT}/lib/mac_arm64")
    set(ASI_LIB_FILE "${ASI_LIB_DIR}/libASICamera2.a")
    set(ASI_LIB_STATIC TRUE)
  else()
    set(ASI_LIB_DIR "${ASI_SDK_ROOT}/lib/mac")
    set(ASI_LIB_FILE "${ASI_LIB_DIR}/libASICamera2.dylib")
    set(ASI_LIB_STATIC FALSE)
  endif()
elseif(UNIX)
  if(CMAKE_SYSTEM_PROCESSOR MATCHES "x86_64|amd64")
    set(ASI_LIB_DIR "${ASI_SDK_ROOT}/lib/x64")
  elseif(CMAKE_SYSTEM_PROCESSOR MATCHES "i[3-6]86")
    set(ASI_LIB_DIR "${ASI_SDK_ROOT}/lib/x86")
  elseif(CMAKE_SYSTEM_PROCESSOR MATCHES "aarch64|arm64")
    set(ASI_LIB_DIR "${ASI_SDK_ROOT}/lib/armv8")
  elseif(CMAKE_SYSTEM_PROCESSOR MATCHES "armv7")
    set(ASI_LIB_DIR "${ASI_SDK_ROOT}/lib/armv7")
  elseif(CMAKE_SYSTEM_PROCESSOR MATCHES "armv6")
    set(ASI_LIB_DIR "${ASI_SDK_ROOT}/lib/armv6")
  else()
    message(FATAL_ERROR "Unsupported Linux architecture: ${CMAKE_SYSTEM_PROCESSOR}")
  endif()
  set(ASI_LIB_FILE "${ASI_LIB_DIR}/libASICamera2.so")
  set(ASI_LIB_STATIC FALSE)
else()
  message(FATAL_ERROR "Unsupported platform")
endif()

if(NOT EXISTS "${ASI_LIB_FILE}")
  message(FATAL_ERROR "ASI library not found: ${ASI_LIB_FILE}")
endif()
message(STATUS "ASI library: ${ASI_LIB_FILE}")

add_library(asi_sdk INTERFACE)
target_include_directories(asi_sdk INTERFACE "${ASI_INCLUDE_DIR}")
target_link_libraries(asi_sdk INTERFACE "${ASI_LIB_FILE}")
if(APPLE)
  target_compile_definitions(asi_sdk INTERFACE _MAC)
elseif(UNIX)
  target_compile_definitions(asi_sdk INTERFACE _LIN GLIBC_20)
endif()

# -----------------------------------------------------------------------------
# libusb-1.0 (required by the ASI driver)
# -----------------------------------------------------------------------------
find_package(PkgConfig REQUIRED)
pkg_check_modules(LIBUSB REQUIRED IMPORTED_TARGET libusb-1.0)
target_link_libraries(asi_sdk INTERFACE PkgConfig::LIBUSB)

# -----------------------------------------------------------------------------
# Platform-specific frameworks/libs the static ASI lib pulls in
# -----------------------------------------------------------------------------
if(APPLE)
  find_library(IOKIT_FRAMEWORK IOKit REQUIRED)
  find_library(COREFOUNDATION_FRAMEWORK CoreFoundation REQUIRED)
  find_library(SECURITY_FRAMEWORK Security REQUIRED)
  find_library(OBJC_LIB objc REQUIRED)
  target_link_libraries(asi_sdk INTERFACE
    ${IOKIT_FRAMEWORK} ${COREFOUNDATION_FRAMEWORK} ${SECURITY_FRAMEWORK} ${OBJC_LIB})
elseif(UNIX)
  find_package(Threads REQUIRED)
  target_link_libraries(asi_sdk INTERFACE Threads::Threads ${CMAKE_DL_LIBS} rt)
endif()

# -----------------------------------------------------------------------------
# asi_camd: headless camera process used by the Python scan coordinator
# -----------------------------------------------------------------------------
add_executable(asi_camd src/asi_camd.cpp src/camera.cpp)
target_include_directories(asi_camd PRIVATE src)
target_link_libraries(asi_camd PRIVATE asi_sdk)
target_compile_options(asi_camd PRIVATE -Wall -Wextra -Wpedantic -Wno-unused-parameter)
if(NOT ASI_LIB_STATIC)
  set_target_properties(asi_camd PROPERTIES BUILD_RPATH "${ASI_LIB_DIR}")
endif()
