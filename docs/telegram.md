# Connecting Telegram bots

A Telegram bot is a channel: private messages to the bot go to the linked CRM, replies from the CRM go back to the client. Groups are ignored.

## Preparing the server

+ The site must be reachable over HTTPS: Telegram sends updates to `https://example.com/api/telegram/`. Separator registers this webhook itself.
+ The Celery worker must take the `telegram` queue ([example](https://github.com/estvita/separator/blob/main/docs/example/celery_worker.service)).
+ For Bitrix24: in the admin panel create a connector with the service **Telegram** and add it to the Bitrix24 app ([Connecting the Bitrix24 portal](bitrix.md)).
+ `TELEGRAM_API_URL` in `.env` replaces `https://api.telegram.org`, for example with your own Bot API server.

## Connecting a bot

On the page `/telegram/`:

+ **With a token**: create a bot in [@BotFather](https://t.me/BotFather) and paste its token.
+ **Without a token**: press "Create bot in Telegram". The button appears when the site has a manager bot (see below).

Then open the bot and link it to a CRM. "Disconnect bot" removes the webhook, "Re-register webhook" sets it again and rereads the bot's profile.

## Manager bot

A manager bot creates bots for users ([Managed Bots](https://core.telegram.org/bots/features#managed-bots)) and [signs them in to the site](sign_in.md).

1. Admin panel → **Telegram → Manager bots**: add the bot with its token. Saving checks the token and sets the webhook.
2. Admin panel → **Users → Site profiles**: choose it in **Telegram manager bot**. One manager bot may serve several sites.

## Telegram Business

A bot can answer the clients of a Telegram Business account on behalf of its owner.

1. In @BotFather turn on Secretary Mode for the bot (Mode Settings → Secretary Mode), then press "Re-register webhook" in Separator.
2. In Telegram: Settings → Telegram Business → Chatbots, add the bot and allow it to reply to messages.

+ A reply is possible within 24 hours after the client's last message.
+ Messages the owner sends from Telegram are copied to the CRM.
+ With the right to read messages, a reply from the CRM marks the client's message as read.
+ A client who wrote both to the bot and to the Business account has one chat in the CRM; the reply goes where the client wrote last.

## Limits

+ Files larger than 20 MB cannot be received from Telegram: the CRM gets a notice with the file name.
+ A long text is sent in parts of 4096 characters.
