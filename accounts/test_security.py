"""パスワード変更と競合した利用停止・権限変更を取り消さないことを確認する。"""

import secrets
from datetime import timedelta
from unittest.mock import patch

from axes.models import AccessAttempt
from django.contrib.auth import SESSION_KEY
from django.contrib.sessions.models import Session
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Employee
from .views import EmployeePasswordChangeView


class PasswordSecurityTests(TestCase):
    def setUp(self):
        self.old = secrets.token_hex(8)
        self.new = "Ab!" + secrets.token_hex(6)
        self.employee = Employee.objects.create_user("70101", self.old)
        self.url = reverse("accounts:password_change")
        self.client.force_login(self.employee)

    def change(self, password):
        return self.client.post(self.url, {
            "old_password": self.old, "new_password1": password, "new_password2": password,
        })

    def test_session_write_does_not_extend_eight_hour_deadline(self):
        start = timezone.now()
        with patch("django.utils.timezone.now", return_value=start):
            self.client.force_login(self.employee)
        deadline = start + timedelta(hours=8)
        with patch("django.utils.timezone.now", return_value=deadline - timedelta(seconds=1)):
            session = self.client.session
            session["a01_back_query"] = "page=2"
            session.save()
            self.assertEqual(Session.objects.get(pk=session.session_key).expire_date, deadline)
            self.assertEqual(self.client.get(reverse("attendance:home")).status_code, 200)

        with patch("django.utils.timezone.now", return_value=deadline):
            response = self.change(self.new)
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.url.startswith(reverse("accounts:login")))
            self.assertNotIn(SESSION_KEY, self.client.session)
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.check_password(self.old))

    def test_password_change_keeps_deadline_and_browser_session_cookie(self):
        deadline = self.client.session.get_expiry_date()
        response = self.change(self.new)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session.get_expiry_date(), deadline)
        cookie = response.cookies["sessionid"]
        self.assertEqual(cookie["max-age"], "")
        self.assertEqual(cookie["expires"], "")
        self.assertTrue(cookie["httponly"])

    def test_initial_password_cannot_be_reused(self):
        self.employee.must_change_password = True
        self.employee.save(update_fields=["must_change_password"])
        response = self.change(self.old)
        self.assertContains(response, "現在と異なるパスワード")
        self.employee.refresh_from_db()
        self.assertTrue(self.employee.must_change_password)
        self.assertTrue(self.employee.check_password(self.old))

    def change_after_update(self, **changes):
        # パスワード検証からトランザクション開始までの間に別操作が確定した状態を作る。
        original = EmployeePasswordChangeView._save_password

        def update_first(view, form):
            Employee.objects.filter(pk=self.employee.pk).update(**changes)
            return original(view, form)

        with patch.object(EmployeePasswordChangeView, "_save_password", update_first):
            return self.change(self.new)

    def test_concurrent_stop_remains_in_effect(self):
        response = self.change_after_update(is_active=False)
        self.assertRedirects(response, reverse("accounts:login"), fetch_redirect_response=False)
        self.employee.refresh_from_db()
        self.assertFalse(self.employee.is_active)
        self.assertTrue(self.employee.check_password(self.old))
        self.assertNotIn(SESSION_KEY, self.client.session)

    def test_concurrent_revocation_cannot_be_undone(self):
        Employee.objects.filter(pk=self.employee.pk).update(is_business_admin=True)
        response = self.change_after_update(is_business_admin=False)
        self.assertRedirects(response, reverse("accounts:login"), fetch_redirect_response=False)
        self.employee.refresh_from_db()
        self.assertFalse(self.employee.is_business_admin)
        self.assertTrue(self.employee.check_password(self.old))

    def test_change_preserves_profile_and_only_current_session(self):
        other = Client()
        other.force_login(self.employee)
        self.assertEqual(self.change_after_update(first_name="変更済").status_code, 302)
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.first_name, "変更済")
        self.assertTrue(self.employee.check_password(self.new))
        self.assertFalse(self.employee.check_password(self.old))
        home = reverse("attendance:home")
        self.assertEqual(self.client.get(home).status_code, 200)
        self.assertEqual(other.get(home).status_code, 302)

    def test_failed_login_masks_form_token_and_destination(self):
        client = Client(enforce_csrf_checks=True)
        url = reverse("accounts:login")
        client.get(url)
        token = client.cookies["csrftoken"].value
        destination = "/employee/?q=" + secrets.token_hex(6)
        client.post(url, {
            "username": self.employee.employee_number, "password": self.new,
            "csrfmiddlewaretoken": token, "next": destination,
        })
        attempt = AccessAttempt.objects.get()
        for value in (token, destination, self.new, self.employee.employee_number):
            self.assertFalse(value in attempt.post_data)
