# Connecting Twenty

[Twenty](https://twenty.com) connects through the app [twenty-app-separator](https://github.com/estvita/twenty-app-separator). It brings the messages of any channel and WhatsApp calls into a Twenty workspace.

## Requirements

+ Separator and Twenty reach each other over HTTPS. Twenty must have a public address: Separator refuses private ones.
+ The published app works with `separator.biz`. For your own Separator build the app with your host in its list of allowed servers and set the server variable `SEPARATOR_URL`; see the repository of the app.

## Connecting

1. Install the app in Twenty.
2. Each member who answers clients adds a connection in the app's settings in Twenty and signs in to Separator. All members of a workspace use the same Separator account.
3. On the page `/twenty/` in Separator choose the connection for each channel:
   + **Messages** – send the channel's messages to Twenty. The channel must not be linked to another CRM.
   + **Calls** – send the calls of a WhatsApp Cloud number to the [softphone](waba_calls.md#browser-softphone) of the workspace.

## What works

+ Messages and files in both directions.
+ WhatsApp templates: Twenty gets the approved templates of the number.
+ Reading a chat in Twenty marks it as read in WhatsApp Cloud and, with the right to read messages, in Telegram Business.
+ Calls: every connected member of the workspace is an operator; Twenty gets the call log and the recording.

Disconnecting in Twenty turns the connection off. Connecting again as the same connection keeps its channels.
