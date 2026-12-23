"""ログインの絶対期限と、ブラウザー終了時の Cookie 破棄を両立する。"""

from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore as DatabaseSessionStore


class SessionStore(DatabaseSessionStore):
    def get_expire_at_browser_close(self):
        # Django 標準では set_expiry に日時を指定すると永続 Cookie になる。
        return settings.SESSION_EXPIRE_AT_BROWSER_CLOSE or super().get_expire_at_browser_close()

    async def aget_expire_at_browser_close(self):
        return settings.SESSION_EXPIRE_AT_BROWSER_CLOSE or await super().aget_expire_at_browser_close()
