#ifndef REGMAP_H
#define REGMAP_H

#define REGMAP_MAGIC 0x5AU

/* Bitfields + packed struct: path-canonicalization tests locate these via
 * absolute-path globs even though libclang reports this header's path
 * relative to the entry directory (it is found via the relative -Iinclude). */
struct regmap_cfg {
    unsigned int enable : 1;
    unsigned int mode : 3;
    unsigned int freq;
};

struct __attribute__((packed)) regmap_frame {
    unsigned char cmd;
    unsigned int addr;
};

int regmap_apply(struct regmap_cfg *cfg);

#endif /* REGMAP_H */
