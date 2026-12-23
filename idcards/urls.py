from django.urls import path

from . import views

app_name = "idcards"

urlpatterns = [
    # E04：本人のデジタル社員証
    path("employee/id-card/", views.card, name="card"),
    path("employee/id-card/qr/", views.card_qr, name="qr"),
    path("employee/id-card/stop/", views.card_stop, name="stop"),
    # C04：QR 打刻（未ログイン専用）
    path("qr/", views.reception, name="reception"),
    path("qr/start/", views.reception_start, name="start"),
    path("qr/<str:action>/", views.reception_action, name="action"),
]
