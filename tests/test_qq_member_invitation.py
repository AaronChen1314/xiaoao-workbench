import hashlib
import hmac
import os
import secrets
import time
import unittest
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
