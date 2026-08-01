/* One of two headers defining `struct hconflict_t` with different shapes.
   Included only by conflict_a.c. Exercises record_layout's AmbiguousType
   recovery: passing this HEADER path as `in_file` (a definition location,
   not a TU) must disambiguate. */
#ifndef HCONFLICT_A_H
#define HCONFLICT_A_H

struct hconflict_t {
    int only_a;
};

#endif /* HCONFLICT_A_H */
