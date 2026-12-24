from django.urls import path

from .views import olx_account_adverts, olx_account_detail, olx_accounts

# Included under olx/ (config/urls.py). The OAuth redirect_uri api/olx/authorization/ is in the API section there.
urlpatterns = [
    path("", olx_accounts, name="olx-accounts"),
    path("<int:account_id>/", olx_account_detail, name="olx-account"),
    path("<int:account_id>/adverts/", olx_account_adverts, name="olx-account-adverts"),
]
