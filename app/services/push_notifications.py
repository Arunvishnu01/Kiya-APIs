import asyncio
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.notification import Notification
from app.models.user import NotificationPreference, UserDeviceToken

logger = logging.getLogger(__name__)
_messaging = None
_messaging_loaded = False


def get_firebase_messaging():
    """Return Firebase Messaging when Admin credentials are configured."""
    global _messaging, _messaging_loaded
    if _messaging_loaded:
        return _messaging
    _messaging_loaded = True

    try:
        import firebase_admin
        from firebase_admin import credentials, messaging

        try:
            firebase_admin.get_app()
        except ValueError:
            credential = (
                credentials.Certificate(settings.FIREBASE_SERVICE_ACCOUNT_FILE)
                if settings.FIREBASE_SERVICE_ACCOUNT_FILE
                else credentials.ApplicationDefault()
            )
            firebase_admin.initialize_app(credential)
        _messaging = messaging
    except Exception:
        logger.exception(
            "Firebase Admin is unavailable; push will be skipped while inbox notifications are saved"
        )
    return _messaging


def send_fcm_to_tokens(messaging, tokens: list[str], title: str, body: str, data: dict[str, str]):
    """Send one notification payload to registered tokens and return status details."""
    successful_tokens, invalid_tokens = send_fcm_to_tokens_with_results(
        messaging, tokens, title, body, data
    )
    return len(successful_tokens), invalid_tokens


def send_fcm_to_tokens_with_results(
    messaging, tokens: list[str], title: str, body: str, data: dict[str, str]
):
    """Send one FCM multicast and return successful and invalid tokens."""
    response = messaging.send_each_for_multicast(
        messaging.MulticastMessage(
            tokens=tokens,
            notification=messaging.Notification(title=title, body=body),
            data=data,
        )
    )
    successful_tokens = []
    invalid_tokens = []
    for token, result in zip(tokens, response.responses):
        if result.success:
            successful_tokens.append(token)
            continue
        code = str(getattr(result.exception, "code", "")).lower() if result.exception else ""
        if (
            code.endswith("registration-token-not-registered")
            or code.endswith("invalid-registration-token")
            or code.endswith("unregistered")
        ):
            invalid_tokens.append(token)
    return successful_tokens, invalid_tokens


async def broadcast_admin_notification(
    db: AsyncSession,
    title: str,
    body: str,
) -> dict[str, int | str]:
    """Save an admin announcement for active users and send FCM in batches."""
    from datetime import datetime, timezone

    from app.models.user import User

    recipient_result = await db.execute(
        select(User.id).where(
            User.role == "USER",
            User.status == "ACTIVE",
            User.deleted_at.is_(None),
        )
    )
    recipient_ids = recipient_result.scalars().all()
    if not recipient_ids:
        return {
            "message": "There are no active users to notify.",
            "recipient_count": 0,
            "push_enabled_recipient_count": 0,
            "device_count": 0,
            "delivered_device_count": 0,
            "failed_device_count": 0,
            "delivery_status": "NO_RECIPIENTS",
        }

    opted_out_result = await db.execute(
        select(NotificationPreference.user_id).where(
            NotificationPreference.user_id.in_(recipient_ids),
            NotificationPreference.push_enabled.is_(False),
        )
    )
    opted_out_ids = set(opted_out_result.scalars().all())
    push_enabled_ids = [uid for uid in recipient_ids if uid not in opted_out_ids]

    device_result = await db.execute(
        select(UserDeviceToken).where(
            UserDeviceToken.user_id.in_(push_enabled_ids),
            UserDeviceToken.revoked_at.is_(None),
        )
    ) if push_enabled_ids else None
    devices = device_result.scalars().all() if device_result else []
    tokens_by_user: dict[object, list[str]] = {}
    for device in devices:
        tokens_by_user.setdefault(device.user_id, []).append(device.fcm_token)

    notification_by_user = {}
    notifications = []
    for recipient_id in recipient_ids:
        opted_out = recipient_id in opted_out_ids
        notification = Notification(
            recipient_user_id=recipient_id,
            type="ADMIN_BROADCAST",
            title=title,
            body=body,
            delivery_status=(
                "DISABLED" if opted_out else
                "PENDING" if tokens_by_user.get(recipient_id) else
                "NO_DEVICE"
            ),
        )
        notification_by_user[recipient_id] = notification
        notifications.append(notification)

    db.add_all(notifications)
    await db.commit()

    tokens = [device.fcm_token for device in devices]
    messaging = get_firebase_messaging() if tokens else None
    if not tokens:
        return {
            "message": "The announcement was saved, but no users have push-enabled devices registered.",
            "recipient_count": len(recipient_ids),
            "push_enabled_recipient_count": len(push_enabled_ids),
            "device_count": 0,
            "delivered_device_count": 0,
            "failed_device_count": 0,
            "delivery_status": "NO_DEVICES",
        }

    if messaging is None:
        return {
            "message": "The announcement was saved. FCM is not configured, so push delivery is pending.",
            "recipient_count": len(recipient_ids),
            "push_enabled_recipient_count": len(push_enabled_ids),
            "device_count": len(tokens),
            "delivered_device_count": 0,
            "failed_device_count": 0,
            "delivery_status": "PENDING",
        }

    successful_tokens: set[str] = set()
    invalid_tokens: set[str] = set()
    failed_tokens: set[str] = set()
    for start in range(0, len(tokens), 500):
        batch = tokens[start:start + 500]
        try:
            sent, invalid = await asyncio.to_thread(
                send_fcm_to_tokens_with_results,
                messaging,
                batch,
                title,
                body,
                {"type": "ADMIN_BROADCAST"},
            )
            successful_tokens.update(sent)
            invalid_tokens.update(invalid)
            failed_tokens.update(set(batch) - set(sent))
        except Exception:
            failed_tokens.update(batch)
            logger.exception("FCM broadcast batch failed")

    now = datetime.now(timezone.utc)
    invalid_devices = {device.fcm_token: device for device in devices}
    for token in invalid_tokens:
        invalid_devices[token].revoked_at = now

    for user_id, notification in notification_by_user.items():
        user_tokens = tokens_by_user.get(user_id, [])
        if not user_tokens:
            continue
        notification.delivery_status = (
            "SENT" if any(token in successful_tokens for token in user_tokens)
            else "FAILED"
        )

    await db.commit()
    failed_count = len(failed_tokens)
    success_count = len(successful_tokens)
    return {
        "message": "The announcement was saved and FCM delivery was attempted.",
        "recipient_count": len(recipient_ids),
        "push_enabled_recipient_count": len(push_enabled_ids),
        "device_count": len(tokens),
        "delivered_device_count": success_count,
        "failed_device_count": failed_count,
        "delivery_status": (
            "SENT" if success_count and not failed_count
            else "PARTIAL" if success_count
            else "FAILED"
        ),
    }


async def deliver_user_notification(
    db: AsyncSession,
    notification: Notification,
) -> str:
    """Deliver a saved inbox notification to the user's active FCM devices."""
    preference_result = await db.execute(
        select(NotificationPreference).where(
            NotificationPreference.user_id == notification.recipient_user_id
        )
    )
    preference = preference_result.scalar_one_or_none()
    if preference is not None and not preference.push_enabled:
        notification.delivery_status = "DISABLED"
        await db.commit()
        return notification.delivery_status

    device_result = await db.execute(
        select(UserDeviceToken).where(
            UserDeviceToken.user_id == notification.recipient_user_id,
            UserDeviceToken.revoked_at.is_(None),
        )
    )
    devices = device_result.scalars().all()
    if not devices:
        notification.delivery_status = "NO_DEVICE"
        await db.commit()
        return notification.delivery_status

    messaging = get_firebase_messaging()
    if messaging is None:
        notification.delivery_status = "PENDING"
        await db.commit()
        return notification.delivery_status

    tokens = [device.fcm_token for device in devices]
    try:
        success_count, invalid_tokens = await asyncio.to_thread(
            send_fcm_to_tokens,
            messaging,
            tokens,
            notification.title,
            notification.body,
            {"type": notification.type, "notification_id": str(notification.id)},
        )
        notification.delivery_status = "SENT" if success_count else "FAILED"
        if invalid_tokens:
            from datetime import datetime, timezone

            now = datetime.now(timezone.utc)
            for device in devices:
                if device.fcm_token in invalid_tokens:
                    device.revoked_at = now
    except Exception:
        notification.delivery_status = "FAILED"
        logger.exception("FCM delivery failed for notification %s", notification.id)

    await db.commit()
    return notification.delivery_status
