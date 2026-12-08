import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from app import auth, main


class AccountPermissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        auth._sessions.clear()
        auth.init(Path(self.temp_dir.name) / "accounts.json")
        auth._save_accounts([])
        for name in ("admin", "alice", "bob"):
            auth.add_account(name, "password1234")
        self.tokens = {n: auth.create_session(n) for n in ("admin", "alice")}
        auth._failed_logins.clear()

    def tearDown(self):
        auth._sessions.clear()
        self.temp_dir.cleanup()

    async def test_diagnostics_admin_only(self):
        with self.assertRaises(HTTPException) as ctx:
            await main.get_diagnostics(pb_session=self.tokens["alice"])
        self.assertEqual(ctx.exception.status_code, 403)
        info = await main.get_diagnostics(pb_session=self.tokens["admin"])
        self.assertIn("history", info)

    async def test_user_cannot_change_others_password(self):
        req = main.ChangePasswordRequest(new_password="newpassword1", current_password="password1234")
        with self.assertRaises(HTTPException) as ctx:
            await main.change_password("bob", req, self.tokens["alice"])
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_user_can_change_own_password(self):
        req = main.ChangePasswordRequest(new_password="newpassword1", current_password="password1234")
        await main.change_password("alice", req, self.tokens["alice"])

    async def test_admin_can_change_anyone(self):
        req = main.ChangePasswordRequest(new_password="newpassword1", current_password="password1234")
        await main.change_password("bob", req, self.tokens["admin"])

    async def test_non_admin_cannot_delete(self):
        with self.assertRaises(HTTPException) as ctx:
            await main.delete_account("bob", self.tokens["alice"])
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_admin_cannot_be_deleted(self):
        with self.assertRaises(HTTPException) as ctx:
            await main.delete_account("admin", self.tokens["admin"])
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_admin_can_delete_others(self):
        await main.delete_account("bob", self.tokens["admin"])

    async def test_non_admin_cannot_reset_system(self):
        with self.assertRaises(HTTPException) as ctx:
            await main.reset_system(main.PasswordConfirmRequest(password="password1234"), pb_session=self.tokens["alice"])
        self.assertEqual(ctx.exception.status_code, 403)


    async def test_non_admin_cannot_add_account(self):
        req = main.AddAccountRequest(username="mallory", password="password1234")
        with self.assertRaises(HTTPException) as ctx:
            await main.add_account(req, self.tokens["alice"])
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertNotIn("mallory", auth.get_accounts())
        await main.add_account(req, self.tokens["admin"])
        self.assertIn("mallory", auth.get_accounts())

    async def test_change_password_requires_operators_current_password(self):
        wrong = main.ChangePasswordRequest(new_password="newpassword1", current_password="not-my-password")
        with self.assertRaises(HTTPException) as ctx:
            await main.change_password("alice", wrong, self.tokens["alice"])
        self.assertEqual(ctx.exception.status_code, 403)
        # admin 重設別人的密碼時，要輸入的是 admin 自己的密碼
        with self.assertRaises(HTTPException):
            await main.change_password("bob", wrong, self.tokens["admin"])
        self.assertTrue(auth.verify_credentials("alice", "password1234"))

    async def test_non_admin_cannot_change_external_credentials(self):
        for call in (
            main.save_ngrok_token(main.NgrokTokenRequest(auth_token="x"), self.tokens["alice"]),
            main.save_ngrok_domain(main.NgrokDomainRequest(domain=""), self.tokens["alice"]),
            main.save_line_config(main.LineConfigRequest(channel_secret="a", channel_access_token="b"), self.tokens["alice"]),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await call
            self.assertEqual(ctx.exception.status_code, 403)

    async def test_reset_and_clear_require_password(self):
        for call in (
            main.reset_system(None, pb_session=self.tokens["admin"]),
            main.reset_system(main.PasswordConfirmRequest(password="wrong-password"), pb_session=self.tokens["admin"]),
            main.clear_incoming(None, pb_session=self.tokens["alice"]),
            main.clear_incoming(main.PasswordConfirmRequest(password="wrong-password"), pb_session=self.tokens["alice"]),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await call
            self.assertIn(ctx.exception.status_code, (400, 403))


if __name__ == "__main__":
    unittest.main()
