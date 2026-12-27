from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied


def is_active_business_admin(user):
    """ログイン中で、利用停止されていない業務管理者かどうか。"""

    return user.is_authenticated and user.is_active and user.is_business_admin


def business_admin_required(view_func):
    """業務管理者だけにアクセスを許可する。未ログインならログイン画面へ移動する。"""

    @wraps(view_func)
    @login_required
    def wrapped(request, *args, **kwargs):
        if not is_active_business_admin(request.user):
            raise PermissionDenied("この管理機能を利用する権限がありません")
        return view_func(request, *args, **kwargs)

    return wrapped
