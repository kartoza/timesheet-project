from django import template
from django.utils.html import json_script

from core.sentry import get_frontend_config

register = template.Library()


@register.simple_tag
def sentry_config():
    """Expose the browser Sentry options to dashboard/src/instrument.ts."""
    config = get_frontend_config()
    return json_script(config, 'sentry-config') if config else ''
