from django.urls import path

from .connect import authorize_connection
from .views import accounts_page

urlpatterns = [
    path("", accounts_page, name="twenty-accounts"),
    path("connect/<str:ticket>/", authorize_connection, name="twenty-connect-authorize"),
]
