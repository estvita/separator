# WhatsApp calls

Calls of a WhatsApp Cloud number (type `cloud`) are set up on the number's page, the "Calls" tab. **Call destination** decides who answers:

| Destination | Where calls ring | What it needs |
| --- | --- | --- |
| Bitrix24 | telephony of the chosen portal, as a SIP line | SIP server; the Bitrix24 app with the `telephony` permission |
| SIP extension | any SIP client: the page shows the server, login and password | SIP server |
| SIP server | your own PBX, called by Meta directly | [SIP trunk](waba.md#whatsapp-cloud-api-sip-trunk-activation-receiving-calls-on-a-telephony-server-eg-asterisk) |
| amoCRM | the widget in the chosen [amoCRM or Kommo](amo.md) account, and the softphone | WebSocket |
| Twenty | the softphone of every connected member of the chosen [Twenty](twenty.md) workspace | WebSocket |

A number has one destination at a time. Saving changes the calling settings of the number in Meta. Numbers of the WhatsApp Business App (type `app`) take calls only in the app.

## Browser softphone

The page `/waba/phone/` answers and places calls for the destinations amoCRM and Twenty. The browser connects to WhatsApp over WebRTC, without SIP.

+ Calls ring only while the page or the widget is open. The first operator to answer takes the call.
+ The browser asks for the microphone.
+ An outgoing call needs the client's permission in WhatsApp. To ask for it, send an [interactive message](waba.md#interactive-messages) of the type "Call permission request".
+ With "Record answered calls" the recording goes to the CRM. Separator keeps recordings for about 2 days.

On the server:

+ run the ASGI app and proxy `/ws/` to it, as [for AsterX](asterx.md); the softphone uses `/ws/waba/phone/`;
+ install `ffmpeg`: it processes the recordings.

## SIP server

The destinations Bitrix24 and SIP extension work through a SIP server of yours that takes calls from Meta. Add it in the admin panel → **Voip → Servers** and choose it in **Sip server** of the WABA app. Extensions are created automatically, by one of two ways:

+ `VOIP_SERVER_OPENSIPS=False`: FreePBX through its GraphQL API. **Client id** and **Client secret** are those of a Machine-to-Machine application with the scopes `gql:framework gql:core`.
+ `VOIP_SERVER_OPENSIPS=True` (default): Separator posts `domain`, `meta_phone` and `password` as JSON to `https://<domain>/cp/connector.php` and expects `internal_number` and `password` in the answer.

**Hide pbx** in the site profile removes the destination "SIP server" from the page for everyone but superusers.
