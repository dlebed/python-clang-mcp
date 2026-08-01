#include <widget.h>

int widget_init(struct widget *w)
{
    w->id = 0;
    w->flags = 0u;
    w->name[0] = '\0';
    return 0;
}
