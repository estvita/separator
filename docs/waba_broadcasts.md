# WhatsApp broadcasts

The page `/waba/broadcast/` sends an approved template to a list of recipients from one of the user's WABA numbers.

1. Choose the sender number and the template. The templates of a number are updated with "Refresh templates" on its page; "Add New" opens the form of a [new template](waba.md#creating-and-editing-templates).
2. Fill in the template variables; a media header takes an uploaded file.
3. Enter the recipients, one per line, or attach a CSV file.
4. Optionally set the time to send.

A broadcast that has not started can be cancelled. The page of a broadcast shows the status of every recipient and Meta's error.

## Recipients from a CSV file

A CSV file gives each recipient their own values. "Download the CSV template" makes a file with the columns of the chosen template:

| Column | Value |
| --- | --- |
| `phone` | number in international format, 10–15 digits |
| `name`, `1` | body variable, by its name or number |
| `header_name`, `header_1` | variable of a text header |
| `button_1` | URL suffix of a dynamic button, by the button's number |

+ Separator `;`, `,` or tab; encoding UTF-8 or Windows-1251; up to 5 MB.
+ Rows with a wrong or repeated number or an empty value are skipped, and the page shows why.
+ Format the phone column as text: Excel turns long numbers into `7.70112E+10`, and such rows are skipped.

## Monthly limit

A number with a paid period in its knot (**Knot → Date end**) has no limit. After the period ends, broadcasts are free within a limit per calendar month:

+ **Broadcast limit** of the knot; `0` means no limit;
+ when it is empty, **Broadcast limit** of the site profile (admin panel → **Users → Site profiles**), `0` by default.

Delivery is not tracked for these free broadcasts.

## Server

+ Broadcasts go through the Celery queue `waba_bulk`, so they do not delay other messages.
+ Scheduled broadcasts need Celery beat.
+ AI agents send broadcasts with the same rules: [MCP server](mcp.md).
