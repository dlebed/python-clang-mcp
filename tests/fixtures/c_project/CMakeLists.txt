cmake_minimum_required(VERSION 3.16)
project(clang_mcp_c_fixture C)

set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

include_directories(include)

add_library(sample STATIC src/sample.c src/conflict_a.c src/conflict_b.c)
add_executable(sample_app src/main.c)
target_link_libraries(sample_app PRIVATE sample)

# Disable fortify-source so memcpy / strcpy stay as their plain names in the AST.
# Without this macOS rewrites them to __builtin_*_chk variants, which makes
# call-site analysis tests platform-dependent.
target_compile_definitions(sample PRIVATE _FORTIFY_SOURCE=0)
target_compile_definitions(sample_app PRIVATE _FORTIFY_SOURCE=0)
