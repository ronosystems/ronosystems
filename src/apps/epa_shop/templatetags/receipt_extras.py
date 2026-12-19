from django import template
import re

register = template.Library()

@register.filter
def receipt_number(value):
    if not value:
        return ""
    m = re.search(r'(\d+)$', str(value).strip())
    if m:
        return str(int(m.group(1)))
    return str(value)
