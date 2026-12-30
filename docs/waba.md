# Connecting WhatsApp (WABA)

Works with Login Flow Logic https://developers.facebook.com/docs/facebook-login/guides/advanced/manual-flow/

+ It is recommended to obtain a [Permanent Token](https://developers.facebook.com/docs/whatsapp/business-management-api/get-started), otherwise you will need to regenerate the token every day.  
+ Create an app in the [Developer Portal](https://developers.facebook.com/apps/)  
+ In the app dashboard, enable the products: **Webhooks, WhatsApp**  
+ In the separator admin panel → **WABA → Add App**
  + **Events** - If checked, all incoming events will be saved to the database (for debugging)
  + **Site** – Select site. The website domain must match the domain on which the application will be used. 1 website - 1 application
  + **Client id** – from fb App Settings > Basic  > App ID
  + **Client secret** – from fb App Settings > Basic  > App secret  
  + **Access token** – permanent or temporary token  
  + **Auth flow** – onboarding method used by the `/waba/` page:
    + **Popup** – Embedded Signup v4 through the Facebook JavaScript SDK. The browser receives `waba_id`, `phone_number_id` and `code`; Separator adds only the selected phone number.
    + **Manual** – redirect flow through Facebook OAuth and `/waba/callback/`.
    + **Hosted** – Meta Hosted Embedded Signup URL. The result is processed from the `account_update / PARTNER_ADDED` webhook.
  + **Business app onboarding** – adds Embedded Signup `extras.featureType=whatsapp_business_app_onboarding` for WhatsApp Business App coexistence onboarding.
  + After saving, in the WABA list copy the **Verify token** for the desired account


+ In the Developer Portal → **Webhooks**  
  + **Select product** - Whatsapp Business Account
  + **Callback URL** – `https://example.com/api/waba/` or `https://example.com/api/waba/?app_id=YOUR_APP_ID`
    + The system identifies the App by the domain name (`example.com`) or by the `app_id` parameter if provided.
    + Security is ensured via `X-Hub-Signature-256` using your App Secret.
  + **Verify token** – the verify token from the previous step and click "Verify and save" button
  + **Webhook fields** – check "message_template_components_update", "message_template_status_update", "messages", "account_update"

  ![alt text](img/verify.png)

+ In the separator admin panel → **waba → waba**, add waba object:
  + **App** - select App
  + **Waba id** - paste WABA ID from FB > WhatsApp > Quickstart > API Setup > WhatsApp Business Account ID
  + **Access token** permanent tocken from first step

+ In the separator admin panel → **waba → phones**, add phone numbers:  
  + **Phone** – the phone number  
  + **Phone id** – the id from the Facebook app  WhatsApp > Quickstart > API Setup > Phone number ID
+ Select the previously created WABA object  
+ Select the **App instance** (Bitrix portal) to which the WABA number will be linked  
+ Check the **Sms service** checkbox if you want to register this number as an [SMS provider](messageservice.md)  
+ **File proxy** – if enabled, inbound media files are proxied to Bitrix by URL instead of being saved as temporary files in Separator. If disabled, Separator downloads media and stores a temporary file.
+ If everything is set up correctly, the connector in the Contact Center will turn green, and the line `separator_your_number` will be attached.

## Partner applications

Partner applications are configured in **WABA → Partner apps**.

+ **Owner** – integrator user that owns connected partner WABAs.
+ **App** – WABA App used for onboarding.
+ **Webhook URL** – partner callback URL for proxied webhook subscriptions.
+ **Redirect URL** – URL where Separator redirects the customer after partner onboarding.

Partner onboarding always uses the manual redirect flow, regardless of the App **Auth flow** setting. This keeps the existing partner flow compatible: Separator receives the callback, exchanges the code, links the WABA to `partner_app.owner`, stores `partner_app` on the WABA, and redirects the customer to the partner `redirect_url`.

## WABA Usage Notes

+ The most important rule – the first message per day can only be sent using a pre-approved template.  
  If a line (chat) already exists, you can send a template using the format:  
  `template-hello_world+en_US`, where `hello_world` is the template name, and `en_US` is the template language.  
  You can also send the first daily template message via [SMS](messageservice.md).

### Templates with variable

Now support only number variable type

if you added a template with variables:

```
Hi {{1}},

Your new account has been created successfully. 

Please verify {{2}} to complete your profile.
```

To send this template from SMS or Open Lines to Bitrkis24, you can use the following structure:

```
template-hello_world+en_US+value1|value2
```

where "value1" and "value2" are the text of your variables.

That is, to transfer the first variable, add + to the code and the text of the first variable. Separate the value of each subsequent variable with a pipe |.

### Templates with media

Now support document, image and video

```
template-hello_world+file_link:https://file_link.url
template-hello_world+en_US+file_link:https://file_link.url|value1|value2
```

### Templates with dynamic URL in button

https://developers.facebook.com/documentation/business-messaging/whatsapp/templates/components#properties-4

```
template-hello_world+button_param:test-value
```

### Interactive messages

Interactive messages are managed on `/waba/interactive/`.

Supported types:

+ Reply buttons
+ List
+ CTA URL
+ Call button
+ Call permission request

Each saved interactive message gets a shortcode:

```
interactive+INTERACTIVE_ID
```

If the interactive message has variables, the shortcode includes examples:

```
interactive+INTERACTIVE_ID+name:value|name2:value2
```

Use this shortcode from Bitrix Open Lines or SMS-like message input to send the configured interactive payload.

## Number settings

The page of a number (`/waba/` → the number) has the tabs:

+ **Messages** – the CRM of the number: a Bitrix24 line, [amoCRM](amo.md) or [Twenty](twenty.md), and the settings below
+ **Calls** – [WhatsApp calls](waba_calls.md)
+ **Templates** – "Refresh templates" loads the approved templates from Meta. `python manage.py sync_waba_templates` does it for all accounts. "Add New" and the name of a template open its [form](#creating-and-editing-templates).
+ **CTWA list** – clicks on Click to WhatsApp ads and the conversions sent for them ([Bitrix24 robot](bitrix.md#features))
+ **Status** – the state of the number in Meta

Settings for Bitrix24:

+ **Send SMS through Bitrix open lines** – copy messages sent through the SMS provider to the open line
+ **Hide Meta errors in Bitrix open lines**
+ **Automatically send read receipts to WhatsApp**
+ **Show this number in the Bitrix widget**, **Allow Bitrix portal admins to access this number**

To send one template to many clients, use [broadcasts](waba_broadcasts.md).

### Creating and editing templates

The owner of the WABA account creates and edits templates on the site, without WhatsApp Manager:

1. The page of the number → **Templates** → "Add New", or the same link on the [broadcast](waba_broadcasts.md) page.
2. Fill in the name, language and category, then the header, body, footer and up to 10 buttons. Variables are of one type in the whole template: numbers (`{{1}}`) or names (`{{first_name}}`); the type of a created template cannot be changed. "Add variable" puts one into the text; every variable needs a sample value.
3. A header with an image, video or document needs a sample file of its type: an image is JPEG or PNG up to 5 MB, a video MP4 up to 16 MB, a document PDF up to 25 MB. Separator uploads it to Meta.
4. The preview next to the form shows the message as the client sees it: the chosen file, the sample values in place of the variables, the formatting of WhatsApp (`*bold*`, `_italic_`, `~strikethrough~`), the buttons.
5. The category "Authentication" has its own fields: WhatsApp writes the text of a message with a code itself.
6. "Submit to Meta" sends the template for review. The list shows its status; only an approved template can be sent.

Rules of Meta:

+ The body cannot start or end with a variable; a period, `!` or `?` after it is not a text. N variables need at least 2N+1 other words: 3 words for one variable, 5 for two.
+ The header has no emoji or formatting, the footer no emoji, the buttons neither, and their texts differ.
+ Only an approved, rejected or paused template can be edited; an approved one once a day and 10 times in 30 days.
+ The name and language never change, the category only while the template is not approved.
+ "Delete" removes the template in one language. The name of a deleted approved template cannot be used for 30 days.

AI agents do the same through the [MCP server](mcp.md).

### Voice transcription

Voice messages reach the CRM with a transcript when the WABA app has an **Openai api key** and the number has **Tokens** left (both in the admin panel). Each transcript spends tokens. The model is chosen on the page of the number. The server needs `ffmpeg`; `OPENAI_API_BASE_URL` in `.env` replaces the address of the API.

### Default template

When a message cannot be sent, for example outside the 24-hour window, Separator can send its text inside a template:

1. On the "Templates" tab choose the default template. Its body must have a variable for the text.
2. In the admin panel → **WABA → Errors** check **Fallback** for the Meta error codes that should cause it. Separator adds the errors it meets to this list.

## WhatsApp Cloud API SIP Trunk Activation (receiving calls on a telephony server, e.g. Asterisk)

https://developers.facebook.com/docs/whatsapp/cloud-api/calling  

+ After connecting the number, go to the settings (in the admin panel or user interface) and set both **"Calling"** and **"SIP"** to *Enabled*.  
+ Specify the address (e.g. `example.com`) of your server (TLS transport must be configured).  
+ TLS port: default is **5061**.  
+ Save the settings. If an error occurs during activation of incoming calls from Meta’s server, the error code will be displayed in the **Error** field.  
  Error codes explained here: https://developers.facebook.com/docs/whatsapp/cloud-api/calling/troubleshooting/  
