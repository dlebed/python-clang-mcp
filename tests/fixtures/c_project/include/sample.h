#ifndef SAMPLE_H
#define SAMPLE_H

#include <stddef.h>
#include <stdint.h>

/* ---------- Macros (for expand_macros tests) ---------- */

#define MAX(a, b) ((a) > (b) ? (a) : (b))
#define STR_INNER(x) #x
#define STR(x) STR_INNER(x)
#define CONCAT(a, b) a##b
#define LOG(level, ...) log_message(level, __VA_ARGS__)

#define DOUBLE(x) ((x) * 2)
#define QUAD(x) DOUBLE(DOUBLE(x))

/* H5 regression — a macro use-site INSIDE a header. expand_macros against
   this header path must resolve to a TU that includes it and report the
   expansion correctly, rather than failing with parse_failed. */
#define DEFAULT_BUFFER_SIZE 64
static const int g_default_doubled = DOUBLE(DEFAULT_BUFFER_SIZE);

/* ---------- Structs (for record_layout / find_bitfields tests) ---------- */

struct example_t {
    uint32_t a;
    uint8_t  b;
    double   c;
};

struct flags_t {
    uint32_t enabled  : 1;
    uint32_t mode     : 3;
    uint32_t reserved : 4;
    uint32_t value    : 24;
};

struct __attribute__((packed)) packed_t {
    uint8_t  tag;
    uint32_t payload;
    uint16_t crc;
};

struct __attribute__((aligned(16))) aligned_t {
    uint32_t value;
};

/* Packed struct with a bitfield not aligned to a host-integer boundary —
   exercises find_bitfields' byte_offset / bit_offset_in_host calculations
   for a regression test. */
struct __attribute__((packed)) packed_bf_t {
    uint8_t  pre[5];
    uint32_t bf : 7;
};

union variant_t {
    uint32_t as_u32;
    uint8_t  as_bytes[4];
    float    as_float;
};

/* Unnamed bitfield between named fields — regression for offset handling:
   `int : 4;` must not be coerced to offset 0 (it lives at bit 32 here) and
   must not corrupt `b`'s offset / padding.
   clang -fdump-record-layouts ground truth (LP64):
     0      | int a
     4:0-3  | int          (unnamed)
     4:4-7  | int b
     sizeof=8, align=4                                                      */
struct unnamed_bf_t {
    int a;
    int    : 4;
    int b  : 4;
};

/* Zero-width bitfield forces the next bitfield to a fresh host unit.
   clang -fdump-record-layouts ground truth (LP64):
     0:0-2  | uint8_t x
     1:-    | uint8_t      (zero-width)
     1:0-1  | uint8_t y
     sizeof=2, align=1                                                      */
struct zero_width_t {
    uint8_t x : 3;
    uint8_t   : 0;
    uint8_t y : 2;
};

/* Flexible array member — its size is unknowable; record_layout must report
   flexible_array=true, size=0 instead of leaking libclang's -2 error code.
   Ground truth: len @ 0, data @ 4, sizeof=4, align=4.                      */
struct flex_t {
    uint32_t len;
    uint8_t  data[];
};

/* Typedef-of-record — record_layout("point_t") must resolve through the
   typedef to struct point_tag. Ground truth: px @ 0, py @ 4, sizeof=8.     */
typedef struct point_tag {
    int px;
    int py;
} point_t;

/* ---------- Enums ---------- */

enum status_e {
    STATUS_OK      = 0,
    STATUS_ERROR   = -1,
    STATUS_TIMEOUT = -2,
    STATUS_BUSY    = -3
};

/* ---------- Function pointer typedef (for callback patterns) ---------- */

typedef int (*event_handler_t)(int event_id, void *user_data);

struct event_dispatcher_t {
    event_handler_t on_event;
    void           *user_data;
};

/* ---------- Function declarations (for find_attributes / find_call_sites) ---------- */

void log_message(int level, const char *fmt, ...);
int  process_buffer(uint8_t *buf, size_t len);

__attribute__((deprecated("use process_buffer_v2 instead")))
int  process_buffer_v1(uint8_t *buf, size_t len);

int  process_buffer_v2(uint8_t *buf, size_t len);

__attribute__((noreturn))
void fatal_error(const char *msg);

#endif /* SAMPLE_H */
