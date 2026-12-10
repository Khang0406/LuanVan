"""Self-service account changes confirmed through the current email address."""
from __future__ import annotations

import secrets
import smtplib
from datetime import timedelta
from html import escape

from flask import current_app
from flask_mailman import BadHeaderError, EmailMultiAlternatives
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from app.db import db
from app.models import AccountChangeRequest, User
from app.modules.auth.service import as_utc, hash_token, normalize_email, revoke_user_sessions, utcnow, valid_email


class AccountChangeError(ValueError):
    pass


CHANGE_LABELS = {
    "username": "tên đăng nhập",
    "email": "địa chỉ email",
    "password": "mật khẩu",
}


def request_account_change(user: User, kind: str, value: str, current_password: str, request_ip: str = "") -> tuple[AccountChangeRequest, str]:
    if kind not in CHANGE_LABELS:
        raise AccountChangeError("Loại thay đổi không hợp lệ.")
    user = User.query.filter_by(id=user.id).with_for_update().one()
    if user.status != User.STATUS_ACTIVE or not user.active or not user.email or not user.email_verified_at:
        raise AccountChangeError("Tài khoản cần có email đã xác minh để thay đổi thông tin.")
    if not user.check_password(current_password):
        raise AccountChangeError("Mật khẩu hiện tại không đúng.")

    value = value.strip() if kind != "password" else value
    if kind == "username":
        if not 3 <= len(value) <= 64:
            raise AccountChangeError("Tên đăng nhập phải có từ 3 đến 64 ký tự.")
        if value == user.username:
            raise AccountChangeError("Tên đăng nhập mới trùng tên hiện tại.")
        if User.query.filter(User.username == value, User.id != user.id).first():
            raise AccountChangeError("Tên đăng nhập đã được sử dụng.")
    elif kind == "email":
        value = normalize_email(value)
        if not valid_email(value):
            raise AccountChangeError("Địa chỉ email mới không hợp lệ.")
        if value == user.email:
            raise AccountChangeError("Email mới trùng email hiện tại.")
        if User.query.filter(User.email == value, User.id != user.id).first():
            raise AccountChangeError("Email đã được sử dụng.")
    else:
        if len(value) < 8:
            raise AccountChangeError("Mật khẩu mới phải có ít nhất 8 ký tự.")
        if user.check_password(value):
            raise AccountChangeError("Mật khẩu mới phải khác mật khẩu hiện tại.")

    now = utcnow()
    latest = AccountChangeRequest.query.filter_by(user_id=user.id).order_by(AccountChangeRequest.created_at.desc()).first()
    if latest and (now - as_utc(latest.created_at)).total_seconds() < 60:
        raise AccountChangeError("Vui lòng chờ 60 giây trước khi gửi yêu cầu khác.")
    if AccountChangeRequest.query.filter(
        AccountChangeRequest.user_id == user.id,
        AccountChangeRequest.created_at >= now - timedelta(hours=1),
    ).count() >= 5:
        raise AccountChangeError("Bạn đã gửi quá nhiều yêu cầu. Hãy thử lại sau một giờ.")

    raw_token = secrets.token_urlsafe(32)
    ttl = int(current_app.config.get("ACCOUNT_CHANGE_TOKEN_TTL_SECONDS", 1800))
    AccountChangeRequest.query.filter_by(user_id=user.id, used_at=None).update(
        {AccountChangeRequest.used_at: now}, synchronize_session=False
    )
    pending = AccountChangeRequest(
        user_id=user.id,
        token_hash=hash_token(raw_token),
        old_email=user.email,
        new_username=value if kind == "username" else None,
        new_email=value if kind == "email" else None,
        new_password_hash=generate_password_hash(value) if kind == "password" else None,
        expires_at=now + timedelta(seconds=ttl),
        request_ip=request_ip[:45],
    )
    db.session.add(pending)
    db.session.commit()
    return pending, raw_token


def send_account_change_email(pending: AccountChangeRequest, confirmation_url: str) -> bool:
    if not current_app.config.get("MAIL_DEFAULT_SENDER") and current_app.config.get("MAIL_BACKEND") != "locmem":
        return False
    kind = next(key for key in CHANGE_LABELS if getattr(pending, f"new_{key}" if key != "password" else "new_password_hash"))
    label = CHANGE_LABELS[kind]
    minutes = max(1, int(current_app.config.get("ACCOUNT_CHANGE_TOKEN_TTL_SECONDS", 1800)) // 60)
    text = (
        f"Bạn đã yêu cầu đổi {label} cho tài khoản CICT Platform.\n"
        f"Xác nhận trên email hiện tại bằng liên kết sau:\n{confirmation_url}\n\n"
        f"Liên kết chỉ dùng một lần và hết hạn sau {minutes} phút.\n"
        "Nếu bạn không yêu cầu thay đổi, hãy bỏ qua email này."
    )
    message = EmailMultiAlternatives(
        f"[CICT Platform] Xác nhận đổi {label}", text, to=[pending.old_email],
    )
    message.attach_alternative(
        f"<p>Bạn đã yêu cầu đổi {escape(label)} cho tài khoản CICT Platform.</p>"
        f'<p><a href="{escape(confirmation_url, quote=True)}">Xác nhận thay đổi</a></p>'
        f"<p>Liên kết chỉ dùng một lần và hết hạn sau {minutes} phút.</p>",
        "text/html",
    )
    try:
        return bool(message.send())
    except (BadHeaderError, OSError, smtplib.SMTPException):
        current_app.logger.warning("Account change email delivery failed")
        return False


def inspect_account_change(raw_token: str, user_id: int) -> tuple[AccountChangeRequest | None, str]:
    if not raw_token or len(raw_token) > 256:
        return None, "invalid"
    pending = AccountChangeRequest.query.filter_by(token_hash=hash_token(raw_token), user_id=user_id).first()
    if not pending or pending.used_at:
        return None, "invalid"
    if utcnow() >= as_utc(pending.expires_at):
        return None, "expired"
    if pending.user.email != pending.old_email or pending.user.status != User.STATUS_ACTIVE:
        return None, "invalid"
    return pending, "valid"


def confirm_account_change(raw_token: str, user_id: int) -> tuple[User | None, str, str | None]:
    if not raw_token or len(raw_token) > 256:
        return None, "invalid", None
    # Use the same lock order as request_account_change to serialize changes.
    user = User.query.filter_by(id=user_id).with_for_update().first()
    if user is None:
        return None, "invalid", None
    pending = AccountChangeRequest.query.filter_by(token_hash=hash_token(raw_token), user_id=user_id).with_for_update().first()
    if not pending:
        return None, "invalid", None
    if pending.used_at or utcnow() >= as_utc(pending.expires_at) or user.email != pending.old_email or user.status != User.STATUS_ACTIVE:
        db.session.rollback()
        return user, "invalid", None
    if pending.new_username and User.query.filter(User.username == pending.new_username, User.id != user.id).first():
        db.session.rollback()
        return user, "taken", None
    if pending.new_email and User.query.filter(User.email == pending.new_email, User.id != user.id).first():
        db.session.rollback()
        return user, "taken", None
    kind = "email" if pending.new_email else "username" if pending.new_username else "password"
    if pending.new_username:
        user.username = pending.new_username
    if pending.new_email:
        user.email = pending.new_email
        user.email_verified_at = None
        user.confirmed_at = None
        user.status = User.STATUS_PENDING
    if pending.new_password_hash:
        user.password_hash = pending.new_password_hash
    pending.used_at = utcnow()
    revoke_user_sessions(user)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return user, "taken", None
    if kind == "email":
        from app.modules.auth.service import create_verification_token
        return user, kind, create_verification_token(user)
    return user, kind, None
