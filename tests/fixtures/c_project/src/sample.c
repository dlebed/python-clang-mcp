#include "sample.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* File-scope statics (for ast_query tests). */
static int s_initialized = 0;
static const char *s_default_label = "sample";

void log_message(int level, const char *fmt, ...) {
    (void)level;
    (void)fmt;
    /* stub */
}

int process_buffer(uint8_t *buf, size_t len) {
    static int call_count = 0; /* function-static for ast_query */
    call_count += 1;

    if (buf == NULL || len == 0) {
        return STATUS_ERROR;
    }

    uint8_t *scratch = malloc(len);
    if (scratch == NULL) {
        return STATUS_ERROR;
    }
    memcpy(scratch, buf, len);

    free(scratch);
    s_initialized = 1;
    return STATUS_OK;
}

int process_buffer_v1(uint8_t *buf, size_t len) {
    return process_buffer(buf, len);
}

int process_buffer_v2(uint8_t *buf, size_t len) {
    return process_buffer(buf, len);
}

void fatal_error(const char *msg) {
    fprintf(stderr, "fatal: %s\n", msg);
    exit(1);
}
