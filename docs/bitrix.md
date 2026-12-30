# Connecting the Bitrix24 Portal

Video tutorial (based on previous version) - https://youtu.be/ti99AeGAr4k

## Preparing the application on the separator server

+ In the Sites section, rename example.com to the domain through which separator will be accessed
+ In Bitrix > Connectors section, add a connector with an SVG icon
+ Bitrix > Apps - add an app. Enter the name (waba, waweb, olx) and select a domain, choose the necessary connectors
+ For applications with connectors, add events to the events field one by one in the line

  ```
  ONAPPUNINSTALL
  ONIMCONNECTORMESSAGEADD
  ONIMCONNECTORLINEDELETE
  ONIMCONNECTORSTATUSDELETE
  ```

+ Fill in the "Page url" field with a link to the application settings page. For example (/waweb/, /waba/), this page will open in Bitrix24 when using web interface installation.

## Preparing the application in Bitrix24

+ In Bitrix24, create a server local application (Applications – For Developers – Other – Local Application) in Bitrix24 and fill in the relevant fields (Your handler path and Initial installation path)
+ Required permissions (Permission setup): crm, imopenlines, contact_center, user, messageservice, im, imconnector, disk

![b24 local app](img/b24_local_app.png)

## Installing the application with a web interface

After installation of this type, your application will appear in the left menu, and clicking it will open the page specified in "Page url"

In the local application's settings in Bitrix24, in addition to previous steps:

+ In the "Your handler path" field - https://example.com/app-settings/
+ In the "Initial installation path" field - https://example.com/app-install/
+ Fill in the "Menu item" field
+ Click "Install", then paste the obtained client_id and client_secret into the corresponding fields in the application on the separator server
+ In Bitrix24 local application, click the "Go to application" button, if everything is correct, you will see the page specified in the "Page url" field

## Installing the application without a web interface

+ In the "Your handler path" field -  https://example.com/api/bitrix/
+ In the "Initial installation path" field - https://example.com/api/bitrix/
+ Check the "Uses API only" checkbox
+ Click "Save", then paste the obtained client_id and client_secret into the relevant fields in the application on the separator server
+ After Click "Reinstall" button in b24 local app
+ In Bitrix in the "Contact Center" section, connectors should appear

![alt text](img/olx-connector.png)

## Placements

https://apidocs.bitrix24.com/api-reference/widgets/index.html

Required Scope: placement

An integration for sending template messages to WhatsApp Cloud has now been implemented.

### Setup Widget Handler

+ Go to /bitrix/plasement/ in the Separator admin panel
+ Add a new placement:
  + App: Select the Bitrix24 app for WhatsApp Cloud
  + Name: WABA Template Sender
  + Placement:

    ```
    CRM_LEAD_DETAIL_ACTIVITY
    CRM_CONTACT_DETAIL_ACTIVITY
    CRM_COMPANY_DETAIL_ACTIVITY
    ```

    Add other placement codes if needed.
  + Handler URL: /placement/?service=waba&type=send_template
  + UseBuiltInInterface: true

After installing the Bitrix24 app on your portal, go to the Lead timeline and select "WABA Template Sender" from the menu.

### Add New Widget in Code (Short)

+ Add a handler in separator/bitrix/placements.py (new method or a new `type` branch in `handle()`).
+ Make sure separator/bitrix/views.py routes requests to it in `process_placement`.
+ Add the placement in admin (`/bitrix/plasement/`) so `register_placements()` binds it during install/reinstall.
+ In `Handler URL`, you can use a relative path (for internal handler) or an external `https://...` URL; an external URL opens in the Bitrix24 slider.

## Features

A feature is a REST call that Separator makes on every portal when the app is installed, for example to register a robot. Admin panel → **Bitrix → Features**:

+ **Apps** – the apps that get the feature
+ **Method**, **Payload** – the REST method and its parameters (an object or a list of objects)
+ **Placements** – placement codes, one per line; the call is repeated for each with its `PLACEMENT`
+ **Code** – with a code, each portal gets a grant (**Feature grants**) with an optional end date
+ **Active** – an inactive feature is not registered, and its robot does nothing

Robots need the `bizproc` permission and call `https://example.com/api/bitrix/bizproc/`. The code of the robot is the code of the feature:

| Code | What the robot does |
| --- | --- |
| `separator_auto_finish_chat` | closes the open line chats of the deal or lead |
| `separator_ctwa_tracker` | sends a conversion of a Click to WhatsApp ad to Meta |

Example for the method `bizproc.robot.add`:

```json
{
  "CODE": "separator_auto_finish_chat",
  "HANDLER": "https://example.com/api/bitrix/bizproc/",
  "AUTH_USER_ID": 1,
  "NAME": "Finish the chat"
}
```

`separator_ctwa_tracker` reads these properties of the robot:

+ `ctwa_id` – the ad click; or `client_phone`, the client's number, to find it
+ `event_name` – the Meta event, for example `Purchase`; without it nothing is sent
+ `amount`, `currency` – optional

While its grant is active, Separator writes the click and the ad to the fields `UF_CRM_SEPARATOR_CTWA_ID` and `UF_CRM_SEPARATOR_SOURCE_ID` of the lead and the deal. Create these fields in the CRM.
