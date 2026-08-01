#include <regmap.h>

int regmap_apply(struct regmap_cfg *cfg)
{
    cfg->enable = 1u;
    cfg->mode = REGMAP_MAGIC & 0x7u;
    cfg->freq = 0u;
    return 0;
}
