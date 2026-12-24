# Bitrix24 placements

A placement is our page inside Bitrix24: the CRM card widget (`/placement/?service=waba`), the chat widget
(`?service=templates`), the connector settings (`SETTING_CONNECTOR`, `?inst=`) and the deal billing tab
(`/billing/placement/`). A request from a placement holds a gunicorn thread while it waits for Bitrix24 or Meta, so
each one opens with as few external calls as possible and its actions make none.

## Rules

1. **Open once.** Bitrix24 opens a placement with `AUTH_ID`: check it there (`get_app`, and `get_owner` when the page
   needs the local user) and resolve everything security depends on (line and sending number, the deal and its
   client). Nowhere else.
2. **Actions carry the placement token.** The page posts `placement_token` instead of `AUTH_ID`:
   `placement_session.issue(request, kind, app_instance, user, **ctx)` at opening, `placement_session.load(request,
   kind)` in the action. The signature is checked locally; `ctx` cannot be changed by the page. A missing, forged or
   expired token (1 hour, as the Bitrix24 token) raises `PlacementExpired`: answer with its text.
3. **The browser reads what only the interface needs** (for example the client's numbers in the card) through BX24,
   with the operator's rights.
4. **Sends go to Celery.** When the page shows the outcome, queue the task with a key from `knot.jobs.new()`, answer
   `{"ok": true, "job": reverse("placement_job", args=[key])}`; the task calls `knot.jobs.done(key, error)`.
5. **Portal data that does not change is stored**, as `AppInstance.portal_app_id` for links to the application page.

`placement_session.is_action(request)` tells an action (token or `action` in POST) from an opening.

## A new placement

1. Opening: the checks of rule 1, then render the page with `placement_token` in the context.
2. Page: `{{ placement_token|json_script:"placement-token" }}` and `static/js/placement.js` (with `nonce`) for fetch
   actions: `Placement.post(formData)`, `Placement.wait(job_url)`. An HTML form posts a hidden `placement_token` field;
   give it `action="{% url 'process_placement' %}"` when the handler can be the legacy `/app-settings/`.
3. Action: `load(request, kind)` with a new `kind`, then only the database and Celery.
4. Tests: open, then act with the token; the fake HTTP shows no external calls in the action request
   (`CrmWidgetTests.act` in `separator/knot/tests/test_routing_extra.py`).
