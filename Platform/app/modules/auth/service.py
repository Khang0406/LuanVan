"""Account identity and one-time email verification workflow."""
from __future__ import annotations

import hashlib
import smtplib
import uuid
from datetime import datetime, timedelta, timezone
from html import escape

from flask import current_app
from flask_mailman import BadHeaderError, EmailMultiAlternatives
from flask_security.confirmable import generate_confirmation_token
from flask_security.mail_util import EmailValidateException, MailUtil
from flask_security.recoverable import (
    generate_reset_password_token,
)
from flask_security.utils import (
    check_and_get_token_status,
    get_within_delta,
    verify_hash,
)

from app.db import db
from app.models import EmailVerificationToken, PasswordResetToken, User


class VerificationRateLimited(RuntimeError):
    def __init__(self, retry_after: int):
        self.retry_after = max(1, retry_after)
        super().__init__(f"Thử lại sau {self.retry_after} giây.")


class PasswordResetRateLimited(RuntimeError):
    def __init__(self, retry_after: int):
        self.retry_after = max(1, retry_after)
        super().__init__(f"Thử lại sau {self.retry_after} giây.")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def normalize_email(value: str) -> str:
    try:
        return MailUtil(current_app).validate(value.strip()).lower()
    except EmailValidateException:
        return value.strip().lower()


def valid_email(value: str) -> bool:
    try:
        normalized = MailUtil(current_app).validate(value.strip()).lower()
        return len(normalized) <= 254
    except (EmailValidateException, ValueError):
        return False


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def mask_email(email: str) -> str:
    local, domain = email.split("@", 1)
    visible = local[:1]
    return f"{visible}{'*' * max(2, len(local) - 1)}@{domain}"


def create_verification_token(user: User, request_ip: str = "") -> str:
    """Persist a hashed token and return its one-time raw representation."""
    if not user.email:
        raise ValueError("Tài khoản chưa có email.")

    # Serialize resend requests for one account. Without this lock, concurrent
    # PostgreSQL requests can both pass cooldown checks and leave two live
    # verification tokens.
    user = User.query.filter_by(id=user.id).with_for_update().one()
    now = utcnow()
    cooldown = int(current_app.config.get("EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS", 60))
    one_hour_ago = now - timedelta(hours=1)
    latest = (
        EmailVerificationToken.query.filter_by(user_id=user.id)
        .order_by(EmailVerificationToken.created_at.desc())
        .first()
    )
    if latest:
        elapsed = (now - as_utc(latest.created_at)).total_seconds()
        if elapsed < cooldown:
            raise VerificationRateLimited(int(cooldown - elapsed) + 1)

    per_user_limit = int(current_app.config.get("EMAIL_VERIFICATION_MAX_SENDS_PER_HOUR", 5))
    recent_user_count = EmailVerificationToken.query.filter(
        EmailVerificationToken.user_id == user.id,
        EmailVerificationToken.created_at >= one_hour_ago,
    ).count()
    if recent_user_count >= per_user_limit:
        raise VerificationRateLimited(3600)

    if request_ip:
        per_ip_limit = int(current_app.config.get("EMAIL_VERIFICATION_MAX_SENDS_PER_IP_HOUR", 20))
        recent_ip_count = EmailVerificationToken.query.filter(
            EmailVerificationToken.request_ip == request_ip,
            EmailVerificationToken.created_at >= one_hour_ago,
        ).count()
        if recent_ip_count >= per_ip_limit:
            raise VerificationRateLimited(3600)

    # Flask-Security signs both the stable user identity and current email hash.
    # The database stores only SHA-256(raw_token), adding explicit revocation and
    # resend invalidation on top of the framework's signed/expiring token.
    raw_token = generate_confirmation_token(user)
    ttl = int(current_app.config.get("EMAIL_VERIFICATION_TOKEN_TTL_SECONDS", 3600))
    EmailVerificationToken.query.filter_by(user_id=user.id, used_at=None).update(
        {EmailVerificationToken.used_at: now}, synchronize_session=False
    )
    db.session.add(
        EmailVerificationToken(
            user_id=user.id,
            token_hash=hash_token(raw_token),
            expires_at=now + timedelta(seconds=ttl),
            request_ip=request_ip[:45],
        )
    )
    db.session.commit()
    return raw_token


def send_verification_email(user: User, raw_token: str, verification_url: str) -> tuple[bool, str]:
    ttl_minutes = int(current_app.config.get("EMAIL_VERIFICATION_TOKEN_TTL_SECONDS", 3600)) // 60
    safe_username = escape(user.username)
    safe_url = escape(verification_url, quote=True)
    text_body = (
        f"Xin chào {user.username},\n\n"
        "Hãy xác minh email để kích hoạt tài khoản CICT Platform:\n"
        f"{verification_url}\n\n"
        f"Liên kết có hiệu lực {ttl_minutes} phút và chỉ dùng được một lần.\n"
        "Nếu bạn không đăng ký tài khoản này, hãy bỏ qua email."
    )
    html_body = (
        f"<p>Xin chào <strong>{safe_username}</strong>,</p>"
        "<p>Hãy xác minh email để kích hoạt tài khoản CICT Platform.</p>"
        f'<p><a href="{safe_url}">Xác minh địa chỉ email</a></p>'
        f"<p>Liên kết có hiệu lực {ttl_minutes} phút và chỉ dùng được một lần.</p>"
    )
    if not current_app.config.get("MAIL_DEFAULT_SENDER") and current_app.config.get("MAIL_BACKEND") != "locmem":
        return False, "SMTP chưa được cấu hình."
    message = EmailMultiAlternatives(
        "[CICT Platform] Xác minh địa chỉ email",
        text_body,
        to=[user.email],
    )
    message.attach_alternative(html_body, "text/html")
    try:
        message.send()
        return True, "Email đã được gửi."
    except (BadHeaderError, OSError, smtplib.SMTPException):
        current_app.logger.warning(
            "Transactional email delivery failed",
            extra={"recipient_domain": user.email.rsplit("@", 1)[-1]},
        )
        return False, "Không gửi được email; thông tin kết nối đã được ẩn."


def send_account_status_email(
    email: str, username: str, action: str, changed_at: str
) -> tuple[bool, str]:
    """Notify the account holder after an admin status change is committed."""
    if not email or action not in {"disable", "enable"}:
        return False, "Không có email người nhận hoặc thao tác không hợp lệ."
    if not current_app.config.get("MAIL_DEFAULT_SENDER") and current_app.config.get("MAIL_BACKEND") != "locmem":
        return False, "SMTP chưa được cấu hình."
    state = "vô hiệu hóa" if action == "disable" else "kích hoạt lại"
    body = (
        f"Xin chào {username},\n\n"
        f"Tài khoản CICT Platform của bạn đã được {state} lúc {changed_at}.\n"
        "Nếu cần hỗ trợ, hãy liên hệ quản trị viên nền tảng.\n"
    )
    message = EmailMultiAlternatives(
        f"[CICT Platform] Tài khoản đã được {state}", body, to=[email]
    )
    try:
        message.send()
        return True, "Email thông báo trạng thái tài khoản đã được gửi."
    except (BadHeaderError, OSError, smtplib.SMTPException):
        current_app.logger.warning("Account status email delivery failed")
        return False, "Không gửi được email; thông tin kết nối đã được ẩn."


def dispatch_account_status_email(user: User, action: str) -> tuple[bool, str]:
    """Use the existing worker when available; keep local SMTP tests usable."""
    if not user.email:
        return False, "Tài khoản chưa có email."
    changed_at = user.status_changed_at.isoformat() if user.status_changed_at else ""
    if current_app.config.get("MAIL_BACKEND") == "smtp":
        if not current_app.config.get("MAIL_DEFAULT_SENDER"):
            return False, "SMTP chưa được cấu hình."
        from app.redis_client import is_available

        if is_available():
            try:
                from app.worker import celery_app, workers_support_task

                if workers_support_task("platform.send_account_status_email"):
                    celery_app.send_task(
                        "platform.send_account_status_email",
                        args=[user.email, user.username, action, changed_at],
                    )
                    return True, "Đã xếp email thông báo vào hàng đợi."
            except Exception:
                current_app.logger.warning("Could not queue account status email")
    return send_account_status_email(user.email, user.username, action, changed_at)


def create_password_reset_token(user: User, request_ip: str = "") -> str:
    """Create a signed, one-time reset token while persisting only its hash."""
    if not user.email:
        raise ValueError("Tài khoản chưa có email.")

    # Serialize requests for the same account so concurrent resend calls can't
    # both pass cooldown checks and leave two live tokens.
    user = User.query.filter_by(id=user.id).with_for_update().one()
    now = utcnow()
    cooldown = int(current_app.config.get("PASSWORD_RESET_COOLDOWN_SECONDS", 60))
    one_hour_ago = now - timedelta(hours=1)
    latest = (
        PasswordResetToken.query.filter_by(user_id=user.id)
        .order_by(PasswordResetToken.created_at.desc())
        .first()
    )
    if latest:
        elapsed = (now - as_utc(latest.created_at)).total_seconds()
        if elapsed < cooldown:
            raise PasswordResetRateLimited(int(cooldown - elapsed) + 1)

    per_user_limit = int(current_app.config.get("PASSWORD_RESET_MAX_SENDS_PER_HOUR", 5))
    if PasswordResetToken.query.filter(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.created_at >= one_hour_ago,
    ).count() >= per_user_limit:
        raise PasswordResetRateLimited(3600)

    if request_ip:
        per_ip_limit = int(
            current_app.config.get("PASSWORD_RESET_MAX_SENDS_PER_IP_HOUR", 20)
        )
        if PasswordResetToken.query.filter(
            PasswordResetToken.request_ip == request_ip,
            PasswordResetToken.created_at >= one_hour_ago,
        ).count() >= per_ip_limit:
            raise PasswordResetRateLimited(3600)

    raw_token = generate_reset_password_token(user)
    ttl = int(current_app.config.get("PASSWORD_RESET_TOKEN_TTL_SECONDS", 3600))
    PasswordResetToken.query.filter_by(user_id=user.id, used_at=None).update(
        {PasswordResetToken.used_at: now}, synchronize_session=False
    )
    db.session.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=hash_token(raw_token),
            expires_at=now + timedelta(seconds=ttl),
            request_ip=request_ip[:45],
        )
    )
    db.session.commit()
    return raw_token


def send_password_reset_email(
    user: User, raw_token: str, reset_url: str
) -> tuple[bool, str]:
    ttl_minutes = int(current_app.config.get("PASSWORD_RESET_TOKEN_TTL_SECONDS", 3600)) // 60
    safe_username = escape(user.username)
    safe_url = escape(reset_url, quote=True)
    text_body = (
        f"Xin chào {user.username},\n\n"
        "Bạn đã yêu cầu đặt lại mật khẩu CICT Platform:\n"
        f"{reset_url}\n\n"
        f"Liên kết có hiệu lực {ttl_minutes} phút và chỉ dùng được một lần.\n"
        "Nếu bạn không yêu cầu thao tác này, hãy bỏ qua email."
    )
    html_body = (
        f"<p>Xin chào <strong>{safe_username}</strong>,</p>"
        "<p>Bạn đã yêu cầu đặt lại mật khẩu CICT Platform.</p>"
        f'<p><a href="{safe_url}">Đặt lại mật khẩu</a></p>'
        f"<p>Liên kết có hiệu lực {ttl_minutes} phút và chỉ dùng được một lần.</p>"
    )
    if not current_app.config.get("MAIL_DEFAULT_SENDER") and current_app.config.get("MAIL_BACKEND") != "locmem":
        return False, "SMTP chưa được cấu hình."
    message = EmailMultiAlternatives(
        "[CICT Platform] Đặt lại mật khẩu",
        text_body,
        to=[user.email],
    )
    message.attach_alternative(html_body, "text/html")
    try:
        message.send()
        return True, "Email đặt lại mật khẩu đã được gửi."
    except (BadHeaderError, OSError, smtplib.SMTPException):
        current_app.logger.warning(
            "Password reset email delivery failed",
            extra={"recipient_domain": user.email.rsplit("@", 1)[-1]},
        )
        return False, "Không gửi được email; thông tin kết nối đã được ẩn."


def _framework_token_status(
    raw_token: str, serializer_name: str, within_config: str
) -> tuple[bool, bool, User | None, list | tuple | None]:
    """Use Flask-Security's current token API and resolve its stable user ID."""
    expired, invalid, data = check_and_get_token_status(
        raw_token, serializer_name, get_within_delta(within_config)
    )
    user = None
    if data and isinstance(data, (list, tuple)) and data[0]:
        user = User.query.filter_by(fs_uniquifier=str(data[0])).first()
    # Match Flask-Security's prior contract: an expired token with no matching
    # user is treated as invalid rather than revealing stale identity data.
    expired = bool(expired and user is not None)
    invalid = bool(invalid or not user)
    return expired, invalid, user, data


def _confirmation_token_status(raw_token: str) -> tuple[bool, bool, User | None]:
    expired, invalid, user, data = _framework_token_status(
        raw_token, "confirm", "CONFIRM_EMAIL_WITHIN"
    )
    if not invalid and user:
        if not data or len(data) < 2 or not verify_hash(data[1], user.email):
            invalid = True
    return expired, invalid, user


def _password_reset_token_status(raw_token: str) -> tuple[bool, bool, User | None]:
    expired, invalid, user, data = _framework_token_status(
        raw_token, "reset", "RESET_PASSWORD_WITHIN"
    )
    if not invalid and user and user.password:
        if not data or len(data) < 2 or not verify_hash(data[1], user.password):
            invalid = True
    return expired, invalid, user


def _checked_password_reset_token(
    raw_token: str,
) -> tuple[PasswordResetToken | None, User | None, str]:
    if not raw_token or len(raw_token) > 512:
        return None, None, "invalid"
    token = (
        PasswordResetToken.query.filter_by(token_hash=hash_token(raw_token))
        .with_for_update()
        .first()
    )
    if not token:
        return None, None, "invalid"
    now = utcnow()
    if token.used_at is not None:
        return token, token.user, "used"
    if as_utc(token.expires_at) <= now:
        token.used_at = now
        db.session.commit()
        return token, token.user, "expired"

    framework_expired, framework_invalid, framework_user = (
        _password_reset_token_status(raw_token)
    )
    if framework_expired:
        token.used_at = now
        db.session.commit()
        return token, token.user, "expired"
    if framework_invalid or not framework_user or framework_user.id != token.user_id:
        token.used_at = now
        db.session.commit()
        return token, token.user, "invalid"
    return token, framework_user, "valid"


def inspect_password_reset_token(raw_token: str) -> tuple[User | None, str]:
    _token, user, outcome = _checked_password_reset_token(raw_token)
    return user, outcome


def revoke_user_sessions(user: User) -> None:
    """Rotate Flask-Security's stable session identity for every active session."""
    user.fs_uniquifier = uuid.uuid4().hex


def clear_login_failures(user: User, *, commit: bool = True) -> None:
    user.failed_login_count = 0
    user.failed_login_window_started_at = None
    user.locked_until = None
    if commit:
        db.session.commit()


def temporary_lock_remaining(user: User) -> int:
    if not user.locked_until:
        return 0
    remaining = int((as_utc(user.locked_until) - utcnow()).total_seconds())
    if remaining > 0:
        return remaining
    clear_login_failures(user)
    return 0


def register_login_failure(user: User) -> tuple[int, int]:
    """Record a failed password and return (failure count, lock seconds)."""
    # Prevent lost increments when multiple login attempts arrive together.
    user = User.query.filter_by(id=user.id).with_for_update().one()
    now = utcnow()
    window_seconds = int(current_app.config.get("LOGIN_FAILURE_WINDOW_SECONDS", 900))
    max_attempts = int(current_app.config.get("LOGIN_MAX_FAILED_ATTEMPTS", 5))
    lockout_seconds = int(current_app.config.get("LOGIN_LOCKOUT_SECONDS", 900))
    window_start = user.failed_login_window_started_at
    if not window_start or (now - as_utc(window_start)).total_seconds() >= window_seconds:
        user.failed_login_count = 1
        user.failed_login_window_started_at = now
    else:
        user.failed_login_count = int(user.failed_login_count or 0) + 1

    remaining = 0
    if user.failed_login_count >= max_attempts:
        user.locked_until = now + timedelta(seconds=lockout_seconds)
        remaining = lockout_seconds
    db.session.commit()
    return user.failed_login_count, remaining


def reset_password_with_token(
    raw_token: str, new_password: str
) -> tuple[User | None, str]:
    token, user, outcome = _checked_password_reset_token(raw_token)
    if outcome != "valid" or not token or not user:
        return user, outcome

    now = utcnow()
    token.used_at = now
    user.set_password(new_password)
    revoke_user_sessions(user)
    clear_login_failures(user, commit=False)
    PasswordResetToken.query.filter(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.used_at.is_(None),
    ).update({PasswordResetToken.used_at: now}, synchronize_session=False)
    db.session.commit()
    return user, "reset"


def verify_token(raw_token: str) -> tuple[User | None, str]:
    if not raw_token or len(raw_token) > 256:
        return None, "invalid"
    token = (
        EmailVerificationToken.query.filter_by(token_hash=hash_token(raw_token))
        .with_for_update()
        .first()
    )
    if not token:
        return None, "invalid"
    now = utcnow()
    if token.used_at is not None:
        return token.user, "used"
    if as_utc(token.expires_at) <= now:
        token.used_at = now
        db.session.commit()
        return token.user, "expired"

    framework_expired, framework_invalid, framework_user = (
        _confirmation_token_status(raw_token)
    )
    if framework_expired:
        token.used_at = now
        db.session.commit()
        return token.user, "expired"
    if framework_invalid or not framework_user or framework_user.id != token.user_id:
        token.used_at = now
        db.session.commit()
        return token.user, "invalid"

    user = token.user
    token.used_at = now
    user.email_verified_at = now
    user.confirmed_at = now
    if user.status == User.STATUS_PENDING:
        user.status = User.STATUS_ACTIVE
        user.active = True
        user.status_changed_at = now
    EmailVerificationToken.query.filter(
        EmailVerificationToken.user_id == user.id,
        EmailVerificationToken.used_at.is_(None),
    ).update({EmailVerificationToken.used_at: now}, synchronize_session=False)
    db.session.commit()
    return user, "verified"
