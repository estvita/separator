from django import template

from separator.amo.numbers import chat_installations

register = template.Library()


@register.inclusion_tag("knot/crm_amo.html", takes_context=True)
def amo_crm_tab(context, knot):
    """amoCRM tab of a channel page: where the channel's messages go."""
    request = context["request"]
    return {
        "knot": knot,
        "accounts": chat_installations(request.user, knot.service) if knot.service else [],
        "current_id": knot.amo_source.installation_id if knot.amo_source_id else None,
        "next": request.get_full_path(),
        "csrf_token": context.get("csrf_token"),
    }
