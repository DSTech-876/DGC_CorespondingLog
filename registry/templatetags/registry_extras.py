from django import template

register = template.Library()


@register.filter
def get_item(mapping, key):
    """Look up a dict value by a variable key, e.g. {{ my_dict|get_item:key }}."""
    if mapping is None:
        return None
    return mapping.get(key)
