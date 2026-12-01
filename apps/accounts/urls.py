from django.urls import path

from . import month_views, views

app_name = "accounts"

urlpatterns = [
    path("onboarding/", views.onboarding, name="onboarding"),
    path("", views.account_list, name="list"),
    path("new/", views.account_create, name="create"),
    path("<int:pk>/edit/", views.account_update, name="update"),
    path("<int:pk>/archive/", views.account_archive, name="archive"),
    path("<int:pk>/reactivate/", views.account_reactivate, name="reactivate"),
    path("reconciliation/", views.reconciliation_review, name="reconciliation"),
    path("<int:pk>/opening-snapshot/", views.opening_snapshot, name="opening_snapshot"),
    path("start-month/", month_views.start_month, name="start_month"),
    path("start-month/dismiss/", month_views.dismiss_fresh_start, name="dismiss_fresh_start"),
    path("balance-checkpoints/", month_views.checkpoint_list, name="checkpoint_list"),
    path("balance-checkpoints/<int:pk>/edit/", month_views.checkpoint_edit, name="checkpoint_edit"),
    path("balance-checkpoints/<int:pk>/remove/", month_views.checkpoint_remove, name="checkpoint_remove"),
    path("transfers/", views.transfer_list, name="transfer_list"),
    path("transfers/new/", views.transfer_create, name="transfer_create"),
    path("transfers/<int:pk>/delete/", views.transfer_delete, name="transfer_delete"),
]
