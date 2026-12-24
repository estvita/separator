from django import template

from separator.users import messenger_login

register = template.Library()


@register.simple_tag(takes_context=True)
def messenger_channels(context):
    """{"telegram": bool, "whatsapp": bool, "any": bool}: the ways the site of the request signs in with a messenger
    code."""
    request = context.get("request")
    found = {channel: bool(value) for channel, value in messenger_login.channels(request).items()} if request else \
        dict.fromkeys(messenger_login.CHANNELS, False)
    found["any"] = any(found.values())
    return found
