import zlib

from django import template

register = template.Library()

# Number of distinct colors defined for .pill-branch-N in static/css/app.css.
BRANCH_COLOR_COUNT = 8


@register.filter
def get_item(mapping, key):
    """Look up a dict value by a variable key, e.g. {{ my_dict|get_item:key }}."""
    if mapping is None:
        return None
    return mapping.get(key)


@register.filter
def branch_color(name):
    """Deterministically map a branch name to one of the .pill-branch-N CSS classes.

    Uses a CRC32 hash (rather than the builtin hash()) so the color assigned to a
    given branch stays stable across process restarts.
    """
    if not name:
        return ""
    index = zlib.crc32(name.strip().lower().encode("utf-8")) % BRANCH_COLOR_COUNT + 1
    return f"pill-branch-{index}"
