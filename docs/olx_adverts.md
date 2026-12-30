# OLX adverts

Besides [messages](olx.md), Separator manages the adverts of a connected OLX account. The page `/olx/<account>/adverts/` opens from the list of accounts at `/olx/`.

+ "Sync adverts" loads the adverts from OLX.
+ Adverts can be published, edited, copied, activated and deleted.
+ **Push up** raises an advert every N days at the set time. OLX charges its price for each push-up. A failed one is tried again at the next date.

Push-ups stop when the paid period of the account ends.

The task `separator.olx.tasks.process_olx_pushups` sends the push-ups: [Periodic tasks](periodic_tasks.md).
