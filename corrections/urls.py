from django.urls import path
from . import views

app_name = "corrections"

urlpatterns = [
    path("", views.correction_list, name="list"),
    path("<int:pk>/", views.correction_detail, name="detail"),
    # 旧 URL（v1.5.7 以前は /employee/corrections/<pk>/pk）。
    # 保存済みの通知（Notification.target_path）がこの形で移動先を持つため、同じ画面を表示する。
    # リダイレクトにしないのは、通知から開いた画面だけを既読にする判定（notifications/middleware.py）が
    # 通知に保存したパスと実際のパスの一致を確認しているため。
    path("<int:pk>/pk", views.correction_detail, name="detail_legacy"),
    path("<int:pk>/withdraw/", views.correction_withdraw, name="withdraw"),
    path("new/<int:year>/<int:month>/<int:day>/", views.correction_create, name="create"),
]
