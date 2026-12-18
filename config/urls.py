from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView

urlpatterns = [
    path("", RedirectView.as_view(url="/api/v1/route/map/?start=New York, NY&finish=Los Angeles, CA")),
    path("api/v1/", include("fuelroute.urls")),
    path("admin/", admin.site.urls),
]
