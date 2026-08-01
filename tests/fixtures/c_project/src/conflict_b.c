/* Companion to conflict_a.c — same tag name, different shape. */

#include "hconflict_b.h"

struct conflict_t {
    double y;
    double z;
};

int conflict_b_use(void) {
    struct conflict_t c = {0.0, 0.0};
    return (int)c.y;
}
