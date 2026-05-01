#include "sample.h"

#include <stdlib.h>
#include <string.h>

int main(void) {
    /* find_call_sites: malloc(0) bug pattern */
    void *bogus = malloc(0);
    (void)bogus;

    /* find_call_sites: a non-zero malloc — should NOT match the malloc(0) pattern */
    uint8_t *buf = malloc(64);
    if (buf == NULL) {
        return 1;
    }

    /* find_call_sites: memcpy(&x, src, sizeof(...)) pattern */
    struct example_t dst;
    struct example_t src = { .a = 1, .b = 2, .c = 3.0 };
    memcpy(&dst, &src, sizeof(src));

    /* expand_macros target: nested macro use-site */
    int doubled = QUAD(buf[0]);
    (void)doubled;

    /* Variadic + concat use-site */
    LOG(0, "%d", CONCAT(STATUS_, OK));

    process_buffer(buf, 64);

    /* H1 regression: string literal containing the word "sizeof" must NOT
       match an `is_sizeof_expr` argument pattern. */
    log_message(0, "uses sizeof internally");

    free(buf);
    return 0;
}
