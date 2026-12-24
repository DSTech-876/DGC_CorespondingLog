from django import template

register = template.Library()


@register.filter
def get_item(mapping, key):
    """Look up a dict value by a variable key, e.g. {{ my_dict|get_item:key }}."""
    if mapping is None:
        return None
    return mapping.get(key)


@register.filter
def branch_style(name, branch_colors):
    """Render the inline style setting a branch pill's unique hue.

    `branch_colors` is the {branch_name_lower: hue} map built by
    registry.models.get_branch_color_map, computed once per request so every
    branch gets its own distinct, stable color regardless of how many exist.
    """
    if not name or not branch_colors:
        return ""
    hue = branch_colors.get(name.strip().lower())
    if hue is None:
        return ""
    return f"--branch-h: {hue}"
