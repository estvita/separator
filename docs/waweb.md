**## Connecting WhatsApp Web to Bitrix24 (grey integration)**

The [Evolution API](https://github.com/EvolutionAPI/evolution-api) is used for the connection.

Celery is required for the integration service.

**### Integration Setup Process**

Install Evolution API following [its documentation](https://doc.evolution-api.com/). In the Evolution API settings, set the global webhook to Separator: `WEBHOOK_GLOBAL_URL=https://<separator-host>/api/waweb/?api-key=<token>`, where `<token>` is the API token of a Separator user.

**#### Settings on the Separator side**
Separator supports working with multiple Evolution API servers.

+ In the Separator admin panel, create a `waweb` connector.
+ Install the [local application in Bitrix](bitrix.md).
+ In the `waweb/server/` section, add the Evolution API server.
  + **Server URL**: the address of the Evolution API server
  + **API Key**: the Evolution API key (`AUTHENTICATION_API_KEY` in the Evolution API settings)
  + **max_connections**: Number of WhatsApp sessions per server (default is 100).

**### Connecting a WhatsApp Number to Bitrix24**
The connection is done from the user interface at /waweb/
+ When you click the "Add number" button, a session is created in Evolution API and a QR code is requested from it
+ Scan the code through the WhatsApp app on your phone
+ After the app connects successfully, click the "return" link under the QR code
+ In the table with the list of connected numbers, select the required Bitrix portal and connect an existing line or create a new one

After connection, a new open line will be created in Bitrix24 with a name corresponding to the connected phone number and an [SMS provider](messageservice.md)

The SMS provider can be disabled in the admin panel by unchecking the Sms service checkbox for the desired number
