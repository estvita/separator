# Periodic tasks

Celery beat takes the schedule from the database: admin panel → **Periodic tasks**. Separator creates only some of the tasks itself: the check for new OLX messages and scheduled broadcasts. Add the others by hand, for the modules you use.

| Task | What it does | How often |
| --- | --- | --- |
| `separator.bitrix.tasks.upd_refresh_token` | renews the Bitrix24 tokens older than N days; arguments: `[N]` | daily |
| `separator.bitrix.tasks.get_app_info` | checks the access to every Bitrix24 portal | daily |
| `separator.amo.tasks.get_account_info` | keeps the amoCRM tokens alive | daily |
| `separator.olx.tasks.refresh_tokens` | renews the OLX tokens | daily |
| `separator.olx.tasks.process_olx_pushups` | pushes up [OLX adverts](olx_adverts.md) whose time has come | every few minutes |

The times are recommendations. A refresh token that is not renewed expires, and the account has to be connected again.
