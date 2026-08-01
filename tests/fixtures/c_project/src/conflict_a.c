/* Two TUs each defining their own private `struct conflict_t` with different
   shapes — exercises record_layout's AmbiguousType detection (H3 regression). */

#include "hconflict_a.h"

struct conflict_t {
    int x;
};

int conflict_a_use(void) {
    struct conflict_t c = {0};
    return c.x;
}
