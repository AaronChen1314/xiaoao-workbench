import hashlib
import hmac
import os
import secrets
import time
import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from unittest.mock import patch

with patch.dict(os.environ, {
    "DATABASE_URL": "sqlite:///:memory:",
    "TENCENT_MEETING_ENABLED": "false",
    "MEETING_INLINE_WORKER": "false",
    "BOOTSTRAP_SYSTEM_ADMIN_PASSWORD": secrets.token_urlsafe(24),
}):
    from app import app
    import models
    from qq_assistant import _canonical


class QQMemberInvitationTest(unittest.TestCase):
    def test_template_routes(self):
        import re
        for name in app.jinja_env.list_templates():
            app.jinja_env.get_template(name)
            source = app.jinja_env.loader.get_source(app.jinja_env, name)[0]
            for endpoint in re.findall(r"""url_for\(['"]([^'"]+)""", source):
                self.assertIn(endpoint, app.view_functions, name)

    def test_portable_scope_and_private_reminders(self):
        with app.app_context():
            admin = models.User.query.filter_by(role="system_admin").one()
            member = models.User(username="reminder-member", role="user")
            member.set_password(secrets.token_urlsafe(20))
            models.db.session.add(member)
            models.db.session.commit()
            identities = admin.get_id(), member.get_id()
            member_id = member.id
        with patch.dict(app.config, TESTING=True, XIAOAO_WINDOWS_LOCAL=True, WTF_CSRF_ENABLED=False):
            for index, identity in enumerate(identities):
                client = app.test_client()
                with client.session_transaction() as session:
                    session["_user_id"] = identity
                    session["_fresh"] = True
                for path in ("/", "/account", "/secretary", "/api/secretary/workbench",
                             "/api/secretary/center", "/api/secretary/reminders"):
                    response = client.get(path)
                    self.assertEqual(response.status_code, 200, path)
                    self.assertNotIn("AI 情报", response.get_data(as_text=True))
                for path in ("/admin/workspace", "/admin/members", "/admin/team/meetings",
                             "/admin/meeting-overview", "/admin/meeting-notifications",
                             "/admin/sections/mail/settings", f"/api/members/{member_id}/panel", f"/admin/members/{member_id}/panel",
                             "/admin/modules/mail", "/admin/modules/meetings"):
                    self.assertEqual(client.get(path).status_code, 403 if index else 200, path)
                for path in ("/ai-hub", "/admin/push-center", "/admin/ai-gateway",
                             "/admin/sections/operations/backup", "/admin/meeting-bindings"):
                    self.assertEqual(client.get(path).status_code, 404, path)
                endpoint = "/api/account/notification-email"
                email = f"tester{index}@example.org"
                self.assertEqual(client.post(endpoint, json={"email": email}).status_code, 200)
                self.assertIn(email, client.get(endpoint).get_data(as_text=True))
                self.assertEqual(client.post(endpoint, json={"user_id": 99999, "email": email}).status_code, 403)
                if index:
                    self.assertNotIn("tester0@example.org", client.get(endpoint).get_data(as_text=True))
                    self.assertNotIn("private-memo", client.get("/api/secretary/center").get_data(as_text=True))
                    continue
                data = {"text": "private-memo", "request_id": secrets.token_hex(16)}
                url = "/api/secretary/memos"
                created = client.post(url, json=data)
                self.assertEqual(created.status_code, 201, created.json)
                memo_id = created.json["memo"]["id"]
                self.assertEqual(client.post(url, json=data).json["memo"]["id"], memo_id)
                self.assertEqual(client.post(f"{url}/{memo_id}", json={"status": "done"}).status_code, 200)

    def test_portable_assistant_provider_uses_existing_chat_transport(self):
        with app.app_context():
            admin = models.User.query.filter_by(role="system_admin").one()
            member = models.User(username="model-member", role="user")
            member.set_password("test-only-password")
            models.db.session.add(member)
            models.db.session.commit()
            admin_identity, member_identity = admin.get_id(), member.get_id()

        def sign_in(client, identity):
            with client.session_transaction() as session:
                session["_user_id"] = identity
                session["_fresh"] = True

        client = app.test_client()
        route = "/admin/assistant-hub/provider/llm"
        settings = {"action": "save", "base_url": "https://model.example.com/v1",
                    "model": "chat-test", "api_key": "test-only-model-key"}
        with patch.dict(app.config, XIAOAO_WINDOWS_LOCAL=True, TESTING=True, WTF_CSRF_ENABLED=False):
            sign_in(client, member_identity)
            self.assertEqual(client.post(route, data=settings).status_code, 403)
            sign_in(client, admin_identity)
            self.assertEqual(client.post(route, data={**settings, "base_url": "https://x@y.example"}).status_code, 303)
            with app.app_context():
                self.assertIsNone(models.db.session.get(models.AssistantProviderSettings, "llm"))
            self.assertEqual(client.post(route, data=settings).status_code, 303)
            with app.app_context():
                stored = models.db.session.get(models.AssistantProviderSettings, "llm")
                self.assertNotIn(settings["api_key"], stored.encrypted_api_key)
                self.assertEqual(models.decrypt_secret(stored.encrypted_api_key), settings["api_key"])
            page = client.get("/admin/assistant-hub")
            self.assertEqual(page.status_code, 200)
            self.assertNotIn(settings["api_key"], page.get_data(as_text=True))
            client.post(route, data={**settings, "base_url": "https://changed.example/v1", "api_key": ""})
            with patch("assistant_web.requests.post") as outbound:
                response = outbound.return_value
                response.is_redirect = False
                response.json.return_value = {"choices": [{"message": {"content": "OK"}}]}
                self.assertEqual(client.post(route, data={"action": "test"}).status_code, 303)
                outbound.assert_called_once()
                self.assertEqual(outbound.call_args.args[0], settings["base_url"] + "/chat/completions")
                self.assertEqual(outbound.call_args.kwargs["headers"]["Authorization"], "Bearer " + settings["api_key"])
                self.assertFalse(outbound.call_args.kwargs["allow_redirects"])
            self.assertEqual(client.post(route, data={"action": "reset"}).status_code, 303)
            with app.app_context():
                self.assertIsNone(models.db.session.get(models.AssistantProviderSettings, "llm"))

    def test_mail_extraction_and_revocation_with_pop_transport(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        client = app.test_client()
        with app.app_context():
            admin = models.User.query.filter_by(role="system_admin").one()
            member = models.User(username="mail-member", role="user", parent_admin_id=admin.id)
            member.set_password("test-only-password")
            mailbox = models.EmailConfig(display_name="Mail fixture", email_address="mail-fixture@example.com",
                                        owner_admin_id=admin.id, pop_host="mail.example.com")
            mailbox.set_auth_code("test-only-authorization")
            member.allowed_emails.append(mailbox)
            models.db.session.add(member)
            models.db.session.commit()
            member_id, identity, mailbox_id = member.id, member.get_id(), mailbox.id

        with client.session_transaction() as session:
            session["_user_id"] = identity
            session["_fresh"] = True
        message = EmailMessage()
        message["From"] = "OpenAI <sample@example.com>"
        message["Subject"] = "ChatGPT verification"
        message["Date"] = format_datetime(datetime.now(timezone.utc))
        message.set_content("Verification code: 357286")
        with patch("core.extractor.poplib.POP3_SSL") as connect:
            mailbox_connection = connect.return_value
            mailbox_connection.stat.return_value = (1, 100)
            mailbox_connection.retr.return_value = (b"+OK", message.as_bytes().splitlines(), 100)
            result = client.post("/api/fetch_code", json={"email_id": mailbox_id})
            self.assertEqual(result.status_code, 200, result.json)
            self.assertEqual(result.json["code"], "357286")
            mailbox_connection.pass_.assert_called_once_with("test-only-authorization")
            mailbox_connection.close.assert_called_once_with()
            with app.app_context():
                stored_member = models.db.session.get(models.User, member_id)
                stored_member.allowed_emails.clear()
                models.db.session.commit()
            self.assertEqual(client.post("/api/fetch_code", json={"email_id": mailbox_id}).status_code, 403)
            connect.assert_called_once()

    def test_only_matching_claimant_can_activate_an_invitation(self):
        environment = patch.dict(os.environ, {"OPENCLAW_MEETING_SHARED_SECRET": secrets.token_urlsafe(32)})
        environment.start()
        self.addCleanup(environment.stop)
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, QQ_ASSISTANT_ENABLED=True)
        client = app.test_client()
        with app.app_context():
            admin_session = models.User.query.filter_by(role="system_admin").one().get_id()
            outsider = models.User(username="outsider", role="user")
            outsider.set_password("test-only-password")
            models.db.session.add(outsider)
            models.db.session.commit()
            outsider_session = outsider.get_id()

        def sign_in(user_session):
            with client.session_transaction() as session:
                session["_user_id"] = user_session
                session["_fresh"] = True

        def event(path, sender, body):
            ts = str(int(time.time()))
            account = "default"
            session = "test-private-session"
            signature = hmac.new(
                os.environ["OPENCLAW_MEETING_SHARED_SECRET"].encode(),
                _canonical(ts, account, sender, session, body), hashlib.sha256,
            ).hexdigest()
            return client.post(path, json=body, headers={
                "X-OpenClaw-Account-Id": account,
                "X-OpenClaw-Sender-Id": sender,
                "X-OpenClaw-Session-Key": session,
                "X-OpenClaw-Timestamp": ts,
                "X-OpenClaw-Signature": signature,
            })

        command = {"message": "将QQ账号为12345678的用户，姓名为张三添加至小奥同学"}
        sign_in(outsider_session)
        self.assertEqual(client.post("/api/assistant/chat", json=command).status_code, 403)
        sign_in(admin_session)
        with patch("qq_member_invites._official_share_url", return_value="https://qun.qq.com/test") as share:
            invite = client.post("/api/assistant/chat", json=command)
            self.assertEqual(invite.status_code, 200)
            self.assertEqual(invite.json["invitation_url"], "https://qun.qq.com/test")
            callback = {"event_type": "FRIEND_ADD", "callback_data": share.call_args.args[0]}
        self.assertEqual(client.post("/api/qqbot/events", json=callback).status_code, 401)
        self.assertTrue(event("/api/qqbot/events", "invited-openid", callback).json["accepted"])
        self.assertFalse(event("/api/qqbot/events", "outsider-openid", callback).json["accepted"])

        greeting = {"tool": {"action": "member_greeting"}, "event": {
            "channel": "qqbot", "chat_type": "direct", "source": "before_dispatch",
            "text": "你好", "message_id": "qq-greeting-id",
        }}
        self.assertFalse(event("/api/qqbot/assistant", "outsider-openid", greeting).json["handled"])
        self.assertTrue(event("/api/qqbot/assistant", "invited-openid", greeting).json["handled"])
        self.assertTrue(event("/api/qqbot/assistant", "invited-openid", greeting).json["handled"])
        with app.app_context():
            member = models.User.query.filter_by(username="12345678").one()
            self.assertFalse(member.is_admin)
            self.assertEqual(member.display_name, "张三")
            self.assertEqual(models.QQUserBinding.query.filter_by(user_id=member.id).one().qq_openid, "invited-openid")
        self.assertEqual(client.get("/register").status_code, 404)


if __name__ == "__main__":
    unittest.main()
