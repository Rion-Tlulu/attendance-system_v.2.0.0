from django.urls import path

from . import views

app_name = "qrcards"

urlpatterns = [
    # C04 QR コード打刻（通常入口）
    path("", views.scan, name="scan"),
    # 共用専用の入口（登録済み共用 PC のみ）
    path("shared/", views.shared_scan, name="shared_scan"),
    path("clock/", views.submit, name="submit"),
    # C05 QR コード打刻結果
    path("result/", views.result, name="result"),
    # 打刻端末の設定（運用担当が発行した設定コードを入力）
    path("device/setup/", views.device_setup, name="device_setup"),
]
