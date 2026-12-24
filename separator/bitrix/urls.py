from django.urls import path

from .views import portals, app_settings, app_install, portal_detail, process_placement, placement_job, bitrix_link

# Included at the root (config/urls.py): app-install/, app-settings/, placement/ and bitrix/link/ are called by
# Bitrix24 and by links given to users, so their paths never change. The REST endpoints api/bitrix/sms/ and
# api/bitrix/bizproc/ are in the API section there.
urlpatterns = [
    path("portals/", portals, name="portals"),
    path("portals/<int:portal_id>/", portal_detail, name="portal_detail"),
    path("app-settings/", app_settings, name="app_settings"),
    path("app-install/", app_install, name="app_install"),
    path("bitrix/link/<slug:token>/", bitrix_link, name="bitrix_link"),
    path("placement/", process_placement, name="process_placement"),
    path("placement/job/<slug:key>/", placement_job, name="placement_job"),
]
