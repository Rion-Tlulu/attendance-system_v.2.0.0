"""認証・業務データを含む応答のキャッシュ禁止（要件定義書 11章・T01）。

アプリ内の全URL（Django admin を除く）を自動で列挙し、業務管理者でログインした状態で
GET したとき、画面が表示される（200）応答には必ず Cache-Control: no-store が付くことを確認する。
ブラウザーの戻る操作や共有端末のキャッシュから、ログアウト後に保護データが見えないようにするため。

新しい画面を追加して @never_cache を付け忘れた場合に、このテストで検出できる。
"""

import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import URLPattern, URLResolver, get_resolver, reverse


def _iter_named_patterns(patterns, namespace=None):
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            current = pattern.namespace or namespace
            if current == "admin":
                # Django admin は技術運用専用（11章）で、Django 自身がキャッシュ制御する。
                continue
            yield from _iter_named_patterns(pattern.url_patterns, current)
        elif isinstance(pattern, URLPattern) and pattern.name:
            yield namespace, pattern


def _dummy_kwargs(pattern):
    kwargs = {}
    for key, converter in pattern.pattern.converters.items():
        converter_name = type(converter).__name__
        if key == "year":
            kwargs[key] = 2026
        elif key == "month":
            kwargs[key] = 10
        elif key == "day":
            kwargs[key] = 1
        elif converter_name == "UUIDConverter":
            kwargs[key] = uuid.UUID("00000000-0000-4000-8000-000000000000")
        elif converter_name == "IntConverter":
            kwargs[key] = 1
        else:
            kwargs[key] = "daily"
    return kwargs


@override_settings(AXES_ENABLED=False)
class CacheControlTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_user(
            employee_number="96101", password="Cache_2026!x",
            first_name="管理", last_name="確認", is_business_admin=True,
        )

    def test_every_rendered_page_has_no_store(self):
        self.client.force_login(self.admin)
        checked = 0
        for namespace, pattern in _iter_named_patterns(get_resolver().url_patterns):
            name = f"{namespace}:{pattern.name}" if namespace else pattern.name
            url = reverse(name, kwargs=_dummy_kwargs(pattern))
            with self.subTest(name=name):
                response = self.client.get(url)
                if response.status_code != 200:
                    continue
                checked += 1
                self.assertIn(
                    "no-store", response.get("Cache-Control", ""),
                    f"{name}（{url}）の応答に Cache-Control: no-store がありません",
                )
        # 列挙に失敗して何も確認せずに合格しないようにする。
        self.assertGreaterEqual(checked, 10)
