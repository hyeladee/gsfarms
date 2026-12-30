from django.urls import path

from . import views

app_name = "farm"

urlpatterns = [
    path("products/", views.ProductListView.as_view(), name="product_list"),
    path("products/new/", views.ProductCreateView.as_view(), name="product_new"),
    path("products/<int:pk>/edit/", views.ProductEditView.as_view(), name="product_edit"),
    path("batches/", views.BatchListView.as_view(), name="batch_list"),
    path("batches/new/", views.BatchCreateView.as_view(), name="batch_new"),
    path("batches/<int:pk>/", views.BatchDetailView.as_view(), name="batch_detail"),
    path("batches/<int:pk>/edit/", views.BatchEditView.as_view(), name="batch_edit"),
    path("batches/<int:pk>/place/", views.PlaceBirdsView.as_view(), name="place_birds"),
    path("placements/<int:pk>/void/", views.PlacementVoidView.as_view(), name="placement_void"),
    path("batches/<int:pk>/status/", views.BatchStatusView.as_view(), name="batch_status"),
    path("batches/<int:pk>/adjust/", views.BatchAdjustView.as_view(), name="batch_adjust"),
    path("batches/<int:pk>/mortality/", views.MortalityRecordView.as_view(), name="mortality_new"),
    path("batches/<int:pk>/quarantine/", views.QuarantineStartView.as_view(), name="quarantine_new"),
    path("quarantine/<int:pk>/release/", views.QuarantineReleaseView.as_view(), name="quarantine_release"),
    path("mortality/<int:pk>/void/", views.MortalityVoidView.as_view(), name="mortality_void"),
]
