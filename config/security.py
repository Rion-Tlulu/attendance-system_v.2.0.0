"""本番用ブラウザーセキュリティヘッダー。"""

from django.utils.cache import add_never_cache_headers
from django.views.debug import SafeExceptionReporterFilter


class PrivateExceptionReporterFilter(SafeExceptionReporterFilter):
    """公開環境の例外レポートに認証情報や業務フォームの値を載せない。"""

    def get_safe_request_meta(self, request):
        # META には CSRF Cookie・転送ヘッダー・プロセスの環境変数も入り得る。
        meta = getattr(request, "META", {})
        return {key: meta[key] for key in ("REQUEST_METHOD", "SERVER_PROTOCOL") if key in meta}

    def get_safe_cookies(self, request):
        # 独自の saved_login も含めて値を伏せる。
        return {name: self.cleansed_substitute for name in getattr(request, "COOKIES", {})}

    def get_post_parameters(self, request):
        return {}

    def get_traceback_frame_variables(self, request, tb_frame):
        # 初期パスワード発行や CSV 作成中のローカル変数も対象。
        return []


class ContentSecurityPolicyMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        # エラー画面も利用者名や通知件数を含み得る。
        if response.status_code >= 400:
            add_never_cache_headers(response)
        response["Content-Security-Policy"] = (
            "default-src 'self'; "
            "base-uri 'self'; form-action 'self'; object-src 'none'; "
            "frame-ancestors 'none'; "
            "script-src 'self'; "
            "style-src 'self' https://fonts.googleapis.com https://cdn.jsdelivr.net; "
            "font-src 'self' https://fonts.gstatic.com https://cdn.jsdelivr.net; "
            "img-src 'self' data:; connect-src 'self'"
        )
        return response
