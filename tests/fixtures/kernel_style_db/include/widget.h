#ifndef WIDGET_H
#define WIDGET_H

/* Known struct: tests assert its fields resolve completely, which requires
 * the relative -Iinclude flag to resolve against the entry directory. */
struct widget {
    int id;
    char name[16];
    unsigned int flags;
};

int widget_init(struct widget *w);

#endif /* WIDGET_H */
