# Sites and sign-in

One installation can serve several sites. Each has a row in **Sites** and a profile in the admin panel → **Users → Site profiles**.

| Field | Meaning |
| --- | --- |
| **Owner** | user who owns the site |
| **Telegram manager bot** | sign-in with Telegram and [creating bots](telegram.md#manager-bot) |
| **Whatsapp phone** | WABA number that receives sign-in codes |
| **Broadcast limit** | default [monthly limit](waba_broadcasts.md#monthly-limit) of free broadcasts |
| **Hide pbx** | hide the call destination "SIP server" |
| **Hide language selector** | hide the choice of language |

Sign-up is closed by default: `DJANGO_ACCOUNT_ALLOW_REGISTRATION=True` in `.env` opens it.

## Sign-in with Telegram and WhatsApp

Works when the site profile has a manager bot, a WhatsApp number or both.

1. The page `/accounts/messenger/` shows a code `login_…`, a link and a QR code.
2. The user sends the code to the bot or the number. A new Telegram user also shares their phone number.
3. The messenger answers with a 6-digit code, which the user enters on the site.

The code is valid for 10 minutes and allows five attempts. A new user gets an account without an email or a password.

+ Telegram finds the account by the Telegram user. An existing user links Telegram on the profile page.
+ WhatsApp finds the account by the phone number, only if it is verified.
+ The profile page verifies the phone number in the same way.

## Messages on pages

Admin panel → **Users → Messages**: a text shown on a page of the chosen sites, for example instructions. The code of the message chooses the page:

| Code | Shown |
| --- | --- |
| `bitrix`, `waba`, `waweb`, `olx`, `telegram` | when the pages of this section open |
| `waba_install`, `waweb_install`, `olx_install`, `telegram_install` | when no Bitrix24 app is installed for the channel |
| `waweb_instruction` | WhatsApp Web connection |
| `waba_calling_error` | error when calls are sent to Bitrix24 |
| `asterx_info` | AsterX |
| `user_phone_number` | error about the user's phone number |
