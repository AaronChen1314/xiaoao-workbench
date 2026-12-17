from __future__ import annotations

import base64
import hashlib
import os
import secrets
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Iterable

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from flask import current_app, has_app_context
from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, inspect, text
from werkzeug.security import check_password_hash, generate_password_hash

SECRET_MASK = "••••••••"
AES256GCM_PREFIX = "aes256gcm:v1:"


def is_secret_mask(value: str | None) -> bool:
    """Return True when the submitted secret is empty or the masked placeholder."""
    return value is None or value == "" or value == SECRET_MASK

try:
    import config
except Exception:  # pragma: no cover
    config = None

SYSTEM_ADMIN_USERNAME = os.environ.get("XIAOAO_ADMIN_USERNAME", "admin")
DEFAULT_AUDIT_LOG_RETENTION_DAYS = 30
DEFAULT_AUDIT_LOG_MAX_ROWS = 100000
AUDIT_PRUNE_LOCK_ID = 739_281_405

db = SQLAlchemy()

user_email_permissions = db.Table(
    "user_email_permissions",
    db.Column("user_id", db.Integer, db.ForeignKey("users.id"), primary_key=True),
    db.Column("email_id", db.Integer, db.ForeignKey("email_configs.id"), primary_key=True),
)


class FormulaDailyUsage(db.Model):
    __tablename__ = "formula_daily_usage"
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    usage_date = db.Column(db.Date, primary_key=True)
    used = db.Column(db.Integer, nullable=False, default=0)
    __table_args__ = (db.CheckConstraint("used >= 0 AND used <= 200", name="ck_formula_daily_usage"),)


class FormulaRecognition(db.Model):
    __tablename__ = "formula_recognitions"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    request_id = db.Column(db.String(64), nullable=False)
    usage_date = db.Column(db.Date, nullable=False)
    payload_hash = db.Column(db.String(64), nullable=False)
    status = db.Column(db.String(16), nullable=False)
    claim_token = db.Column(db.String(36), nullable=False)
    result_json = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (
        db.UniqueConstraint("user_id", "request_id", name="uq_formula_user_request"),
        db.Index("ix_formula_pending", "status", "created_at"),
        db.Index("ix_formula_user_day", "user_id", "usage_date"),
    )


class AccountActivation(db.Model):
    __tablename__ = "account_activations"
    token_hash = db.Column(db.String(64), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class TeamAdminInvite(db.Model):
    __tablename__ = "team_admin_invites"
    id = db.Column(db.String(32), primary_key=True)
    username = db.Column(db.String(80), nullable=False, index=True)
    display_name = db.Column(db.String(120), nullable=True)
    team_name = db.Column(db.String(120), nullable=True)
    nonce = db.Column(db.String(64), nullable=False)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    accepted_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    accepted_at = db.Column(db.DateTime, nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)
    onboarding_seen_at = db.Column(db.DateTime, nullable=True)

    def status_at(self, now):
        if self.accepted_at:
            return "accepted"
        if self.revoked_at:
            return "revoked"
        return "expired" if self.expires_at <= now else "pending"


class SecretaryRequest(db.Model):
    __tablename__ = "secretary_requests"
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    id = db.Column(db.Integer, primary_key=True)
    binding_id = db.Column(db.Integer, db.ForeignKey("qq_user_bindings.id", ondelete="CASCADE"), nullable=False)
    message_id = db.Column(db.String(255), nullable=False)
    action = db.Column(db.String(32), nullable=False)
    payload_hash = db.Column(db.String(64), nullable=False)
    result_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint("binding_id", "user_id", "message_id", "action", name="uq_secretary_event_action"),)


class SecretaryMemo(db.Model):
    __tablename__ = "secretary_memos"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    text = db.Column(db.Text, nullable=False)
    due_at = db.Column(db.DateTime, nullable=True, index=True)
    status = db.Column(db.String(16), nullable=False, default="open", index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime, nullable=True)
    completion_source = db.Column(db.String(12), nullable=True)
    auto_completed_at = db.Column(db.DateTime, nullable=True)
    web_request_id = db.Column(db.String(64), nullable=True)
    web_payload_hash = db.Column(db.String(64), nullable=True)
    priority = db.Column(db.String(12), nullable=False, default='normal', server_default='normal')
    deadline_at = db.Column(db.DateTime, nullable=True)
    archived_from = db.Column(db.String(16), nullable=True)
    reminder_version = db.Column(db.String(64), nullable=True)
    reminder_suppressed = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    revision = db.Column(db.Integer, nullable=False, default=1, server_default='1')
    repeat_json = db.Column(db.Text, nullable=True)
    repeat_next_at = db.Column(db.DateTime, nullable=True)
    repeat_parent_id = db.Column(db.Integer, db.ForeignKey('secretary_memos.id', ondelete='CASCADE'), nullable=True)
    repeat_occurrence_at = db.Column(db.DateTime, nullable=True)
    user = db.relationship("User")
    __table_args__ = (db.Index("ix_secretary_memo_user_due", "user_id", "status", "due_at"),
                     db.Index("ix_secretary_memo_user_status_deadline", "user_id", "status", "deadline_at"),
                     db.Index('uq_secretary_memo_web_request','user_id','web_request_id',unique=True),
                     db.Index('uq_secretary_repeat_occurrence','repeat_parent_id','repeat_occurrence_at',unique=True),
                     db.Index('ix_secretary_repeat_next','repeat_next_at'))


class SecretaryPreference(db.Model):
    __tablename__ = "secretary_preferences"
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True, server_default="true")
    qq_enabled = db.Column(db.Boolean, nullable=False, default=True, server_default="true")
    email_enabled = db.Column(db.Boolean, nullable=False, default=True, server_default="true")
    meeting_reminders_enabled = db.Column(db.Boolean, nullable=False, default=True, server_default="true")
    meeting_reminder_minutes = db.Column(db.Integer, nullable=False, default=10, server_default="10")
    timezone = db.Column(db.String(64), nullable=False, default="Asia/Shanghai")
    location_name = db.Column(db.String(160), nullable=True, default="武汉市洪山区")
    latitude = db.Column(db.Float, nullable=True, default=30.49989)
    longitude = db.Column(db.Float, nullable=True, default=114.34375)
    morning_enabled = db.Column(db.Boolean, nullable=False, default=True)
    morning_time = db.Column(db.String(5), nullable=False, default="08:00")
    evening_enabled = db.Column(db.Boolean, nullable=False, default=True)
    evening_time = db.Column(db.String(5), nullable=False, default="20:30")
    temperature_drop_threshold = db.Column(db.Float, nullable=False, default=5.0)
    quiet_enabled = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    quiet_start = db.Column(db.String(5), nullable=False, default='22:00', server_default='22:00')
    quiet_end = db.Column(db.String(5), nullable=False, default='07:00', server_default='07:00')
    work_hours_only = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    work_start = db.Column(db.String(5), nullable=False, default='09:00', server_default='09:00')
    work_end = db.Column(db.String(5), nullable=False, default='18:00', server_default='18:00')
    work_days = db.Column(db.String(20), nullable=False, default='0,1,2,3,4', server_default='0,1,2,3,4')
    notification_interval_minutes = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    notification_not_before = db.Column(db.DateTime, nullable=True)
    web_push_enabled = db.Column(db.Boolean, nullable=False, default=True, server_default="true")
    in_app_enabled = db.Column(db.Boolean, nullable=False, default=True, server_default="true")
    preferred_notify_channel = db.Column(db.String(16), nullable=False, default="auto", server_default="auto")
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    user = db.relationship("User")


class RuntimeControl(db.Model):
    __tablename__ = 'runtime_controls'
    key = db.Column(db.String(32), primary_key=True)
    paused = db.Column(db.Boolean, nullable=False, default=False, server_default='false')
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_by_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'), nullable=True)


class QuotaResetOverride(db.Model):
    """System-admin manual calibration and hard-reset countdown config per product."""
    __tablename__ = "quota_reset_overrides"
    id = db.Column(db.Integer, primary_key=True)
    product = db.Column(db.String(32), nullable=False, unique=True, index=True)
    manual_last_reset_at = db.Column(db.DateTime, nullable=True)
    hard_reset_enabled = db.Column(db.Boolean, nullable=False, default=False, server_default="false")
    hard_reset_target_at = db.Column(db.DateTime, nullable=True)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_by_username = db.Column(db.String(120), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.relationship("User", foreign_keys=[updated_by_id])


class PushRule(db.Model):
    __tablename__ = 'push_center_rules'
    scope = db.Column(db.String(80), primary_key=True)
    value = db.Column(db.Text, nullable=False)


class PushRevision(db.Model):
    __tablename__ = 'push_center_revisions'
    id = db.Column(db.Integer, primary_key=True)
    actor = db.Column(db.Integer, nullable=False)
    created = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    label = db.Column(db.String(160), nullable=False)
    before_json = db.Column(db.Text, nullable=False)
    after_json = db.Column(db.Text, nullable=False)


class SecretaryDelivery(db.Model):
    __tablename__ = "secretary_deliveries"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    account_id = db.Column(db.String(80), nullable=False, default="default")
    target_openid = db.Column(db.String(255), nullable=False)
    event = db.Column(db.String(32), nullable=False)
    delivery_key = db.Column(db.String(128), nullable=False, unique=True, index=True)
    binding_id = db.Column(db.Integer, db.ForeignKey("qq_user_bindings.id", ondelete="SET NULL"), nullable=True)
    memo_id = db.Column(db.Integer, db.ForeignKey("secretary_memos.id", ondelete="SET NULL"), nullable=True, index=True)
    source_version = db.Column(db.String(64), nullable=True)
    expires_at = db.Column(db.DateTime, nullable=True)
    email_attempts = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    scheduled_at = db.Column(db.DateTime, nullable=False, index=True)
    status = db.Column(db.String(24), nullable=False, default="pending", index=True)
    payload_json = db.Column(db.Text, nullable=False, default="{}")
    claim_token = db.Column(db.String(36), nullable=True)
    claimed_at = db.Column(db.DateTime, nullable=True)
    invocation_started_at = db.Column(db.DateTime, nullable=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    sent_at = db.Column(db.DateTime, nullable=True)
    provider_message_id = db.Column(db.String(255), nullable=True)
    error_code = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    user = db.relationship("User")
    __table_args__ = (
        db.Index("ix_secretary_delivery_due", "status", "scheduled_at"),
        db.Index("ix_secretary_delivery_user_id", "user_id", "id"),
    )


class MeetingAccess(db.Model):
    __tablename__ = "meeting_access"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True, index=True)
    granted_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    user = db.relationship("User", foreign_keys=[user_id], backref=db.backref("meeting_access", uselist=False))
    granted_by = db.relationship("User", foreign_keys=[granted_by_id])


class MeetingAuthAccess(db.Model):
    """Users allowed to inspect and restart Tencent Meeting OAuth."""
    __tablename__ = "meeting_auth_access"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True, index=True)
    granted_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    user = db.relationship("User", foreign_keys=[user_id], backref=db.backref("meeting_auth_access", uselist=False))
    granted_by = db.relationship("User", foreign_keys=[granted_by_id])


class MeetingBooking(db.Model):
    __tablename__ = "meeting_bookings"
    archived_at = db.Column(db.DateTime, nullable=True)
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    request_id = db.Column(db.String(64), nullable=False, unique=True, index=True)
    title = db.Column(db.String(200), nullable=False)
    start_time = db.Column(db.DateTime, nullable=False, index=True)
    end_time = db.Column(db.DateTime, nullable=False, index=True)
    status = db.Column(db.String(32), nullable=False, default="pending", index=True)
    provider = db.Column(db.String(32), nullable=False, default="tmeet")
    provider_meeting_id = db.Column(db.String(128), nullable=True, unique=True)
    provider_meeting_code = db.Column(db.String(64), nullable=True)
    provider_join_url = db.Column(db.Text, nullable=True)
    error_code = db.Column(db.String(64), nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    claimed_at = db.Column(db.DateTime, nullable=True)
    claim_token = db.Column(db.String(36), nullable=True)
    invocation_started_at = db.Column(db.DateTime, nullable=True)
    cancel_requested = db.Column(db.Boolean, default=False, nullable=False)
    remote_subject = db.Column(db.String(240), nullable=True)
    series_id = db.Column(db.Integer, db.ForeignKey("meeting_series.id"), nullable=True, index=True)
    kind = db.Column(db.String(20), nullable=False, default="scheduled")
    reminder_minutes = db.Column(db.Integer, nullable=False, default=30)
    revision = db.Column(db.Integer, nullable=False, default=1)
    hidden_at = db.Column(db.DateTime, nullable=True)
    verify_attempts = db.Column(db.Integer, nullable=False, default=0)
    verified_at = db.Column(db.DateTime, nullable=True)
    previous_start_time = db.Column(db.DateTime, nullable=True)
    previous_end_time = db.Column(db.DateTime, nullable=True)
    credential_id = db.Column(
        db.Integer,
        db.ForeignKey("meeting_credentials.id", ondelete="SET NULL", use_alter=True, name="meeting_bookings_credential_id_fkey"),
        nullable=True,
        index=True,
    )
    user = db.relationship("User", backref=db.backref("meeting_bookings", lazy="dynamic"))

    __table_args__ = (
        db.CheckConstraint("end_time > start_time", name="ck_meeting_window"),
        db.Index("ix_meeting_bookings_active_window", "status", "start_time", "end_time"),
        db.Index("ix_meeting_owner_history", "user_id", "hidden_at", "start_time"),
        db.Index("ix_meeting_queue", "status", "created_at"),
    )


class MeetingChange(db.Model):
    __tablename__ = "meeting_changes"
    id = db.Column(db.Integer, primary_key=True)
    request_id = db.Column(db.String(64), nullable=False, unique=True)
    booking_id = db.Column(db.Integer, db.ForeignKey("meeting_bookings.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    payload_json = db.Column(db.Text, nullable=False)
    revision = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(32), nullable=False, default="pending")
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class MeetingSeries(db.Model):
    __tablename__ = "meeting_series"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    request_id = db.Column(db.String(64), unique=True, nullable=False)
    rule_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    bookings = db.relationship("MeetingBooking", backref="series")


class MeetingRecipient(db.Model):
    __tablename__ = "meeting_recipients"
    booking_id = db.Column(db.Integer, db.ForeignKey("meeting_bookings.id"), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), primary_key=True)
    booking = db.relationship("MeetingBooking", backref="recipients")
    user = db.relationship("User")
    __table_args__ = (db.Index("ix_meeting_recipient_user", "user_id"),)


class NoticeDefaults(db.Model):
    __tablename__ = "meeting_notice_defaults"
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id", ondelete="CASCADE"), primary_key=True)
    minutes = db.Column(db.Integer, nullable=False)
    channels = db.Column(db.JSON, nullable=False)


class NoticeAddress(db.Model):
    __tablename__ = "meeting_notice_addresses"
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id", ondelete="CASCADE"), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    email = db.Column(db.String(255), nullable=False)
    email_enabled = db.Column(db.Boolean, nullable=False, default=True)


class NoticePlan(db.Model):
    __tablename__ = "meeting_notice_plans"
    booking_id = db.Column(db.Integer, db.ForeignKey("meeting_bookings.id", ondelete="CASCADE"), primary_key=True)
    team_id = db.Column(db.Integer, nullable=False, index=True)
    settings = db.Column(db.JSON, nullable=False)
    snapshot = db.Column(db.JSON)
    sequence = db.Column(db.Integer, nullable=False, default=0)


class NoticeJob(db.Model):
    __tablename__ = "meeting_notice_jobs"
    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, nullable=False, index=True)
    booking_id = db.Column(db.Integer, db.ForeignKey("meeting_bookings.id", ondelete="CASCADE"), index=True)
    user_id = db.Column(db.Integer, nullable=False)
    channel = db.Column(db.String(8), nullable=False)
    event = db.Column(db.String(16), nullable=False)
    sequence = db.Column(db.Integer, nullable=False)
    key = db.Column(db.String(96), nullable=False, unique=True)
    state = db.Column(db.String(16), nullable=False, default="pending")
    reason = db.Column(db.String(100), default="")
    attempts = db.Column(db.Integer, default=0, nullable=False)
    due = db.Column(db.DateTime, nullable=False)
    created = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (db.Index("ix_notice_due", "state", "due"),)

class MeetingPreference(db.Model):
    __tablename__ = "meeting_preferences"
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), primary_key=True)
    email = db.Column(db.String(255), nullable=True)
    email_enabled = db.Column(db.Boolean, nullable=False, default=True)


class MeetingSettings(db.Model):
    __tablename__ = "meeting_settings"
    id = db.Column(db.Integer, primary_key=True)
    buffer_minutes = db.Column(db.Integer, nullable=False, default=10)
    reminder_minutes = db.Column(db.Integer, nullable=False, default=30)
    instant_minutes = db.Column(db.Integer, nullable=False, default=60)
    max_occurrences = db.Column(db.Integer, nullable=False, default=50)
    max_future_days = db.Column(db.Integer, nullable=False, default=180)
    email_enabled = db.Column(db.Boolean, nullable=False, default=False)
    worker_seen_at = db.Column(db.DateTime, nullable=True)
    auth_ok = db.Column(db.Boolean, nullable=True)
    worker_error = db.Column(db.String(64), nullable=True)
    encrypted_cli_config = db.Column(db.Text, nullable=True)
    risk_cooldown_seconds = db.Column(db.Integer, nullable=False, default=5)
    daily_create_limit = db.Column(db.Integer, nullable=False, default=100)
    risk_policy_version = db.Column(db.Integer, nullable=False, default=1)
    user_daily_create_limit = db.Column(db.Integer, nullable=False, default=10)


class MeetingNotification(db.Model):
    __tablename__ = "meeting_notifications"
    id = db.Column(db.Integer, primary_key=True)
    booking_id = db.Column(db.Integer, db.ForeignKey("meeting_bookings.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    event = db.Column(db.String(32), nullable=False)
    revision = db.Column(db.Integer, nullable=False)
    channel = db.Column(db.String(16), nullable=False, default="email")
    status = db.Column(db.String(32), nullable=False, default="pending", index=True)
    scheduled_at = db.Column(db.DateTime, nullable=False)
    claimed_at = db.Column(db.DateTime, nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    error_code = db.Column(db.String(64), nullable=True)
    http_payload_json = db.Column(db.Text, nullable=True)
    mail_provider = db.Column(db.String(16), nullable=True)
    delivery_key = db.Column(db.String(36), nullable=True)
    first_attempt_at = db.Column(db.DateTime, nullable=True)
    provider_message_id = db.Column(db.String(255), nullable=True)
    snapshot_json = db.Column(db.Text, nullable=True)
    booking = db.relationship("MeetingBooking")
    __table_args__ = (db.UniqueConstraint("booking_id", "user_id", "event", "revision", "channel", name="uq_meeting_notification"),)


class QQUserBinding(db.Model):
    """Administrator-approved mapping from one QQ bot identity to a site user."""
    __tablename__ = "qq_user_bindings"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    account_id = db.Column(db.String(80), nullable=False, default="default")
    qq_openid = db.Column(db.String(255), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    requested_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    approved_at = db.Column(db.DateTime, nullable=True)
    approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    user = db.relationship("User", foreign_keys=[user_id], backref=db.backref("qq_bindings", lazy="dynamic"))
    approved_by = db.relationship("User", foreign_keys=[approved_by_id])
    __table_args__ = (
        db.UniqueConstraint("account_id", "qq_openid", name="uq_qq_binding_account_openid"),
        db.Index("ix_qq_binding_user_status", "user_id", "status"),
    )


class QQMemberInvitation(db.Model):
    __tablename__ = "qq_member_invitations"

    id = db.Column(db.Integer, primary_key=True)
    qq_number = db.Column(db.String(12), unique=True, nullable=False)
    display_name = db.Column(db.String(120), nullable=False)
    token_hash = db.Column(db.String(64), unique=True, nullable=False)
    account_id = db.Column(db.String(80), nullable=False)
    openid = db.Column(db.String(255))
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    expires_at = db.Column(db.DateTime, nullable=False)
    activated_at = db.Column(db.DateTime)

    __table_args__ = (
        db.UniqueConstraint("account_id", "openid", name="uq_qq_invite_account_openid"),
    )


class MeetingContact(db.Model):
    """Team-scoped address book entry used by the assistant and notifications."""
    __tablename__ = "meeting_contacts"
    id = db.Column(db.Integer, primary_key=True)
    scope_admin_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    name = db.Column(db.String(120), nullable=False, index=True)
    email = db.Column(db.String(255), nullable=True)
    qq_openid = db.Column(db.String(255), nullable=True)
    account_id = db.Column(db.String(80), nullable=False, default='default')
    tmeet_openid = db.Column(db.String(255), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    scope_admin = db.relationship("User", foreign_keys=[scope_admin_id])
    user = db.relationship("User", foreign_keys=[user_id])
    __table_args__ = (db.Index("ix_meeting_contact_scope_name", "scope_admin_id", "name"),)


class MeetingContactLink(db.Model):
    """Snapshot of assistant-selected contacts for a booking revision."""
    __tablename__ = "meeting_contact_links"
    booking_id = db.Column(db.Integer, db.ForeignKey("meeting_bookings.id", ondelete="CASCADE"), primary_key=True)
    contact_id = db.Column(db.Integer, db.ForeignKey("meeting_contacts.id", ondelete="RESTRICT"), primary_key=True)
    booking = db.relationship("MeetingBooking", backref=db.backref("contact_links", lazy="select"))
    contact = db.relationship("MeetingContact")
    __table_args__ = (db.Index("ix_meeting_contact_link_contact", "contact_id"),)


class QQAssistantSession(db.Model):
    """Durable session metadata; OpenClaw owns transcript storage."""
    __tablename__ = "qq_assistant_sessions"
    id = db.Column(db.Integer, primary_key=True)
    binding_id = db.Column(db.Integer, db.ForeignKey("qq_user_bindings.id", ondelete="CASCADE"), nullable=False, index=True)
    session_key = db.Column(db.String(255), nullable=False, unique=True)
    state_json = db.Column(db.Text, nullable=False, default="{}")
    last_message_id = db.Column(db.String(255), nullable=True)
    last_seen_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    binding = db.relationship("QQUserBinding")


class QQActionRequest(db.Model):
    """Single-use confirmation envelope for create/update/cancel actions."""
    __tablename__ = "qq_action_requests"
    id = db.Column(db.Integer, primary_key=True)
    token_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    binding_id = db.Column(db.Integer, db.ForeignKey("qq_user_bindings.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    session_key = db.Column(db.String(255), nullable=False, index=True)
    prepare_message_id = db.Column(db.String(255), nullable=False)
    expected_revision = db.Column(db.Integer, nullable=True)
    operation = db.Column(db.String(24), nullable=False)
    payload_json = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    booking_id = db.Column(db.Integer, db.ForeignKey("meeting_bookings.id", ondelete="SET NULL"), nullable=True, index=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    confirmed_at = db.Column(db.DateTime, nullable=True)
    presented_at = db.Column(db.DateTime, nullable=True)
    binding = db.relationship("QQUserBinding")
    user = db.relationship("User")
    booking = db.relationship("MeetingBooking")


class QQNotificationDelivery(db.Model):
    """Per-recipient durable QQ outbox with email fallback metadata."""
    __tablename__ = "qq_notification_deliveries"
    id = db.Column(db.Integer, primary_key=True)
    booking_id = db.Column(db.Integer, db.ForeignKey("meeting_bookings.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    contact_id = db.Column(db.Integer, db.ForeignKey("meeting_contacts.id", ondelete="SET NULL"), nullable=True, index=True)
    account_id = db.Column(db.String(80), nullable=False, default="default")
    target_openid = db.Column(db.String(255), nullable=False)
    recipient_key = db.Column(db.String(64), nullable=False)
    fallback_email = db.Column(db.String(255), nullable=True)
    event = db.Column(db.String(32), nullable=False)
    revision = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(24), nullable=False, default="pending", index=True)
    scheduled_at = db.Column(db.DateTime, nullable=False)
    claimed_at = db.Column(db.DateTime, nullable=True)
    claim_token = db.Column(db.String(36), nullable=True)
    invocation_started_at = db.Column(db.DateTime, nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    error_code = db.Column(db.String(64), nullable=True)
    provider_message_id = db.Column(db.String(255), nullable=True)
    fallback_queued_at = db.Column(db.DateTime, nullable=True)
    fallback_notification_id = db.Column(db.Integer, db.ForeignKey("meeting_notifications.id", ondelete="SET NULL"), nullable=True)
    snapshot_json = db.Column(db.Text, nullable=False, default="{}")
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    booking = db.relationship("MeetingBooking")
    user = db.relationship("User")
    contact = db.relationship("MeetingContact")
    __table_args__ = (
        db.UniqueConstraint("booking_id", "recipient_key", "event", "revision", name="uq_qq_notification_recipient"),
        db.Index("ix_qq_notification_due", "status", "scheduled_at"),
    )


class ChannelBinding(db.Model):
    """Unified multi-channel identity binding (superseding qq_user_bindings while keeping dual-write compatibility)."""
    __tablename__ = "channel_bindings"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    channel_type = db.Column(db.String(32), nullable=False, default="qqbot")
    bot_id = db.Column(db.String(80), nullable=False, default="default")
    external_user_id = db.Column(db.String(255), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="active", index=True)
    bind_source = db.Column(db.String(24), nullable=False, default="self_code")
    bound_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    revoked_at = db.Column(db.DateTime, nullable=True)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    meta_json = db.Column(db.Text, nullable=False, default="{}")
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    user = db.relationship("User", foreign_keys=[user_id])
    __table_args__ = (
        db.UniqueConstraint("channel_type", "bot_id", "external_user_id", name="uq_channel_binding_identity"),
        db.Index("ix_channel_binding_user_status", "user_id", "channel_type", "status"),
    )


class ChannelBindingCode(db.Model):
    """One-time self-service binding codes issued on web and redeemed on IM channels."""
    __tablename__ = "channel_binding_codes"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    channel_type = db.Column(db.String(32), nullable=False, default="qqbot")
    bot_id = db.Column(db.String(80), nullable=False, default="default")
    code_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    used_by_external_id = db.Column(db.String(255), nullable=True)
    used_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    user = db.relationship("User", foreign_keys=[user_id])


class AssistantConversation(db.Model):
    """User-scoped assistant conversation across web and IM channels."""
    __tablename__ = "assistant_conversations"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    title = db.Column(db.String(120), nullable=False, default="小奥同学对话")
    active_channel = db.Column(db.String(32), nullable=False, default="web")
    state_json = db.Column(db.Text, nullable=False, default="{}")
    last_active_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    user = db.relationship("User", foreign_keys=[user_id])


class AssistantMessage(db.Model):
    """Durable assistant message log with user-level isolation and idempotency."""
    __tablename__ = "assistant_messages"
    id = db.Column(db.Integer, primary_key=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey("assistant_conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    channel_type = db.Column(db.String(32), nullable=False, default="web")
    external_message_id = db.Column(db.String(128), nullable=True)
    role = db.Column(db.String(16), nullable=False)
    content = db.Column(db.Text, nullable=False, default="")
    tool_name = db.Column(db.String(64), nullable=True)
    tool_payload_json = db.Column(db.Text, nullable=True)
    latency_ms = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    conversation = db.relationship("AssistantConversation", foreign_keys=[conversation_id])
    user = db.relationship("User", foreign_keys=[user_id])
    __table_args__ = (
        db.Index("ix_assistant_msg_conv_created", "conversation_id", "created_at"),
        db.Index("ix_assistant_msg_user_ext", "user_id", "channel_type", "external_message_id"),
    )


class AssistantProviderSettings(db.Model):
    """Provider settings for the portable workbench's web assistant."""
    __tablename__ = "assistant_provider_settings"

    kind = db.Column(db.String(12), primary_key=True)
    base_url = db.Column(db.String(2048), nullable=False)
    model = db.Column(db.String(255), nullable=False)
    encrypted_api_key = db.Column(db.Text, nullable=False, default="")


class AssistantActionRequest(db.Model):
    """Single-use confirmation envelope for web assistant meeting actions."""
    __tablename__ = "assistant_action_requests"
    id = db.Column(db.Integer, primary_key=True)
    token_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey("assistant_conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    channel_type = db.Column(db.String(32), nullable=False, default="web")
    client_request_id = db.Column(db.String(128), nullable=True)
    expected_revision = db.Column(db.Integer, nullable=True)
    operation = db.Column(db.String(24), nullable=False)
    payload_json = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    booking_id = db.Column(db.Integer, db.ForeignKey("meeting_bookings.id", ondelete="SET NULL"), nullable=True, index=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    confirmed_at = db.Column(db.DateTime, nullable=True)
    user = db.relationship("User", foreign_keys=[user_id])
    conversation = db.relationship("AssistantConversation", foreign_keys=[conversation_id])
    booking = db.relationship("MeetingBooking", foreign_keys=[booking_id])


class WebPushSubscription(db.Model):
    """Per-user browser Web Push subscription for offline PWA reminders."""
    __tablename__ = "web_push_subscriptions"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    endpoint = db.Column(db.Text, nullable=False, unique=True)
    p256dh = db.Column(db.String(255), nullable=False)
    auth = db.Column(db.String(255), nullable=False)
    user_agent = db.Column(db.String(255), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)
    last_success_at = db.Column(db.DateTime, nullable=True)
    fail_count = db.Column(db.Integer, default=0, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    user = db.relationship("User", foreign_keys=[user_id])
    __table_args__ = (
        db.Index("ix_web_push_sub_user_active", "user_id", "is_active"),
    )


class InAppNotification(db.Model):
    """Durable in-app notification inbox with delivery_key idempotency."""
    __tablename__ = "in_app_notifications"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    event = db.Column(db.String(40), nullable=False)
    title = db.Column(db.String(160), nullable=False)
    body = db.Column(db.Text, nullable=False)
    url = db.Column(db.String(255), nullable=False, default="/assistant")
    delivery_key = db.Column(db.String(128), nullable=False, unique=True, index=True)
    channel_summary = db.Column(db.String(64), nullable=False, default="in_app")
    is_read = db.Column(db.Boolean, default=False, nullable=False, index=True)
    read_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    user = db.relationship("User", foreign_keys=[user_id])
    __table_args__ = (
        db.Index("ix_in_app_notif_user_read_created", "user_id", "is_read", "created_at"),
    )


class BotChannelConfig(db.Model):
    """Unified multi-channel bot configuration with encrypted credentials."""
    __tablename__ = "bot_channel_configs"
    id = db.Column(db.Integer, primary_key=True)
    channel_type = db.Column(db.String(32), default="qqbot", nullable=False)
    bot_id = db.Column(db.String(80), nullable=False, unique=True, index=True)
    display_name = db.Column(db.String(120), nullable=False)
    max_user_quota = db.Column(db.Integer, default=20, nullable=False)
    encrypted_credentials = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), default="active", nullable=False, index=True)
    last_health_at = db.Column(db.DateTime, nullable=True)
    health_json = db.Column(db.Text, default="{}", nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class AssistantUsageDaily(db.Model):
    """Daily aggregated assistant usage metrics per user and channel."""
    __tablename__ = "assistant_usage_daily"
    id = db.Column(db.Integer, primary_key=True)
    stat_date = db.Column(db.String(10), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    channel_type = db.Column(db.String(32), nullable=False)
    request_count = db.Column(db.Integer, default=0, nullable=False)
    llm_calls = db.Column(db.Integer, default=0, nullable=False)
    stt_calls = db.Column(db.Integer, default=0, nullable=False)
    error_count = db.Column(db.Integer, default=0, nullable=False)
    rate_limited_count = db.Column(db.Integer, default=0, nullable=False)
    total_latency_ms = db.Column(db.Integer, default=0, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    user = db.relationship("User", foreign_keys=[user_id])
    __table_args__ = (
        db.UniqueConstraint("stat_date", "user_id", "channel_type", name="uq_assistant_usage_daily"),
        db.Index("ix_assistant_usage_date_channel", "stat_date", "channel_type"),
    )



def _fernet() -> Fernet:
    raw_key = os.environ.get("ENCRYPTION_KEY") or os.environ.get("SECRET_KEY") or "dev-secret-change-me"
    if raw_key.startswith("gAAAA") or len(raw_key) == 44:
        try:
            return Fernet(raw_key.encode("utf-8"))
        except Exception:
            pass
    digest = hashlib.sha256(raw_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _derive_aes256_key(purpose: str = "secret-v2") -> bytes:
    raw_key = os.environ.get("ENCRYPTION_KEY") or os.environ.get("SECRET_KEY") or "dev-secret-change-me"
    return hashlib.sha256(f"{purpose}:{raw_key}".encode("utf-8")).digest()


def encrypt_secret(value: str) -> str:
    """Encrypt sensitive credentials using AES-256-GCM."""
    plaintext = (value or "").encode("utf-8")
    nonce = os.urandom(12)
    ciphertext = AESGCM(_derive_aes256_key("secret-v2")).encrypt(nonce, plaintext, None)
    return AES256GCM_PREFIX + base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")


def decrypt_secret(value: str) -> str:
    """Decrypt AES-256-GCM secrets while staying compatible with legacy Fernet/base64 rows."""
    if not value:
        return ""
    if value.startswith(AES256GCM_PREFIX):
        try:
            raw = base64.urlsafe_b64decode(value[len(AES256GCM_PREFIX):].encode("ascii"))
            if len(raw) < 28:
                return ""
            nonce, ciphertext = raw[:12], raw[12:]
            return AESGCM(_derive_aes256_key("secret-v2")).decrypt(nonce, ciphertext, None).decode("utf-8")
        except Exception:
            return ""
    try:
        return _fernet().decrypt(value.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        try:
            return base64.b64decode(value).decode("utf-8")
        except Exception:
            return ""


def _purpose_fernet(purpose: str) -> Fernet:
    raw_key = os.environ.get("ENCRYPTION_KEY") or os.environ.get("SECRET_KEY") or "dev-secret-change-me"
    digest = hashlib.sha256(f"{purpose}:{raw_key}".encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_gateway_secret(value: str) -> str:
    return _purpose_fernet("gateway-upstream-v1").encrypt((value or "").encode("utf-8")).decode("utf-8")


def decrypt_gateway_secret(value: str) -> str:
    if not value:
        return ""
    try:
        return _purpose_fernet("gateway-upstream-v1").decrypt(value.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        return ""


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    try:
        value = int(os.environ.get(name, default))
        return max(value, minimum)
    except (TypeError, ValueError):
        return default


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def validate_production_secrets() -> None:
    """Fail closed when production explicitly requires managed secrets."""
    strict = _bool_env("REQUIRE_SECURE_SECRETS", default=False) or _bool_env(
        "RENDER", default=False
    )
    if not strict:
        return
    missing = [
        name for name in ("SECRET_KEY", "ENCRYPTION_KEY")
        if not (os.environ.get(name) or "").strip()
    ]
    if missing:
        raise RuntimeError(
            "Production secret configuration is incomplete: " + ", ".join(missing)
        )


class ExtractionRateWindow(db.Model):
    __tablename__ = "extraction_rate_windows"

    key = db.Column(db.String(80), primary_key=True)
    attempts = db.Column(db.Text, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False, index=True)


class User(UserMixin, db.Model):
    __tablename__ = "users"
    __table_args__ = (
        db.CheckConstraint("role IN ('system_admin', 'user')", name="ck_workbench_user_role"),
    )

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=True)
    role = db.Column(db.String(20), nullable=False, default="user")
    bound_email = db.Column(db.String(255), nullable=True)
    alert_email = db.Column(db.String(255), nullable=True)
    display_name = db.Column(db.String(120), nullable=True)
    note = db.Column(db.String(255), nullable=True)
    parent_admin_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    is_active_flag = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    last_login = db.Column(db.DateTime, nullable=True)
    last_ip = db.Column(db.String(80), nullable=True)
    last_device = db.Column(db.Text, nullable=True)
    password_notice_shown_at = db.Column(db.DateTime, nullable=True)
    extraction_disabled_until = db.Column(db.DateTime, nullable=True)
    extraction_rate_limit_enabled = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    chatgpt_single_email = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    chatgpt_login_email_id = db.Column(db.Integer, nullable=True)
    chatgpt_login_email_until = db.Column(db.DateTime, nullable=True)
    formula_daily_limit = db.Column(db.Integer, nullable=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id", ondelete="SET NULL",
        use_alter=True, name="users_team_id_fkey"), nullable=True, index=True)
    session_revision = db.Column(db.Integer, nullable=True)
    account_status = db.Column(db.String(24), nullable=False, default="active", server_default="active", index=True)
    registration_source = db.Column(db.String(24), nullable=False, default="legacy", server_default="legacy")
    joined_via_invite_id = db.Column(
        db.Integer,
        db.ForeignKey("team_invite_codes.id", ondelete="SET NULL", use_alter=True, name="users_joined_via_invite_id_fkey"),
        nullable=True,
        index=True,
    )
    joined_via_invite_label = db.Column(db.String(60), nullable=True)
    joined_team_at = db.Column(db.DateTime, nullable=True)
    onboarding_completed_at = db.Column(db.DateTime, nullable=True)
    admin_note = db.Column(db.String(500), nullable=True)

    parent_admin = db.relationship("User", remote_side=[id], backref="managed_users")
    team = db.relationship("Team", foreign_keys=[team_id], back_populates="members")
    allowed_emails = db.relationship("EmailConfig", secondary=user_email_permissions, back_populates="allowed_users")

    @property
    def is_independent_user(self) -> bool:
        return (
            self.role == "user"
            and not self.is_admin
            and self.team_id is None
            and self.parent_admin_id is None
            and getattr(self, "registration_source", "legacy") == "self_user"
        )

    @property
    def needs_first_login_onboarding(self) -> bool:
        return bool(self.is_independent_user and self.onboarding_completed_at is None)

    @property
    def is_pending_team_admin(self) -> bool:
        return self.account_status == "pending_team_admin"

    @property
    def is_rejected_team_admin(self) -> bool:
        return self.account_status == "rejected_team_admin"

    @property
    def is_active(self):
        return self.is_active_flag

    @property
    def is_admin(self) -> bool:
        return self.role == "system_admin"

    @property
    def is_system_admin(self) -> bool:
        return self.is_admin

    def get_managed_users(self) -> list["User"]:
        if not self.is_admin:
            return []
        owners = {self.id} if self.is_system_admin else self.managed_owner_ids()
        return User.query.filter(User.role == "user", User.parent_admin_id.in_(owners)).filter(
            User.username != SYSTEM_ADMIN_USERNAME
        ).order_by(User.username).all()

    @property
    def needs_password_setup(self) -> bool:
        return not bool(self.password_hash)

    @property
    def allowed_email_ids(self) -> list[str]:
        return [str(email.id) for email in self.get_accessible_emails()]

    def chatgpt_login_email_locked(self, now=None) -> bool:
        now = now or datetime.utcnow()
        return bool(self.chatgpt_single_email and self.chatgpt_login_email_until
                    and self.chatgpt_login_email_until > now)

    def should_show_password_notice(self) -> bool:
        return not self.password_hash and self.password_notice_shown_at is None

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)
        self.password_notice_shown_at = self.password_notice_shown_at or datetime.utcnow()

    def get_id(self) -> str:
        credential = self.password_hash or "disabled"
        if self.session_revision:
            credential = f"{credential}:revision:{self.session_revision}"
        fingerprint = hashlib.sha256(credential.encode()).hexdigest()
        return f"{self.id}:{fingerprint}"

    def check_password(self, password: str) -> bool:
        return bool(self.password_hash) and check_password_hash(self.password_hash, password or "")

    def get_accessible_emails(self, all_emails: Iterable["EmailConfig"] | None = None) -> list["EmailConfig"]:
        if self.is_system_admin:
            items = list(all_emails) if all_emails is not None else EmailConfig.query.filter_by(owner_scope="team").order_by(EmailConfig.id).all()
            return [email for email in items if getattr(email, "owner_scope", "team") == "team"]
        if self.is_admin:
            owned = EmailConfig.query.filter(
                EmailConfig.owner_scope == "team",
                EmailConfig.owner_admin_id.in_(self.managed_owner_ids()),
            ).all()
            emails = {
                email.id: email
                for email in [*owned, *[e for e in self.allowed_emails if getattr(e, "owner_scope", "team") == "team"]]
            }
            return [emails[email_id] for email_id in sorted(emails)]
        if has_app_context():
            from meeting_scope import selected_membership
            from permissions_catalog import parse_invite_permissions_json
            membership = selected_membership(self)
            if membership:
                team = db.session.get(Team, membership.team_id)
                payload = parse_invite_permissions_json(membership.permissions_json)
                return EmailConfig.query.filter(
                    EmailConfig.owner_scope == "team", EmailConfig.owner_admin_id.in_(team.admin_ids()),
                    EmailConfig.id.in_(payload["email_ids"]),
                ).order_by(EmailConfig.id).all()
        if self.is_independent_user:
            return EmailConfig.query.filter_by(owner_scope="personal", owner_user_id=self.id).order_by(EmailConfig.id).all()
        return sorted(
            [email for email in self.allowed_emails if getattr(email, "owner_scope", "team") == "team"],
            key=lambda email: email.id,
        )

    def managed_owner_ids(self) -> set[int]:
        if not self.is_admin or not self.is_active or self.is_system_admin:
            return set()
        if not has_app_context() or not current_app.config.get("TEAM_HANDOFF_ENABLED"):
            return {self.id}
        owners = db.session.query(Team.primary_admin_id).filter(
            Team.status == "active", Team.primary_admin_id.isnot(None),
            (Team.primary_admin_id == self.id) | (Team.backup_admin_id == self.id),
        ).all()
        return {row[0] for row in owners} or {self.id}

    @property
    def primary_owner_id(self) -> int | None:
        if self.is_system_admin:
            return None
        if self.is_admin:
            if has_app_context():
                active = Team.query.filter(
                    Team.status == "active",
                    (Team.primary_admin_id == self.id) | (Team.backup_admin_id == self.id),
                ).first()
                if active and active.primary_admin_id:
                    return active.primary_admin_id
                if self.team and self.team.primary_admin_id:
                    return self.team.primary_admin_id
            return self.id
        return self.parent_admin_id

    @property
    def effective_team(self):
        if self.team_id and self.team is not None:
            return self.team
        if self.is_admin and has_app_context():
            active = Team.active_for_admin(self.id).first()
            if active is not None:
                return active
        if self.parent_admin is not None:
            if self.parent_admin.team is not None:
                return self.parent_admin.team
            if has_app_context():
                return Team.for_owner(self.parent_admin)
        return None

    @property
    def effective_team_label(self) -> str:
        team = self.effective_team
        if team is not None and team.name:
            return team.name
        if self.parent_admin is not None:
            return self.parent_admin.display_name or self.parent_admin.username
        if self.is_system_admin:
            return "全局"
        if self.is_admin:
            return self.display_name or self.username
        return "未分配"

    def managed_user_query(self):
        """Account and ordinary team members, including inactive records for history."""
        if self.is_system_admin:
            return User.query
        if not self.is_admin or not self.is_active:
            return User.query.filter(User.id == self.id)
        teams = Team.active_for_admin(self.id)
        team_ids = teams.with_entities(Team.id)
        owners = self.managed_owner_ids()
        return User.query.filter(db.or_(
            User.id == self.id, User.id.in_(owners),
            db.and_(User.team_id.is_(None), User.parent_admin_id.in_(owners)),
            User.team_id.in_(team_ids),
        ))


class Team(db.Model):
    __tablename__ = "teams"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    primary_admin_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    backup_admin_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    status = db.Column(db.String(20), nullable=False, default="active", index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    primary_admin = db.relationship("User", foreign_keys=[primary_admin_id])
    backup_admin = db.relationship("User", foreign_keys=[backup_admin_id])
    members = db.relationship("User", foreign_keys="User.team_id", back_populates="team")

    def admin_ids(self):
        return [value for value in (self.primary_admin_id, self.backup_admin_id) if value]

    @classmethod
    def active_for_admin(cls, user_id):
        return cls.query.filter(cls.status == "active",
            (cls.primary_admin_id == user_id) | (cls.backup_admin_id == user_id))

    @classmethod
    def for_owner(cls, owner):
        if owner is None or owner.is_system_admin:
            return None
        return cls.query.filter_by(primary_admin_id=owner.id, status="active").first()

    @classmethod
    def create_for_owner(cls, owner, name=None):
        team = cls(name=name or owner.display_name or owner.username, primary_admin_id=owner.id)
        owner.team = team
        db.session.add(team)
        return team


class EmailConfig(db.Model):
    __tablename__ = "email_configs"

    id = db.Column(db.Integer, primary_key=True)
    display_name = db.Column(db.String(120), nullable=False)
    email_address = db.Column(db.String(255), nullable=False, unique=True, index=True)
    encrypted_auth_code = db.Column(db.Text, nullable=False)
    owner_admin_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    owner_scope = db.Column(db.String(16), nullable=False, default="team", server_default="team", index=True)
    owner_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    pop_host = db.Column(db.String(120), nullable=False, default="pop.qq.com", server_default="pop.qq.com")
    pop_port = db.Column(db.Integer, nullable=False, default=995, server_default="995")
    health_status = db.Column(db.String(20), nullable=False, default="untested", server_default="untested")
    last_error_code = db.Column(db.String(64), nullable=True)
    last_tested_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    owner_admin = db.relationship("User", foreign_keys=[owner_admin_id])
    owner_user = db.relationship("User", foreign_keys=[owner_user_id])
    allowed_users = db.relationship("User", secondary=user_email_permissions, back_populates="allowed_emails")

    @property
    def auth_code(self) -> str:
        return decrypt_secret(self.encrypted_auth_code)

    @property
    def password_b64(self) -> str:
        return base64.b64encode(self.auth_code.encode("utf-8")).decode("utf-8")

    def set_auth_code(self, auth_code: str) -> None:
        self.encrypted_auth_code = encrypt_secret(auth_code)

    def masked_summary(self) -> dict:
        has_secret = bool(self.encrypted_auth_code)
        return {
            "id": self.id,
            "display_name": self.display_name,
            "email_address": self.email_address,
            "pop_host": self.pop_host or "pop.qq.com",
            "pop_port": int(self.pop_port or 995),
            "has_auth_code": has_secret,
            "auth_code_mask": SECRET_MASK if has_secret else "",
            "health_status": self.health_status or "untested",
            "last_error_code": self.last_error_code,
            "last_tested_at": self.last_tested_at.isoformat() + "Z" if self.last_tested_at else None,
        }


class TeamAdminApplication(db.Model):
    __tablename__ = "team_admin_applications"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    requested_team_name = db.Column(db.String(120), nullable=False)
    college = db.Column(db.String(120), nullable=False)
    advisor = db.Column(db.String(120), nullable=False)
    contact_qq = db.Column(db.String(40), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    reject_reason = db.Column(db.Text, nullable=True)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    resubmit_count = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = db.relationship("User", foreign_keys=[user_id], backref=db.backref("team_admin_applications", lazy="dynamic"))
    reviewed_by = db.relationship("User", foreign_keys=[reviewed_by_id])


class TeamOnboardingState(db.Model):
    __tablename__ = "team_onboarding_states"

    team_id = db.Column(db.Integer, db.ForeignKey("teams.id", ondelete="CASCADE"), primary_key=True)
    current_step = db.Column(db.Integer, nullable=False, default=1)
    mail_step_status = db.Column(db.String(16), nullable=False, default="pending")
    meeting_step_status = db.Column(db.String(16), nullable=False, default="pending")
    last_connectivity_test_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    dismissed_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    team = db.relationship("Team", backref=db.backref("onboarding_state", uselist=False))


class MeetingCredential(db.Model):
    __tablename__ = "meeting_credentials"
    __table_args__ = (
        db.Index("ix_meeting_credential_scope", "scope_type", "scope_id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    scope_type = db.Column(db.String(16), nullable=False, index=True)
    scope_id = db.Column(db.Integer, nullable=False, default=0)
    provider_mode = db.Column(db.String(20), nullable=False, default="tmeet_oauth")
    encrypted_cli_config = db.Column(db.Text, nullable=True)
    api_app_id = db.Column(db.String(120), nullable=True)
    api_sdk_id = db.Column(db.String(120), nullable=True)
    encrypted_secret_id = db.Column(db.Text, nullable=True)
    encrypted_secret_key = db.Column(db.Text, nullable=True)
    auth_status = db.Column(db.String(20), nullable=False, default="unconfigured", index=True)
    account_label = db.Column(db.String(120), nullable=True)
    open_id = db.Column(db.String(120), nullable=True, index=True)
    is_default = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    is_enabled = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    last_checked_at = db.Column(db.DateTime, nullable=True)
    last_success_at = db.Column(db.DateTime, nullable=True)
    last_error_at = db.Column(db.DateTime, nullable=True)
    last_error_code = db.Column(db.String(64), nullable=True)
    last_error_message = db.Column(db.String(255), nullable=True)
    consecutive_failures = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    rate_limited_until = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    @property
    def cli_config(self) -> str:
        return decrypt_secret(self.encrypted_cli_config or "")

    def set_cli_config(self, value: str) -> None:
        self.encrypted_cli_config = encrypt_secret(value) if value else None

    @property
    def secret_id(self) -> str:
        return decrypt_secret(self.encrypted_secret_id or "")

    def set_secret_id(self, value: str) -> None:
        self.encrypted_secret_id = encrypt_secret(value) if value else None

    @property
    def secret_key(self) -> str:
        return decrypt_secret(self.encrypted_secret_key or "")

    def set_secret_key(self, value: str) -> None:
        self.encrypted_secret_key = encrypt_secret(value) if value else None

    def masked_summary(self) -> dict:
        has_sid = bool(self.encrypted_secret_id)
        has_skey = bool(self.encrypted_secret_key)
        raw_oid = self.open_id or ""
        masked_oid = (raw_oid[:6] + "…" + raw_oid[-4:]) if len(raw_oid) > 10 else ("***" if raw_oid else "")
        return {
            "id": self.id,
            "scope_type": self.scope_type,
            "scope_id": self.scope_id,
            "provider_mode": self.provider_mode,
            "api_app_id": self.api_app_id or "",
            "api_sdk_id": self.api_sdk_id or "",
            "has_secret_id": has_sid,
            "secret_id_mask": SECRET_MASK if has_sid else "",
            "has_secret_key": has_skey,
            "secret_key_mask": SECRET_MASK if has_skey else "",
            "auth_status": self.auth_status or "unconfigured",
            "account_label": self.account_label or "",
            "open_id_mask": masked_oid,
            "is_default": bool(True if self.is_default is None else self.is_default),
            "is_enabled": bool(True if self.is_enabled is None else self.is_enabled),
            "last_error_code": self.last_error_code,
            "last_error_message": self.last_error_message or "",
            "last_error_at": self.last_error_at.isoformat() + "Z" if self.last_error_at else None,
            "last_success_at": self.last_success_at.isoformat() + "Z" if self.last_success_at else None,
            "last_checked_at": self.last_checked_at.isoformat() + "Z" if self.last_checked_at else None,
            "consecutive_failures": int(self.consecutive_failures or 0),
            "rate_limited_until": self.rate_limited_until.isoformat() + "Z" if self.rate_limited_until else None,
        }


class WorkspaceDataMigration(db.Model):
    __tablename__ = "workspace_data_migrations"

    name = db.Column(db.Text, primary_key=True)


class TeamMembership(db.Model):
    __tablename__ = "team_memberships"

    permissions_json = db.Column(db.Text, nullable=False, default="{}")

    team_id = db.Column(db.Integer, db.ForeignKey("teams.id", ondelete="CASCADE"), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True)


class MeetingCredentialGrant(db.Model):
    __tablename__ = "meeting_credential_grants"

    credential_id = db.Column(db.Integer, db.ForeignKey("meeting_credentials.id", ondelete="CASCADE"), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True)


class TeamInviteCode(db.Model):
    __tablename__ = "team_invite_codes"

    id = db.Column(db.Integer, primary_key=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    code_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    code_preview = db.Column(db.String(24), nullable=False)
    encrypted_code = db.Column(db.Text, nullable=True)
    label = db.Column(db.String(60), nullable=False, default="默认邀请码", server_default="默认邀请码")
    approval_mode = db.Column(db.String(16), nullable=False, default="direct", server_default="direct")
    preset_key = db.Column(db.String(32), nullable=True)
    permissions_json = db.Column(db.Text, nullable=False, default="{}", server_default="{}")
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    expires_at = db.Column(db.DateTime, nullable=True)
    max_uses = db.Column(db.Integer, nullable=True)
    used_count = db.Column(db.Integer, nullable=False, default=0)
    revoked_at = db.Column(db.DateTime, nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    team = db.relationship("Team", backref=db.backref("invite_codes", lazy="dynamic"))
    created_by = db.relationship("User", foreign_keys=[created_by_id])

    @staticmethod
    def hash_code(raw_code: str) -> str:
        return hashlib.sha256((raw_code or "").strip().upper().encode("utf-8")).hexdigest()

    @property
    def raw_code(self) -> str:
        return decrypt_secret(self.encrypted_code or "")

    def set_raw_code(self, value: str) -> None:
        self.encrypted_code = encrypt_secret((value or "").strip().upper()) if value else None

    def status_at(self, now: datetime | None = None) -> str:
        now = now or datetime.utcnow()
        if self.deleted_at is not None:
            return "deleted"
        if self.revoked_at is not None:
            return "disabled"
        if self.expires_at is not None and self.expires_at <= now:
            return "expired"
        if self.max_uses is not None and int(self.used_count or 0) >= int(self.max_uses):
            return "exhausted"
        return "active"

    def is_valid_at(self, now: datetime | None = None) -> bool:
        return self.status_at(now) == "active"

    def parsed_permissions(self) -> dict:
        from permissions_catalog import parse_invite_permissions_json
        return parse_invite_permissions_json(self.permissions_json)


class UserPermission(db.Model):
    """Fine-grained permission grants per user."""
    __tablename__ = "user_permissions"
    __table_args__ = (
        db.UniqueConstraint("user_id", "permission_key", name="uq_user_permission_key"),
        db.Index("ix_user_permissions_key_granted", "permission_key", "granted"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    permission_key = db.Column(db.String(64), nullable=False)
    granted = db.Column(db.Boolean, nullable=False, default=True)
    source = db.Column(db.String(24), nullable=False, default="manual", server_default="manual")
    granted_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = db.relationship("User", foreign_keys=[user_id], backref=db.backref("fine_permissions", lazy="select", cascade="all, delete-orphan"))
    granted_by = db.relationship("User", foreign_keys=[granted_by_id])


class FormulaHistory(db.Model):
    """Per-user formula recognition history with bounded thumbnail and structured DocumentModel."""
    __tablename__ = "formula_history"
    __table_args__ = (
        db.Index("ix_formula_history_user_time", "user_id", "created_at", "id"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    request_id = db.Column(db.String(64), nullable=True)
    mode = db.Column(db.String(16), nullable=False, default="formula")
    source = db.Column(db.String(16), nullable=False, default="free")
    thumb_data_url = db.Column(db.Text, nullable=False)
    latex_text = db.Column(db.Text, nullable=False)
    document_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)


class TeamJoinRequest(db.Model):
    """Fine-grained team join request created via invite code awaiting admin review."""
    __tablename__ = "team_join_requests"
    __table_args__ = (
        db.Index("ix_team_join_requests_team_status", "team_id", "status", "created_at"),
        db.Index("ix_team_join_requests_user_status", "user_id", "status"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    invite_code_id = db.Column(db.Integer, db.ForeignKey("team_invite_codes.id", ondelete="SET NULL"), nullable=True)
    requested_mail = db.Column(db.Boolean, nullable=False, default=False)
    requested_meeting = db.Column(db.Boolean, nullable=False, default=False)
    requested_shared = db.Column(db.Boolean, nullable=False, default=False)
    applicant_note = db.Column(db.String(200), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    approved_mail = db.Column(db.Boolean, nullable=False, default=False)
    approved_meeting = db.Column(db.Boolean, nullable=False, default=False)
    approved_shared = db.Column(db.Boolean, nullable=False, default=False)
    approved_email_ids_json = db.Column(db.Text, nullable=True)
    invite_label_snapshot = db.Column(db.String(60), nullable=True)
    requested_permissions_json = db.Column(db.Text, nullable=True)
    approved_permissions_json = db.Column(db.Text, nullable=True)
    reject_reason = db.Column(db.String(255), nullable=True)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = db.relationship("User", foreign_keys=[user_id], backref=db.backref("team_join_requests", lazy="dynamic"))
    team = db.relationship("Team", foreign_keys=[team_id], backref=db.backref("join_requests", lazy="dynamic"))
    invite_code = db.relationship("TeamInviteCode", foreign_keys=[invite_code_id])
    reviewed_by = db.relationship("User", foreign_keys=[reviewed_by_id])


class CodexInviteCard(db.Model):
    __tablename__ = "codex_invite_cards"

    id = db.Column(db.Integer, primary_key=True)
    code_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    code_preview = db.Column(db.String(24), nullable=False)
    status = db.Column(db.String(24), nullable=False, default="unused", index=True)
    note = db.Column(db.String(255), nullable=True)
    bound_session_id = db.Column(db.String(36), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)


class CodexOutlookAccount(db.Model):
    __tablename__ = "codex_outlook_accounts"

    id = db.Column(db.Integer, primary_key=True)
    email_address = db.Column(db.String(255), unique=True, nullable=False, index=True)
    encrypted_refresh_token = db.Column(db.Text, nullable=False)
    encrypted_password = db.Column(db.Text, nullable=True)
    tenant_id = db.Column(db.String(120), nullable=True)
    status = db.Column(db.String(24), nullable=False, default="available", index=True)
    locked_until = db.Column(db.DateTime, nullable=True, index=True)
    lock_session_id = db.Column(db.String(36), nullable=True, index=True)
    last_error = db.Column(db.Text, nullable=True)
    last_error_code = db.Column(db.String(64), nullable=True)
    consecutive_failures = db.Column(db.Integer, nullable=False, default=0)
    last_tested_at = db.Column(db.DateTime, nullable=True)
    last_success_at = db.Column(db.DateTime, nullable=True)
    last_used_at = db.Column(db.DateTime, nullable=True, index=True)
    last_alerted_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class CodexInviteTask(db.Model):
    __tablename__ = "codex_invite_tasks"
    __table_args__ = (
        db.Index("ix_codex_invite_tasks_state_next_check", "state", "next_check_at"),
    )

    id = db.Column(db.String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    account_id = db.Column(
        db.Integer,
        db.ForeignKey("codex_outlook_accounts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    created_by_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    state = db.Column(db.String(40), nullable=False, default="WAITING_SEND", index=True)
    note = db.Column(db.String(255), nullable=True)
    encrypted_invite_url = db.Column(db.Text, nullable=True)
    encrypted_verification_code = db.Column(db.Text, nullable=True)
    source_message_id = db.Column(db.String(512), nullable=True, index=True)
    check_attempts = db.Column(db.Integer, nullable=False, default=0)
    last_error_code = db.Column(db.String(64), nullable=True)
    last_error_summary = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    next_check_at = db.Column(db.DateTime, nullable=True, index=True)
    last_checked_at = db.Column(db.DateTime, nullable=True)
    mail_received_at = db.Column(db.DateTime, nullable=True)
    accepted_at = db.Column(db.DateTime, nullable=True)
    confirmed_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True, index=True)
    last_alerted_at = db.Column(db.DateTime, nullable=True)

    account = db.relationship("CodexOutlookAccount", backref=db.backref("invite_tasks", lazy=True))
    created_by = db.relationship("User", foreign_keys=[created_by_id])

    @property
    def invite_url(self) -> str:
        return decrypt_secret(self.encrypted_invite_url or "")

    @property
    def verification_code(self) -> str:
        return decrypt_secret(self.encrypted_verification_code or "")

    def set_invite_url(self, value: str) -> None:
        self.encrypted_invite_url = encrypt_secret(value) if value else None

    def set_verification_code(self, value: str) -> None:
        self.encrypted_verification_code = encrypt_secret(value) if value else None

    def clear_sensitive_fields(self) -> None:
        self.encrypted_invite_url = None
        self.encrypted_verification_code = None


class CodexInviteEvent(db.Model):
    __tablename__ = "codex_invite_events"
    __table_args__ = (
        db.Index("ix_codex_invite_events_task_created", "task_id", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(
        db.String(36),
        db.ForeignKey("codex_invite_tasks.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    action = db.Column(db.String(80), nullable=False)
    status = db.Column(db.String(40), nullable=False, default="info")
    error_code = db.Column(db.String(64), nullable=True)
    message = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    task = db.relationship(
        "CodexInviteTask",
        backref=db.backref("events", lazy=True, cascade="all, delete-orphan"),
    )
    user = db.relationship("User", foreign_keys=[user_id])


class GatewayUpstream(db.Model):
    __tablename__ = "gateway_upstreams"

    id = db.Column(db.Integer, primary_key=True)
    display_name = db.Column(db.String(120), nullable=False, unique=True, index=True)
    base_url = db.Column(db.String(500), nullable=False)
    encrypted_api_key = db.Column(db.Text, nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=True, index=True)
    consecutive_failures = db.Column(db.Integer, nullable=False, default=0)
    circuit_open_until = db.Column(db.DateTime, nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, onupdate=datetime.utcnow)

    @property
    def api_key(self) -> str:
        return decrypt_gateway_secret(self.encrypted_api_key)

    def set_api_key(self, value: str) -> None:
        self.encrypted_api_key = encrypt_gateway_secret(value)


class GatewayRoute(db.Model):
    __tablename__ = "gateway_routes"
    __table_args__ = (db.UniqueConstraint("public_model", name="uq_gateway_route_public_model"),)

    id = db.Column(db.Integer, primary_key=True)
    public_model = db.Column(db.String(160), nullable=False, index=True)
    upstream_model = db.Column(db.String(160), nullable=False)
    upstream_id = db.Column(db.Integer, db.ForeignKey("gateway_upstreams.id", ondelete="CASCADE"), nullable=False, index=True)
    enabled = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, onupdate=datetime.utcnow)

    upstream = db.relationship("GatewayUpstream", foreign_keys=[upstream_id])


class GatewayAPIKey(db.Model):
    __tablename__ = "gateway_api_keys"

    id = db.Column(db.Integer, primary_key=True)
    label = db.Column(db.String(120), nullable=False)
    secret_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    key_prefix = db.Column(db.String(24), nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=True, index=True)
    requests_per_minute = db.Column(db.Integer, nullable=False, default=30)
    allowed_models_json = db.Column(db.Text, nullable=False, default="[]")
    daily_token_limit = db.Column(db.Integer, nullable=True)
    monthly_token_limit = db.Column(db.Integer, nullable=True)
    expires_at = db.Column(db.DateTime, nullable=True, index=True)
    last_used_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class GatewayRateWindow(db.Model):
    __tablename__ = "gateway_rate_windows"
    __table_args__ = (db.UniqueConstraint("api_key_id", "window_start", name="uq_gateway_rate_window"),)

    id = db.Column(db.Integer, primary_key=True)
    api_key_id = db.Column(db.Integer, db.ForeignKey("gateway_api_keys.id", ondelete="CASCADE"), nullable=False, index=True)
    window_start = db.Column(db.DateTime, nullable=False, index=True)
    request_count = db.Column(db.Integer, nullable=False, default=0)


class GatewayUsage(db.Model):
    __tablename__ = "gateway_usage"

    id = db.Column(db.Integer, primary_key=True)
    api_key_id = db.Column(db.Integer, db.ForeignKey("gateway_api_keys.id", ondelete="SET NULL"), nullable=True, index=True)
    upstream_id = db.Column(db.Integer, db.ForeignKey("gateway_upstreams.id", ondelete="SET NULL"), nullable=True, index=True)
    public_model = db.Column(db.String(160), nullable=False)
    status_code = db.Column(db.Integer, nullable=False)
    prompt_tokens = db.Column(db.Integer, nullable=False, default=0)
    completion_tokens = db.Column(db.Integer, nullable=False, default=0)
    total_tokens = db.Column(db.Integer, nullable=False, default=0)
    latency_ms = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    api_key = db.relationship("GatewayAPIKey", foreign_keys=[api_key_id])
    upstream = db.relationship("GatewayUpstream", foreign_keys=[upstream_id])


def select_accessible_emails(actor: User, requested_ids) -> list[EmailConfig]:
    """Resolve only email IDs the acting administrator can actually access."""
    requested = {str(value) for value in (requested_ids or [])}
    if not requested:
        return []
    accessible = {
        str(email.id): email
        for email in actor.get_accessible_emails()
    }
    if requested - accessible.keys():
        raise ValueError("邮箱编号无效或超出授权范围。")
    return [
        accessible[email_id]
        for email_id in sorted(requested)
        if email_id in accessible
    ]


class AuditLog(db.Model):
    __tablename__ = "audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    requested_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    email_config_id = db.Column(db.Integer, db.ForeignKey("email_configs.id"), nullable=True, index=True)
    action = db.Column(db.String(80), nullable=False, default="fetch_code")
    status = db.Column(db.String(40), nullable=False, default="info")
    reason_code = db.Column(db.String(40), nullable=True)
    module = db.Column(db.String(40), nullable=True, index=True)
    target_object = db.Column(db.String(160), nullable=True)
    message = db.Column(db.Text, nullable=True)
    ip_address = db.Column(db.String(80), nullable=True)
    device = db.Column(db.Text, nullable=True)
    visible_to_admin = db.Column(db.Boolean, default=True, nullable=False)

    # Immutable event ownership; NULL marks pre-instrumentation/untrusted history.
    history_owner_id = db.Column(db.Integer, nullable=True, index=True)
    history_email_owner_id = db.Column(db.Integer, nullable=True)
    history_user_id = db.Column(db.Integer, nullable=True)
    history_email_id = db.Column(db.Integer, nullable=True)
    history_scoped = db.Column(db.Boolean, nullable=False, default=False)

    user = db.relationship("User", foreign_keys=[user_id])
    email_config = db.relationship("EmailConfig", foreign_keys=[email_config_id])


class AuditHistoryCoverage(db.Model):
    __tablename__ = "audit_history_coverage"
    id = db.Column(db.Integer, primary_key=True)
    started_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class AuditHistoryStat(db.Model):
    """Count-only Beijing monthly rollups, with immutable IDs (no foreign keys)."""
    __tablename__ = "audit_history_stats"
    stat_date = db.Column(db.Date, primary_key=True)
    owner_id = db.Column(db.Integer, primary_key=True, default=0)
    email_owner_id = db.Column(db.Integer, primary_key=True, default=0)
    user_id = db.Column(db.Integer, primary_key=True, default=0)
    email_id = db.Column(db.Integer, primary_key=True, default=0)
    visible = db.Column(db.Boolean, primary_key=True, default=False)
    scoped = db.Column(db.Boolean, primary_key=True, default=False)
    action = db.Column(db.String(80), primary_key=True)
    status = db.Column(db.String(40), primary_key=True)
    count = db.Column(db.Integer, nullable=False, default=0)


class AuditDailyStat(db.Model):
    __tablename__ = "audit_daily_stats"

    stat_date = db.Column(db.Date, primary_key=True)
    username = db.Column(db.String(80), primary_key=True)
    action = db.Column(db.String(80), primary_key=True)
    status = db.Column(db.String(40), primary_key=True)
    count = db.Column(db.Integer, nullable=False, default=0)
    history_count = db.Column(db.Integer, nullable=False, default=0)


class FetchFailureAlertState(db.Model):
    __tablename__ = "fetch_failure_alert_states"
    __table_args__ = (
        db.UniqueConstraint("user_id", "email_config_id", name="uq_fetch_failure_alert_user_email"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    email_config_id = db.Column(
        db.Integer,
        db.ForeignKey("email_configs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    consecutive_failures = db.Column(db.Integer, nullable=False, default=0)
    window_started_at = db.Column(db.DateTime, nullable=True)
    last_failure_at = db.Column(db.DateTime, nullable=True)
    last_failure_status = db.Column(db.String(40), nullable=True)
    last_alert_at = db.Column(db.DateTime, nullable=True)


class UserFetchFailureState(db.Model):
    """A failure streak follows the user, including requests to different mailboxes."""
    __tablename__ = "user_fetch_failure_states"
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    consecutive_failures = db.Column(db.Integer, nullable=False, default=0)
    last_failure_at = db.Column(db.DateTime, nullable=True)
    last_alert_at = db.Column(db.DateTime, nullable=True)


class FetchAlertDelivery(db.Model):
    """Durable per-recipient outbox; payloads contain no credentials or raw errors."""
    __tablename__ = "fetch_alert_deliveries"
    __table_args__ = (
        db.UniqueConstraint("event_id", "recipient", name="uq_fetch_alert_recipient"),
        db.Index("ix_fetch_alert_delivery_status_next", "status", "next_attempt_at"),
    )
    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.String(36), nullable=False, index=True)
    recipient = db.Column(db.String(255), nullable=False)
    payload = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    next_attempt_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    claimed_at = db.Column(db.DateTime, nullable=True)
    claim_token = db.Column(db.String(36), nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.String(80), nullable=True)


class MaintenanceRun(db.Model):
    __tablename__ = "maintenance_runs"

    id = db.Column(db.Integer, primary_key=True)
    started_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    trigger = db.Column(db.String(20), nullable=False, default="schedule")
    status = db.Column(db.String(20), nullable=False, default="running", index=True)
    stage = db.Column(db.String(40), nullable=False, default="starting")
    archived_log_count = db.Column(db.Integer, nullable=False, default=0)
    scrubbed_user_count = db.Column(db.Integer, nullable=False, default=0)
    backup_repository = db.Column(db.String(255), nullable=True)
    backup_path = db.Column(db.String(512), nullable=True)
    backup_profile = db.Column(db.String(40), nullable=True)
    backup_counts = db.Column(db.Text, nullable=True)
    error_summary = db.Column(db.String(500), nullable=True)

    @property
    def status_label(self):
        return {"running": "运行中", "success": "正常", "warning": "有警告", "failed": "失败"}.get(self.status, self.status)

    @property
    def trigger_label(self):
        return {
            "schedule": "每日自动",
            "manual": "手动执行",
            "daily_cleanup": "每日清理",
            "weekly_backup": "每周备份",
            "manual_cleanup": "手动清理",
            "manual_backup": "手动备份",
            "local_stack_backup": "每日云端加密备份",
            "manual_stack_backup": "手动云端加密备份",
        }.get(self.trigger, self.trigger)

    @property
    def stage_label(self):
        return {
            "starting": "准备",
            "cleanup": "汇总清理",
            "backup": "生成并上传备份",
            "verify": "加密回读校验",
            "retention": "清理旧备份",
            "complete": "已完成",
        }.get(self.stage, self.stage)


def _format_bytes(value: int) -> str:
    size = float(max(value or 0, 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return "0 B"


def get_database_metrics() -> dict:
    if db.engine.dialect.name != "postgresql":
        return {"available": False, "provider": db.engine.dialect.name}

    row = db.session.execute(text("""
        SELECT
            current_database() AS database_name,
            pg_database_size(current_database()) AS database_bytes,
            COALESCE(pg_total_relation_size(to_regclass('users')), 0) AS users_bytes,
            COALESCE(pg_total_relation_size(to_regclass('email_configs')), 0) AS emails_bytes,
            COALESCE(pg_total_relation_size(to_regclass('audit_logs')), 0) AS audit_logs_bytes,
            (COALESCE(pg_total_relation_size(to_regclass('audit_daily_stats')), 0)
             + COALESCE(pg_total_relation_size(to_regclass('audit_history_stats')), 0)) AS daily_stats_bytes,
            (SELECT COUNT(*) FROM pg_stat_activity WHERE datname = current_database()) AS connection_count
    """)).mappings().one()
    limit_mb = _int_env("DATABASE_STORAGE_LIMIT_MB", 512)
    limit_bytes = limit_mb * 1024 * 1024
    database_bytes = int(row["database_bytes"] or 0)
    percent = round(database_bytes * 100 / limit_bytes, 2) if limit_bytes else 0
    if percent >= 90:
        level, message = "red", "容量接近上限，请尽快升级或清理数据"
    elif percent >= 70:
        level, message = "yellow", "容量使用偏高，建议持续观察"
    else:
        level, message = "green", "数据库容量充足"
    return {
        "available": True,
        "provider": "postgresql",
        "database_name": row["database_name"],
        "collected_at": datetime.utcnow(),
        "database_bytes": database_bytes,
        "database_size": _format_bytes(database_bytes),
        "limit_mb": limit_mb,
        "limit_size": _format_bytes(limit_bytes),
        "percent": percent,
        "bar_percent": min(percent, 100),
        "level": level,
        "message": message,
        "connection_count": int(row["connection_count"] or 0),
        "tables": [
            {"label": "用户表", "size": _format_bytes(int(row["users_bytes"] or 0))},
            {"label": "邮箱配置", "size": _format_bytes(int(row["emails_bytes"] or 0))},
            {"label": "最近审计明细", "size": _format_bytes(int(row["audit_logs_bytes"] or 0))},
            {"label": "长期汇总统计", "size": _format_bytes(int(row["daily_stats_bytes"] or 0))},
        ],
    }


class LogManager:
    NON_MAIL_ACTION_PREFIXES = ("meeting_", "qq_", "formula_", "secretary_", "gateway_", "quota_reset_")
    NON_MAIL_EXACT_ACTIONS = (
        "team_handoff",
        "member_roster_import",
        "permission_template",
        "oauth_start",
        "notification_retry",
        "notifications_pause",
        "series_shift",
        "bulk_cancel",
        "smtp_check",
        "mail_alert",
        "verify",
        "provider_success",
        "complete_onboarding",
        "personal_mail_bind",
        "personal_meeting_bind",
        "user_signup",
        "login_failed",
        "team_join_cancel",
        "team_admin_signup",
        "team_admin_resubmit",
        "team_admin_upgrade_request",
    )

    @staticmethod
    def mail_only_filter(query):
        for prefix in LogManager.NON_MAIL_ACTION_PREFIXES:
            query = query.filter(~AuditLog.action.like(prefix + "%"))
        return query.filter(~AuditLog.action.in_(LogManager.NON_MAIL_EXACT_ACTIONS))

    @staticmethod
    def visible_query(actor):
        query = AuditLog.query
        if actor and actor.is_system_admin:
            return query
        system_ids = db.session.query(User.id).filter(
            (User.role == "system_admin") | (User.username == SYSTEM_ADMIN_USERNAME)
        )
        # Older permission events used the target's ID instead of the actor's.
        # Their provenance cannot be reliably recovered, so hide them fail-closed.
        return query.filter(
            AuditLog.visible_to_admin.is_(True),
            AuditLog.user_id.isnot(None),
            ~AuditLog.user_id.in_(system_ids),
            ~AuditLog.action.in_(["permission_grant", "permission_revoke"]),
        )

    @staticmethod
    def add_log(user, email_config=None, status="info", message="", action="fetch_code", ip_address=None, device=None, visible_to_admin=True, reason_code=None, commit=True, module=None, target_object=None):
        from audit_catalog import infer_module, sanitize_audit_text

        visible_to_admin = visible_to_admin and not (user and user.is_system_admin)
        resolved_module = (module or infer_module(action))[:40]
        resolved_target = sanitize_audit_text(
            target_object or (f"邮箱:{email_config.display_name}" if email_config else ""),
            max_len=160,
        ) or None
        sanitized_message = sanitize_audit_text(message, max_len=500)
        log = AuditLog(
            user=user,
            email_config=email_config,
            action=action,
            status=status,
            module=resolved_module,
            target_object=resolved_target,
            message=sanitized_message,
            ip_address=ip_address,
            device=device,
            visible_to_admin=visible_to_admin,
        )
        log.history_owner_id = (user.id if user.is_admin else user.parent_admin_id) if user else None
        log.history_email_owner_id = email_config.owner_admin_id if email_config else None
        log.history_user_id = user.id if user else None
        log.history_email_id = email_config.id if email_config else None
        log.history_scoped = True
        log.reason_code = reason_code
        db.session.add(log)
        if commit:
            db.session.commit()
        return log

    @staticmethod
    def archive_and_prune_logs() -> dict:
        """Aggregate eligible audit details and delete them atomically."""
        retention_days = _int_env("AUDIT_LOG_RETENTION_DAYS", DEFAULT_AUDIT_LOG_RETENTION_DAYS)
        max_rows = _int_env("AUDIT_LOG_MAX_ROWS", DEFAULT_AUDIT_LOG_MAX_ROWS)
        batch_size = _int_env("AUDIT_LOG_PRUNE_BATCH_SIZE", 5000, minimum=1)
        cutoff = datetime.utcnow() - timedelta(days=retention_days)
        try:
            if db.engine.dialect.name == "postgresql":
                lock_acquired = bool(db.session.execute(
                    text("SELECT pg_try_advisory_xact_lock(:lock_id)"),
                    {"lock_id": AUDIT_PRUNE_LOCK_ID},
                ).scalar())
                if not lock_acquired:
                    return {"archived_log_count": 0, "scrubbed_user_count": 0, "lock_skipped": True}

            def archive_batch(query, limit: int) -> int:
                candidate_ids = [
                    row.id for row in query.with_entities(AuditLog.id)
                    .order_by(AuditLog.requested_at.asc(), AuditLog.id.asc())
                    .limit(limit).all()
                ]
                if not candidate_ids:
                    return 0
                rows = db.session.query(
                    func.date(AuditLog.requested_at),
                    func.coalesce(User.username, "<deleted>"),
                    AuditLog.action,
                    AuditLog.status,
                    func.count(AuditLog.id),
                ).outerjoin(User, User.id == AuditLog.user_id).filter(
                    AuditLog.id.in_(candidate_ids)
                ).group_by(
                    func.date(AuditLog.requested_at),
                    User.username,
                    AuditLog.action,
                    AuditLog.status,
                ).all()
                def increment_rollups(model, values, counters):
                    # Small multi-row upserts avoid per-user SELECT/UPDATE pairs
                    # and stay below PostgreSQL/SQLite parameter limits.
                    from sqlalchemy.dialects.postgresql import insert as pg_insert
                    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
                    insert = pg_insert if db.engine.dialect.name == "postgresql" else sqlite_insert
                    for offset in range(0, len(values), 200):
                        stmt = insert(model).values(values[offset:offset + 200])
                        db.session.execute(stmt.on_conflict_do_update(
                            index_elements=[column.name for column in model.__table__.primary_key],
                            set_={name: model.__table__.c[name] + stmt.excluded[name] for name in counters}))

                daily_values = []
                for raw_date, username, action, status, count in rows:
                    stat_date = raw_date if isinstance(raw_date, date) else date.fromisoformat(str(raw_date))
                    daily_values.append(dict(stat_date=stat_date, username=username, action=action,
                        status=status, count=int(count), history_count=int(count)))
                increment_rollups(AuditDailyStat, daily_values, ("count", "history_count"))
                # Only the exact rows deleted below are rolled up. Both writes and
                # deletion share one transaction, so retries cannot double count.
                local_day = (func.date(func.date_trunc("month", AuditLog.requested_at + text("INTERVAL '8 hours'")))
                             if db.engine.dialect.name == "postgresql"
                             else func.date(AuditLog.requested_at, "+8 hours", "start of month"))
                dimensions = [local_day, func.coalesce(AuditLog.history_owner_id, 0),
                    func.coalesce(AuditLog.history_email_owner_id, 0),
                    func.coalesce(AuditLog.history_user_id, AuditLog.user_id, 0),
                    func.coalesce(AuditLog.history_email_id, AuditLog.email_config_id, 0),
                    AuditLog.visible_to_admin, AuditLog.history_scoped, AuditLog.action, AuditLog.status]
                history_values = []
                for row in db.session.query(*dimensions, func.count(AuditLog.id)).filter(
                        AuditLog.id.in_(candidate_ids)).group_by(*dimensions).all():
                    key = list(row[:-1])
                    key[0] = key[0] if isinstance(key[0], date) else date.fromisoformat(str(key[0]))
                    history_values.append(dict(zip(
                        ("stat_date", "owner_id", "email_owner_id", "user_id", "email_id", "visible", "scoped", "action", "status"), key)))
                    history_values[-1]["count"] = int(row[-1])
                increment_rollups(AuditHistoryStat, history_values, ("count",))
                archived = AuditLog.query.filter(
                    AuditLog.id.in_(candidate_ids)
                ).delete(synchronize_session=False)
                db.session.flush()
                db.session.expire_all()
                return int(archived)

            archived = 0
            while True:
                count = archive_batch(
                    AuditLog.query.filter(AuditLog.requested_at < cutoff),
                    batch_size,
                )
                archived += count
                if count < batch_size:
                    break

            while True:
                overflow = max(0, AuditLog.query.count() - max_rows)
                if overflow <= 0:
                    break
                count = archive_batch(AuditLog.query, min(batch_size, overflow))
                archived += count
                if count <= 0:
                    break

            scrubbed = User.query.filter(
                User.last_login.isnot(None),
                User.last_login < cutoff,
                (User.last_ip.isnot(None) | User.last_device.isnot(None)),
            ).update(
                {User.last_ip: None, User.last_device: None},
                synchronize_session=False,
            )
            FetchAlertDelivery.query.filter(
                (FetchAlertDelivery.status == "sent") | (FetchAlertDelivery.attempts >= 3),
                FetchAlertDelivery.next_attempt_at < cutoff,
            ).delete(synchronize_session=False)
            db.session.commit()
            return {
                "archived_log_count": int(archived),
                "scrubbed_user_count": int(scrubbed),
                "lock_skipped": False,
            }
        except Exception:
            db.session.rollback()
            raise

    @staticmethod
    def get_daily_stats(current_user=None, days: int | None = None):
        # Legacy rollups discarded actor and visibility; only system admins can
        # inspect them without exposing private operations through totals.
        if current_user and not current_user.is_system_admin:
            return []
        query = AuditDailyStat.query.order_by(
            AuditDailyStat.stat_date.desc(), AuditDailyStat.username.asc()
        )
        if current_user and not current_user.is_system_admin:
            usernames = [current_user.username]
            if current_user.is_admin:
                usernames.extend(user.username for user in current_user.get_managed_users())
            query = query.filter(AuditDailyStat.username.in_(usernames))
        if days is not None:
            query = query.filter(
                AuditDailyStat.stat_date >= date.today() - timedelta(days=days - 1)
            )
        return query.all()

    @staticmethod
    def get_logs(current_user=None, limit=100):
        query = LogManager.visible_query(current_user).order_by(AuditLog.requested_at.desc())
        if current_user and current_user.username != SYSTEM_ADMIN_USERNAME:
            query = query.filter(~AuditLog.action.like("gateway_%"))
        if current_user and not current_user.is_system_admin:
            query = query.filter(AuditLog.visible_to_admin.is_(True))
            if current_user.is_admin:
                owned_user_ids = [user.id for user in current_user.get_managed_users()]
                query = query.filter((AuditLog.user_id == current_user.id) | (AuditLog.user_id.in_(owned_user_ids)))
            else:
                query = query.filter(AuditLog.user_id == current_user.id)
        if limit is not None:
            query = query.limit(limit)
        return query.all()

    @staticmethod
    def get_recent_activity_summary(current_user=None, days: int = 30, scope_admin_id=None) -> dict:
        """Return a live, decision-oriented summary instead of archive-only dates."""
        cutoff = datetime.utcnow() - timedelta(days=max(days, 1) - 1)
        query = LogManager.mail_only_filter(LogManager.visible_query(current_user)).filter(AuditLog.requested_at >= cutoff)
        if current_user and not current_user.is_system_admin:
            query = query.filter(AuditLog.visible_to_admin.is_(True))
            if current_user.is_admin:
                owner_ids = current_user.managed_owner_ids()
                user_ids = db.session.query(User.id).filter(User.id.in_(owner_ids) | User.parent_admin_id.in_(owner_ids))
                query = query.filter(AuditLog.user_id.in_(user_ids))
            else:
                query = query.filter(AuditLog.user_id == current_user.id)
        if scope_admin_id is not None:
            scope_ids = db.session.query(User.id).filter((User.id == scope_admin_id) | (User.parent_admin_id == scope_admin_id))
            query = query.filter(AuditLog.user_id.in_(scope_ids))
        total, successful, failures, warnings, active_days, latest_at = query.with_entities(
            db.func.count(AuditLog.id),
            db.func.sum(db.case((AuditLog.status == "success", 1), else_=0)),
            db.func.sum(db.case((AuditLog.status.in_(("error", "failed", "timeout")), 1), else_=0)),
            db.func.sum(db.case(((AuditLog.status == "warning") | (AuditLog.action == "login_anomaly"), 1), else_=0)),
            db.func.count(db.func.distinct(db.func.date(AuditLog.requested_at))),
            db.func.max(AuditLog.requested_at),
        ).one()
        return {
            "days": days,
            "total": int(total or 0),
            "success": int(successful or 0),
            "failures": int(failures or 0),
            "warnings": int(warnings or 0),
            "active_days": int(active_days or 0),
            "latest_at": latest_at,
        }



class DBProxy:
    def get_user(self, user_id):
        return db.session.get(User, int(user_id)) if user_id else None

    def get_user_by_username(self, username):
        return User.query.filter_by(username=str(username).strip()).first()

    def get_email(self, email_id):
        return db.session.get(EmailConfig, int(email_id)) if email_id else None

    def get_all_emails(self):
        return EmailConfig.query.order_by(EmailConfig.id).all()

    def get_all_users(self):
        return User.query.order_by(User.role.desc(), User.username.asc()).all()


db_proxy = DBProxy()


def normalize_database_url(url: str | None) -> str:
    if not url:
        return "sqlite:///site.db"
    if url.startswith("postgresql+psycopg://"):
        return url.replace("postgresql+psycopg://", "postgresql+psycopg2://", 1)
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql://", 1)
    return url


def init_app_database(app):
    app.config["SQLALCHEMY_DATABASE_URI"] = normalize_database_url(os.environ.get("DATABASE_URL"))
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_pre_ping": True,
        "pool_recycle": _int_env("DATABASE_POOL_RECYCLE_SECONDS", 300),
        "hide_parameters": True,
    }
    if app.config["SQLALCHEMY_DATABASE_URI"].startswith("postgresql"):
        # Stay within Render/Neon free-tier connection limits while retaining
        # one spare connection for a concurrent fetch request.
        app.config["SQLALCHEMY_ENGINE_OPTIONS"].update(
            {"pool_size": 3, "max_overflow": 1, "pool_timeout": 15,
             "connect_args": {"connect_timeout": 10, "options":
                '-c statement_timeout=' + str(min(120000, _int_env('DATABASE_STATEMENT_TIMEOUT_MS', 30000))) +
                ' -c lock_timeout=' + str(min(30000, _int_env('DATABASE_LOCK_TIMEOUT_MS', 5000)))}}
        )
    db.init_app(app)
    with app.app_context():
        if (
            db.engine.dialect.name == "postgresql"
            and os.environ.get("SKIP_STARTUP_SCHEMA_MIGRATIONS", "").strip().lower() in {"1", "true", "yes"}
        ):
            return
        last_error = None
        for attempt in range(2):
            try:
                db.create_all()
                ensure_schema_migrations()
                seed_from_config()
                return
            except Exception as exc:
                db.session.rollback()
                last_error = exc
                if attempt == 0:
                    time.sleep(2)
        raise last_error


def ensure_schema_migrations():
    inspector = inspect(db.engine)
    if "users" not in inspector.get_table_names():
        return
    ExtractionRateWindow.__table__.create(db.engine, checkfirst=True)
    MeetingAccess.__table__.create(db.engine, checkfirst=True)
    MeetingAuthAccess.__table__.create(db.engine, checkfirst=True)
    MeetingSeries.__table__.create(db.engine, checkfirst=True)
    MeetingBooking.__table__.create(db.engine, checkfirst=True)
    MeetingChange.__table__.create(db.engine, checkfirst=True)
    MeetingRecipient.__table__.create(db.engine, checkfirst=True)
    MeetingPreference.__table__.create(db.engine, checkfirst=True)
    MeetingSettings.__table__.create(db.engine, checkfirst=True)
    MeetingNotification.__table__.create(db.engine, checkfirst=True)
    QQUserBinding.__table__.create(db.engine, checkfirst=True)
    MeetingContact.__table__.create(db.engine, checkfirst=True)
    MeetingContactLink.__table__.create(db.engine, checkfirst=True)
    QQAssistantSession.__table__.create(db.engine, checkfirst=True)
    QQActionRequest.__table__.create(db.engine, checkfirst=True)
    QQNotificationDelivery.__table__.create(db.engine, checkfirst=True)
    SecretaryMemo.__table__.create(db.engine, checkfirst=True)
    SecretaryPreference.__table__.create(db.engine, checkfirst=True)
    RuntimeControl.__table__.create(db.engine, checkfirst=True)
    SecretaryDelivery.__table__.create(db.engine, checkfirst=True)
    AccountActivation.__table__.create(db.engine, checkfirst=True)
    SecretaryRequest.__table__.create(db.engine, checkfirst=True)
    TeamAdminApplication.__table__.create(db.engine, checkfirst=True)
    TeamOnboardingState.__table__.create(db.engine, checkfirst=True)
    MeetingCredential.__table__.create(db.engine, checkfirst=True)
    TeamInviteCode.__table__.create(db.engine, checkfirst=True)
    UserPermission.__table__.create(db.engine, checkfirst=True)
    FormulaHistory.__table__.create(db.engine, checkfirst=True)
    TeamJoinRequest.__table__.create(db.engine, checkfirst=True)
    ChannelBinding.__table__.create(db.engine, checkfirst=True)
    ChannelBindingCode.__table__.create(db.engine, checkfirst=True)
    AssistantConversation.__table__.create(db.engine, checkfirst=True)
    AssistantMessage.__table__.create(db.engine, checkfirst=True)
    AssistantActionRequest.__table__.create(db.engine, checkfirst=True)
    WebPushSubscription.__table__.create(db.engine, checkfirst=True)
    InAppNotification.__table__.create(db.engine, checkfirst=True)
    BotChannelConfig.__table__.create(db.engine, checkfirst=True)
    AssistantUsageDaily.__table__.create(db.engine, checkfirst=True)
    meeting_column_types = {
        'users': {
            'formula_daily_limit': 'INTEGER NULL',
            'extraction_disabled_until': 'TIMESTAMP NULL',
            'extraction_rate_limit_enabled': 'BOOLEAN NOT NULL DEFAULT FALSE',
            'chatgpt_single_email': 'BOOLEAN NOT NULL DEFAULT FALSE',
            'chatgpt_login_email_id': 'INTEGER NULL',
            'chatgpt_login_email_until': 'TIMESTAMP NULL',
            'account_status': "VARCHAR(24) NOT NULL DEFAULT 'active'",
            'registration_source': "VARCHAR(24) NOT NULL DEFAULT 'legacy'",
            'joined_via_invite_id': 'INTEGER NULL',
            'joined_via_invite_label': 'VARCHAR(60) NULL',
            'joined_team_at': 'TIMESTAMP NULL',
            'onboarding_completed_at': 'TIMESTAMP NULL',
            'admin_note': 'VARCHAR(500) NULL',
        },
        'team_invite_codes': {
            'encrypted_code': 'TEXT NULL',
            'label': "VARCHAR(60) NOT NULL DEFAULT '默认邀请码'",
            'approval_mode': "VARCHAR(16) NOT NULL DEFAULT 'direct'",
            'preset_key': 'VARCHAR(32) NULL',
            'permissions_json': "TEXT NOT NULL DEFAULT '{}'",
            'updated_at': 'TIMESTAMP NULL',
            'deleted_at': 'TIMESTAMP NULL',
        },
        'team_join_requests': {
            'invite_label_snapshot': 'VARCHAR(60) NULL',
            'requested_permissions_json': 'TEXT NULL',
            'approved_permissions_json': 'TEXT NULL',
        },
        'email_configs': {
            'owner_scope': "VARCHAR(16) NOT NULL DEFAULT 'team'",
            'owner_user_id': 'INTEGER NULL',
            'pop_host': "VARCHAR(120) NOT NULL DEFAULT 'pop.qq.com'",
            'pop_port': 'INTEGER NOT NULL DEFAULT 995',
            'health_status': "VARCHAR(20) NOT NULL DEFAULT 'untested'",
            'last_error_code': 'VARCHAR(64) NULL',
            'last_tested_at': 'TIMESTAMP NULL',
        },
        "secretary_memos": {"web_request_id": "VARCHAR(64) NULL", "web_payload_hash": "VARCHAR(64) NULL",
            'priority': "VARCHAR(12) NOT NULL DEFAULT 'normal'", 'deadline_at': 'TIMESTAMP NULL',
            'archived_from': 'VARCHAR(16) NULL', 'reminder_version': 'VARCHAR(64) NULL',
            'reminder_suppressed': 'BOOLEAN NOT NULL DEFAULT FALSE', 'revision': 'INTEGER NOT NULL DEFAULT 1',
            'repeat_json':'TEXT NULL','repeat_next_at':'TIMESTAMP NULL',
            'repeat_parent_id':'INTEGER NULL REFERENCES secretary_memos(id) ON DELETE CASCADE',
            'repeat_occurrence_at':'TIMESTAMP NULL', 'completion_source':'VARCHAR(12) NULL',
            'auto_completed_at':'TIMESTAMP NULL'},
        "secretary_preferences": {
            "enabled": "BOOLEAN NOT NULL DEFAULT TRUE", "qq_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
            "email_enabled": "BOOLEAN NOT NULL DEFAULT TRUE", "meeting_reminders_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
            "meeting_reminder_minutes": "INTEGER NOT NULL DEFAULT 10",
            'quiet_enabled':'BOOLEAN NOT NULL DEFAULT FALSE', 'quiet_start':"VARCHAR(5) NOT NULL DEFAULT '22:00'",
            'quiet_end':"VARCHAR(5) NOT NULL DEFAULT '07:00'", 'work_hours_only':'BOOLEAN NOT NULL DEFAULT FALSE',
            'work_start':"VARCHAR(5) NOT NULL DEFAULT '09:00'", 'work_end':"VARCHAR(5) NOT NULL DEFAULT '18:00'",
            'work_days':"VARCHAR(20) NOT NULL DEFAULT '0,1,2,3,4'", 'notification_interval_minutes':'INTEGER NOT NULL DEFAULT 0',
            'notification_not_before':'TIMESTAMP NULL',
            'web_push_enabled': 'BOOLEAN NOT NULL DEFAULT TRUE',
            'in_app_enabled': 'BOOLEAN NOT NULL DEFAULT TRUE',
            'preferred_notify_channel': "VARCHAR(16) NOT NULL DEFAULT 'auto'",
        },
        "secretary_deliveries": {
            "binding_id": "INTEGER NULL REFERENCES qq_user_bindings(id) ON DELETE SET NULL",
            "memo_id": "INTEGER NULL REFERENCES secretary_memos(id) ON DELETE SET NULL",
            "source_version": "VARCHAR(64) NULL", "expires_at": "TIMESTAMP NULL",
            "email_attempts": "INTEGER NOT NULL DEFAULT 0",
        },
        "meeting_bookings": {
            "archived_at": "TIMESTAMP NULL",
            "claim_token": "VARCHAR(36) NULL", "invocation_started_at": "TIMESTAMP NULL",
            "cancel_requested": "BOOLEAN NOT NULL DEFAULT FALSE", "remote_subject": "VARCHAR(240) NULL",
            "series_id": "INTEGER NULL", "kind": "VARCHAR(20) NOT NULL DEFAULT 'scheduled'",
            "reminder_minutes": "INTEGER NOT NULL DEFAULT 30", "revision": "INTEGER NOT NULL DEFAULT 1",
            "verify_attempts": "INTEGER NOT NULL DEFAULT 0", "verified_at": "TIMESTAMP NULL",
            "hidden_at": "TIMESTAMP NULL", "previous_start_time": "TIMESTAMP NULL", "previous_end_time": "TIMESTAMP NULL",
            "credential_id": "INTEGER NULL",
        },
        "meeting_notifications": {"snapshot_json": "TEXT NULL", "http_payload_json": "TEXT NULL", "mail_provider": "VARCHAR(16) NULL", "delivery_key": "VARCHAR(36) NULL", "first_attempt_at": "TIMESTAMP NULL", "provider_message_id": "VARCHAR(255) NULL"},
        "meeting_settings": {"encrypted_cli_config": "TEXT NULL", "risk_policy_version": "INTEGER NOT NULL DEFAULT 0", "risk_cooldown_seconds": "INTEGER NOT NULL DEFAULT 5", "daily_create_limit": "INTEGER NOT NULL DEFAULT 100", "user_daily_create_limit": "INTEGER NOT NULL DEFAULT 10"},
        "meeting_credentials": {
            "open_id": "VARCHAR(120) NULL",
            "is_default": "BOOLEAN NOT NULL DEFAULT TRUE",
            "is_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
            "last_success_at": "TIMESTAMP NULL",
            "last_error_at": "TIMESTAMP NULL",
            "last_error_message": "VARCHAR(255) NULL",
            "consecutive_failures": "INTEGER NOT NULL DEFAULT 0",
            "rate_limited_until": "TIMESTAMP NULL",
        },
    }
    for table, fields in meeting_column_types.items():
        if table not in inspect(db.engine).get_table_names():
            continue
        existing = {column["name"] for column in inspect(db.engine).get_columns(table)}
        for name, column_type in fields.items():
            if name not in existing:
                # SQLite accepts these forms; PostgreSQL applies the same
                # nullable/default-safe additions without rewriting data.
                db.session.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {column_type}"))
        db.session.commit()
    # Upgrade only the old default profile; preserve administrator custom values.
    db.session.execute(text("UPDATE meeting_settings SET risk_cooldown_seconds = CASE WHEN risk_cooldown_seconds = 8 THEN 5 ELSE risk_cooldown_seconds END, daily_create_limit = CASE WHEN daily_create_limit = 50 THEN 100 ELSE daily_create_limit END, risk_policy_version = 1 WHERE risk_policy_version = 0"))
    db.session.commit()
    existing_tables = set(inspect(db.engine).get_table_names())
    for table_name, index_sql in (
        ("audit_logs", "CREATE INDEX IF NOT EXISTS ix_audit_extraction_user_time ON audit_logs (user_id, requested_at) WHERE action IN ('fetch_code', 'fetch_blocked')"),
        ("secretary_memos", "CREATE UNIQUE INDEX IF NOT EXISTS uq_secretary_memo_web_request ON secretary_memos (user_id, web_request_id)"),
        ("secretary_memos", 'CREATE UNIQUE INDEX IF NOT EXISTS uq_secretary_repeat_occurrence ON secretary_memos (repeat_parent_id, repeat_occurrence_at)'),
        ("secretary_memos", 'CREATE INDEX IF NOT EXISTS ix_secretary_repeat_next ON secretary_memos (repeat_next_at)'),
        ("meeting_bookings", "CREATE INDEX IF NOT EXISTS ix_meeting_owner_history ON meeting_bookings (user_id, hidden_at, start_time)"),
        ("meeting_bookings", "CREATE INDEX IF NOT EXISTS ix_meeting_queue ON meeting_bookings (status, created_at)"),
        ("meeting_notifications", "CREATE INDEX IF NOT EXISTS ix_meeting_mail_due ON meeting_notifications (status, scheduled_at)"),
        ("meeting_notifications", "CREATE INDEX IF NOT EXISTS ix_meeting_qq_due ON meeting_notifications (channel, status, scheduled_at)"),
        ("qq_user_bindings", "CREATE INDEX IF NOT EXISTS ix_qq_binding_account_openid ON qq_user_bindings (account_id, qq_openid)"),
        ("qq_action_requests", "CREATE INDEX IF NOT EXISTS ix_qq_action_pending ON qq_action_requests (binding_id, status, expires_at)"),
        ("meeting_credentials", "CREATE INDEX IF NOT EXISTS ix_meeting_credential_scope ON meeting_credentials (scope_type, scope_id)"),
        ("meeting_credentials", "CREATE UNIQUE INDEX IF NOT EXISTS uq_meeting_credentials_open_id ON meeting_credentials (open_id) WHERE open_id IS NOT NULL"),
        ("meeting_credentials", "CREATE UNIQUE INDEX IF NOT EXISTS uq_meeting_credentials_default_scope ON meeting_credentials (scope_type, scope_id) WHERE is_default = TRUE AND is_enabled = TRUE"),
        ("channel_bindings", "CREATE INDEX IF NOT EXISTS ix_channel_binding_user_status ON channel_bindings (user_id, channel_type, status)"),
        ("channel_binding_codes", "CREATE INDEX IF NOT EXISTS ix_channel_binding_codes_user_status ON channel_binding_codes (user_id, status, expires_at)"),
        ("assistant_conversations", "CREATE INDEX IF NOT EXISTS ix_assistant_conv_user_active ON assistant_conversations (user_id, last_active_at)"),
        ("assistant_messages", "CREATE INDEX IF NOT EXISTS ix_assistant_msg_conv_created ON assistant_messages (conversation_id, created_at)"),
        ("assistant_messages", "CREATE INDEX IF NOT EXISTS ix_assistant_msg_user_ext ON assistant_messages (user_id, channel_type, external_message_id)"),
        ("assistant_action_requests", "CREATE INDEX IF NOT EXISTS ix_assistant_action_pending ON assistant_action_requests (user_id, conversation_id, status, expires_at)"),
        ("web_push_subscriptions", "CREATE INDEX IF NOT EXISTS ix_web_push_sub_user_active ON web_push_subscriptions (user_id, is_active)"),
        ("in_app_notifications", "CREATE INDEX IF NOT EXISTS ix_in_app_notif_user_read_created ON in_app_notifications (user_id, is_read, created_at)"),
        ("bot_channel_configs", "CREATE INDEX IF NOT EXISTS ix_bot_channel_configs_status ON bot_channel_configs (status)"),
        ("assistant_usage_daily", "CREATE INDEX IF NOT EXISTS ix_assistant_usage_date_channel ON assistant_usage_daily (stat_date, channel_type)"),
    ):
        if table_name in existing_tables:
            db.session.execute(text(index_sql))
    db.session.commit()
    meeting_settings_columns = {column["name"] for column in inspect(db.engine).get_columns("meeting_settings")}
    if "encrypted_cli_config" not in meeting_settings_columns:
        db.session.execute(text("ALTER TABLE meeting_settings ADD COLUMN encrypted_cli_config TEXT NULL"))
        db.session.commit()
    additions = {
        "audit_logs": {"reason_code": "VARCHAR(40)", "history_owner_id": "INTEGER", "history_email_owner_id": "INTEGER",
            "history_user_id": "INTEGER", "history_email_id": "INTEGER",
            "history_scoped": "BOOLEAN NOT NULL DEFAULT FALSE",
            "module": "VARCHAR(40)", "target_object": "VARCHAR(160)"},
        "audit_daily_stats": {"history_count": "INTEGER NOT NULL DEFAULT 0"},
    }
    for table, fields in additions.items():
        if table not in inspector.get_table_names():
            continue
        existing = {column["name"] for column in inspector.get_columns(table)}
        for name, sql_type in fields.items():
            if name not in existing:
                db.session.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}"))
    AuditHistoryStat.__table__.create(db.engine, checkfirst=True)
    AuditHistoryCoverage.__table__.create(db.engine, checkfirst=True)
    db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_history_owner_date ON audit_history_stats (owner_id, stat_date)"))
    if "audit_logs" in inspector.get_table_names():
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_audit_history_owner_time ON audit_logs (history_owner_id, requested_at)"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_audit_logs_module_requested_at ON audit_logs (module, requested_at)"))
    if db.session.get(AuditHistoryCoverage, 1) is None:
        db.session.add(AuditHistoryCoverage(id=1))
    db.session.commit()
    # Composite indexes used by the 24-hour and active-user summaries. IF NOT
    # EXISTS keeps startup idempotent on both PostgreSQL and SQLite.
    for statement in (
        "CREATE INDEX IF NOT EXISTS ix_audit_logs_email_time_user ON audit_logs (email_config_id, requested_at, user_id)",
        "CREATE INDEX IF NOT EXISTS ix_audit_logs_user_email_time ON audit_logs (user_id, email_config_id, requested_at)",
        "CREATE INDEX IF NOT EXISTS ix_audit_logs_success_user_time ON audit_logs (user_id, requested_at DESC, id DESC) WHERE action = 'fetch_code' AND status = 'success'",
        "CREATE INDEX IF NOT EXISTS ix_email_configs_owner ON email_configs (owner_admin_id)",
        "CREATE INDEX IF NOT EXISTS ix_users_parent_role_username ON users (parent_admin_id, role, username)",
    ):
        try:
            db.session.execute(text(statement))
        except Exception:
            db.session.rollback()
    db.session.commit()
    columns = {column["name"] for column in inspector.get_columns("users")}
    if "alert_email" not in columns:
        db.session.execute(text("ALTER TABLE users ADD COLUMN alert_email VARCHAR(255) NULL"))
        db.session.commit()
    if "password_notice_shown_at" not in columns:
        column_type = "TIMESTAMP NULL" if db.engine.dialect.name == "postgresql" else "DATETIME NULL"
        db.session.execute(text(f"ALTER TABLE users ADD COLUMN password_notice_shown_at {column_type}"))
        db.session.commit()

    inspector = inspect(db.engine)
    if "codex_outlook_accounts" not in inspector.get_table_names():
        return
    account_columns = {column["name"] for column in inspector.get_columns("codex_outlook_accounts")}
    timestamp_type = "TIMESTAMP NULL" if db.engine.dialect.name == "postgresql" else "DATETIME NULL"
    migrations = {
        "last_error_code": "VARCHAR(64) NULL",
        "consecutive_failures": "INTEGER NOT NULL DEFAULT 0",
        "last_tested_at": timestamp_type,
        "last_success_at": timestamp_type,
        "last_used_at": timestamp_type,
        "last_alerted_at": timestamp_type,
    }
    changed = False
    for column_name, column_type in migrations.items():
        if column_name not in account_columns:
            db.session.execute(text(
                f"ALTER TABLE codex_outlook_accounts ADD COLUMN {column_name} {column_type}"
            ))
            changed = True
    if changed:
        db.session.commit()
    inspector = inspect(db.engine)
    indexes = {item["name"] for item in inspector.get_indexes("codex_outlook_accounts")}
    if "ix_codex_outlook_accounts_last_used_at" not in indexes:
        db.session.execute(text(
            "CREATE INDEX ix_codex_outlook_accounts_last_used_at "
            "ON codex_outlook_accounts (last_used_at)"
        ))
        db.session.commit()


def seed_from_config():
    if User.query.first() is None:
        password = os.environ.get("BOOTSTRAP_SYSTEM_ADMIN_PASSWORD", "")
        if not password:
            if os.environ.get("XIAOAO_LOCAL_SETUP_TOKEN"):
                return
            raise RuntimeError(
                "BOOTSTRAP_SYSTEM_ADMIN_PASSWORD must be set before bootstrapping an empty database"
            )
        user = User(username=SYSTEM_ADMIN_USERNAME, role="system_admin")
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
