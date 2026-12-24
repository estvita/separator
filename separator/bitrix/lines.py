from django.db import transaction

from separator.knot.models import Knot

from .models import AppInstance, Line


def app_instance_for_line(line, service):
    if not line or not line.portal_id:
        raise ValueError("Bitrix line is required")

    return (
        AppInstance.objects.filter(
            portal=line.portal,
            app__connectors__service=service,
        )
        .select_related("app", "portal")
        .distinct()
        .get()
    )


def _connector_for_app_instance(app_instance, service):
    connector = app_instance.app.connectors.filter(service=service).first()
    if not connector:
        raise ValueError(f"{service} connector is not found")
    return connector


def resolve_line_selector(line_selector, knot, portals=None):
    from separator.bitrix import tasks as bitrix_tasks
    from separator.bitrix.utils import line_for

    service = knot.service
    line_selector = str(line_selector or "")
    if not line_selector:
        raise ValueError("Bitrix line is required")

    if line_selector.startswith("create__"):
        instance_id = line_selector.split("__", 1)[1]
        app_instances = AppInstance.objects.select_related("app", "portal")
        if portals is not None:
            app_instances = app_instances.filter(portal__in=portals)
        app_instance = app_instances.filter(id=instance_id).first()
        if not app_instance:
            raise ValueError("Bitrix app installation not found")
        connector = _connector_for_app_instance(app_instance, service)
        line_name = knot.label
        params = {}
        if connector.default_line_params and isinstance(connector.default_line_params, dict):
            params.update(connector.default_line_params)
        params["LINE_NAME"] = line_name
        params["ACTIVE"] = "Y"
        result = bitrix_tasks.call_api(app_instance.id, "imopenlines.config.add", {"PARAMS": params})
        new_line_id = (result or {}).get("result")
        if not new_line_id:
            raise ValueError(f"Bitrix line creation failed: {result}")
        line = line_for(app_instance.portal, new_line_id, connector, name=line_name)
        return line, app_instance, connector

    lines = Line.objects.select_related("portal")
    if portals is not None:
        lines = lines.filter(portal__in=portals)
    open_line = lines.filter(id=line_selector).first()
    if not open_line:
        raise ValueError("Bitrix line not found")
    app_instance = app_instance_for_line(open_line, service)
    connector = _connector_for_app_instance(app_instance, service)
    return line_for(open_line.portal, open_line.line_id, connector), app_instance, connector


def relink(knot, line_selector, request=None, portals=None):
    """portals: CRM accounts the user may link to (their lines and installations only); None: no limit."""
    from separator.bitrix import tasks as bitrix_tasks

    with transaction.atomic():
        knot = Knot.objects.select_for_update().get(id=knot.id)
        old_line = (
            Line.objects.select_related("connector", "portal").filter(id=knot.line_id).first()
            if knot.line_id
            else None
        )
        line, app_instance, connector = resolve_line_selector(line_selector, knot, portals=portals)

        if old_line and old_line.id != line.id:
            from separator.bitrix.utils import deactivate_old_line

            deactivate_old_line(request, old_line, connector, knot.service, app_instance)

        bitrix_tasks.call_api(
            app_instance.id,
            "imconnector.activate",
            {"CONNECTOR": connector.code, "LINE": line.line_id, "ACTIVE": 1},
        )

        knot.attach_line(line)

    bitrix_tasks.messageservice_add.delay(app_instance.id, knot.id)
    return line


def unlink(knot, request=None):
    """Detach the channel's line; the connector is switched off in Bitrix, a Bitrix failure goes to request messages."""
    from separator.bitrix.utils import deactivate_old_line

    with transaction.atomic():
        knot = Knot.objects.select_for_update().get(id=knot.id)
        line = (
            Line.objects.select_related("connector", "portal").filter(id=knot.line_id).first()
            if knot.line_id
            else None
        )
        if not line:
            return None
        deactivate_old_line(request, line, line.connector, knot.service, None)
        knot.line = None
        knot.save(update_fields=["line"])
    return line


def line_status_label(line):
    return f"{line.name} ({line.line_id}, {line.portal.domain})"
