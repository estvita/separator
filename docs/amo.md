# Connecting amoCRM and Kommo

Separator brings messages of WhatsApp Cloud numbers and OLX accounts into amoCRM chats, and WhatsApp calls into the amoCRM widget. Kommo works the same way.

## Preparing the integration

One integration serves one type of channel: WhatsApp Cloud or OLX.

1. Create an integration in amoCRM.
2. In the Separator admin panel → **amoCRM → Apps** add an app:
   + **Site** – the site that serves the app; empty: every site offers it
   + **Name**, **Code** – the code becomes part of the redirect URL
   + **Client id**, **Client secret** – from the "Keys and scopes" tab of the integration
   + **Widget code** – from the same tab
   + **Service** – WhatsApp Cloud or OLX
   + **Telephony** – check it for WhatsApp calls in the widget
3. In the integration set:
   + redirect URL: `https://example.com/amo/oauth/<code>/`
   + webhook URL (disconnect hook): `https://example.com/api/amo/`
4. Build the widget and upload the archive to the integration:

   ```bash
   python manage.py build_amo_widget <code> --out widget.zip
   ```

### Chats

Messages need a channel of the amoCRM Chats API, which amoCRM support registers. Give them the webhook URL `https://example.com/api/amo/` and put their answer into the app: **Chat channel id**, **Chat channel code**, **Chat secret** and **Chat bot id**. Without the bot ID amoCRM rejects notices and copies of messages sent outside amoCRM.

### Server

+ The Celery worker must take the `amo` queue.
+ Add the daily task `separator.amo.tasks.get_account_info`: it keeps the access tokens alive ([Periodic tasks](periodic_tasks.md)).
+ Calls need WebSocket: [WhatsApp calls](waba_calls.md).

## Connecting an account

+ From the site: the page `/amo/`, choose the application and amoCRM or Kommo, press "Connect".
+ From amoCRM: install the integration and sign in to Separator in its settings window.

Then choose the account for each channel: on the "Messages" tab of the channel page, or in the settings window of the widget. A channel works with one CRM at a time, so disconnect it from Bitrix24 or Twenty first.

The page of the account sets the **Default number**: it sends messages that managers write through an amoCRM source of no number.

## Calls

Choose the destination amoCRM on the [number's page](waba_calls.md) or in the widget. Settings of each number:

+ **Who receives calls** – all operators online, or the responsible user first and everyone else after 5–40 seconds;
+ **Record calls**;
+ **Call from an unknown number** – do nothing, create a contact, or an incoming lead in Unsorted.

Finished calls are written to the amoCRM call log with the recording.

## Diagnostics

Admin panel → **amoCRM → Installations → API request** (superusers only) sends one request to the REST or Chats API with the credentials of an installation and shows the answer.
