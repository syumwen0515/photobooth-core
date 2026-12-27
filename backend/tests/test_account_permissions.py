import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from app import auth, mfa_tickets, schemas, step_up
from app.routes import accounts as accounts_routes, incoming as incoming_routes, line as line_routes, ngrok as ngrok_routes, reset as reset_routes, system as system_routes
from mfa_helpers import confirmation, next_code, operator_session


class AccountPermissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        auth._sessions.clear()
        auth.init(Path(self.temp_dir.name) / "accounts.json")
        auth._save_accounts([])
        for name in ("admin", "alice", "bob"):
            auth.add_account(name, "password1234")
        self.tokens = {n: operator_session(n) for n in ("admin", "alice")}
        auth._failed_logins.clear()

    def tearDown(self):
        auth._sessions.clear()
        self.temp_dir.cleanup()

    def _accounts_permit(self):
        return step_up.ScopePermit(self.tokens["admin"], step_up.ACCOUNTS)

    async def test_diagnostics_admin_only(self):
        with self.assertRaises(HTTPException) as ctx:
            await system_routes.get_diagnostics(pb_session=self.tokens["alice"])
        self.assertEqual(ctx.exception.status_code, 403)
        info = await system_routes.get_diagnostics(pb_session=self.tokens["admin"])
        self.assertIn("history", info)

    async def test_user_cannot_change_others_password(self):
        req = schemas.ChangePasswordRequest(username="bob", new_password="newpassword1", current_password="password1234")
        with self.assertRaises(HTTPException) as ctx:
            await accounts_routes.change_password(req, self.tokens["alice"])
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_user_can_change_own_password(self):
        req = schemas.ChangePasswordRequest(username="alice", new_password="newpassword1", current_password="password1234")
        await accounts_routes.change_password(req, self.tokens["alice"], confirmation(self.tokens["alice"]))

    async def test_admin_can_change_anyone(self):
        req = schemas.ChangePasswordRequest(username="bob", new_password="newpassword1", current_password="password1234", code=next_code())
        await accounts_routes.change_password(req, self.tokens["admin"], confirmation(self.tokens["admin"]))

    async def test_non_admin_cannot_delete(self):
        with self.assertRaises(HTTPException) as ctx:
            await accounts_routes.delete_account("bob", self.tokens["alice"])
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_admin_cannot_be_deleted(self):
        with self.assertRaises(HTTPException) as ctx:
            await accounts_routes.delete_account("admin", self.tokens["admin"])
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_admin_can_delete_others(self):
        await accounts_routes.delete_account("bob", self.tokens["admin"], self._accounts_permit())

    async def test_non_admin_cannot_reset_system(self):
        with self.assertRaises(HTTPException) as ctx:
            await reset_routes.reset_system(schemas.PasswordConfirmRequest(password="password1234"), pb_session=self.tokens["alice"])
        self.assertEqual(ctx.exception.status_code, 403)


    async def test_non_admin_cannot_add_account(self):
        req = schemas.AddAccountRequest(username="mallory", password="password1234")
        with self.assertRaises(HTTPException) as ctx:
            await accounts_routes.add_account(req, self.tokens["alice"])
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertNotIn("mallory", auth.get_accounts())
        await accounts_routes.add_account(req, self.tokens["admin"], self._accounts_permit())
        self.assertIn("mallory", auth.get_accounts())

    async def test_change_password_requires_operators_current_password(self):
        wrong = schemas.ChangePasswordRequest(username="alice", new_password="newpassword1", current_password="not-my-password")
        with self.assertRaises(mfa_tickets.MfaError) as ctx:
            await accounts_routes.change_password(wrong, self.tokens["alice"], confirmation(self.tokens["alice"]))
        self.assertEqual((ctx.exception.status, ctx.exception.reason), (403, "wrong_password"))
        # admin 重設別人的密碼時，要輸入的是 admin 自己的密碼
        with self.assertRaises(mfa_tickets.MfaError) as ctx:
            await accounts_routes.change_password(
                wrong.model_copy(update={"username": "bob", "code": next_code()}), self.tokens["admin"], confirmation(self.tokens["admin"]))
        self.assertEqual((ctx.exception.status, ctx.exception.reason), (403, "wrong_password"))
        self.assertTrue(auth.verify_credentials("alice", "password1234"))

    async def test_non_admin_cannot_change_external_credentials(self):
        for call in (
            ngrok_routes.save_ngrok_token(schemas.NgrokTokenRequest(auth_token="x"), self.tokens["alice"]),
            ngrok_routes.save_ngrok_domain(schemas.NgrokDomainRequest(domain=""), self.tokens["alice"]),
            line_routes.save_line_config(schemas.LineConfigRequest(channel_secret="a", channel_access_token="b"), self.tokens["alice"]),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await call
            self.assertEqual(ctx.exception.status_code, 403)

    async def test_reset_and_clear_require_password(self):
        for call in (
            reset_routes.reset_system(None, pb_session=self.tokens["admin"], verification=confirmation(self.tokens["admin"])),
            reset_routes.reset_system(schemas.PasswordConfirmRequest(password="wrong-password"), pb_session=self.tokens["admin"], verification=confirmation(self.tokens["admin"])),
            incoming_routes.clear_incoming(None, pb_session=self.tokens["admin"], verification=confirmation(self.tokens["admin"])),
            incoming_routes.clear_incoming(schemas.PasswordConfirmRequest(password="wrong-password"), pb_session=self.tokens["admin"], verification=confirmation(self.tokens["admin"])),
            incoming_routes.delete_selected_incoming(schemas.PhotosDeleteRequest(filenames=["a.jpg"], password="wrong-password"), None, pb_session=self.tokens["alice"], verification=confirmation(self.tokens["alice"])),
        ):
            with self.assertRaises((HTTPException, mfa_tickets.MfaError)) as ctx:
                await call
            refused = ctx.exception
            self.assertIn(refused.status if isinstance(refused, mfa_tickets.MfaError) else refused.status_code, (400, 403))


if __name__ == "__main__":
    unittest.main()
