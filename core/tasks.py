from asgiref.sync import async_to_sync as a2s
from celery import shared_task
from datetime import timedelta
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_noop
from fcm_django.models import FCMDevice
from firebase_admin.messaging import Message, Notification
from httpx import HTTPError, post
from json import dumps, loads
from logging import getLogger
from strawberry.exceptions import StrawberryGraphQLError as Error
from core import enums, models, psp, utils


logger = getLogger(__name__)
Status = enums.TransferStatus


@shared_task
def send_email(data):
    """
    Sends an email through the mail microservice (MAIL_MS_URL,
    /sendTransferEmail). data: action (template, e.g. 'verification'),
    to_user {'email', 'language'}, subject, message, link, transfer.
    Returns whether the microservice accepted it, failures are logged.
    """
    data = loads(dumps(data, default=str))
    action = data.get('action')
    try:
        response = post(
            settings.MAIL_MS_URL, headers=psp.get_headers(), json=data,
            timeout=30.0
        ).json()
    except (HTTPError, ValueError) as error:
        logger.error('Mail %s failed: %r', action, error)
        return False
    if not response.get('success'):
        logger.error('Mail %s failed: %s', action, response.get('error'))
    return bool(response.get('success'))


@shared_task
def send_telegram(user_id, chat_id, text, link=None, button=None):
    """
    Sends a Telegram message through the microservice (TELEGRAM_MS_URL).
    If the user blocked the bot (error BotBlocked) their chat is
    disconnected. Returns whether it was sent, failures are logged.
    """
    data = {'chat_id': chat_id, 'text': text, 'link': link, 'button': button}
    try:
        response = post(
            settings.TELEGRAM_MS_URL, headers=psp.get_headers(), json=data,
            timeout=30.0
        ).json()
    except (HTTPError, ValueError) as error:
        logger.error('Telegram to user %s failed: %r', user_id, error)
        return False
    if response.get('success'):
        return True
    error = response.get('error')
    logger.error('Telegram to user %s failed: %s', user_id, error)
    if error == 'BotBlocked' and user_id:
        users = models.User.objects.filter(pk=user_id, telegram_chat_id=chat_id)
        users.update(telegram_chat_id=None)
    return False


@shared_task
def send_notification(receiver_ids, title, body, action=None, data=None):
    # For sync callers (celery beat, other tasks). Async resolvers must await
    # utils.create_notifications directly instead of calling this task.
    args = (receiver_ids, title, body, action, data)
    created = a2s(utils.create_notifications)(*args)
    return [notification.id for notification in created]


@shared_task
def send_push(receiver_ids, title, body, data=None):
    # Called by utils.create_notifications, data values must be strings.
    # Inactive device tokens are removed (DELETE_INACTIVE_DEVICES).
    if not settings.FCM_ENABLED:
        return 0
    devices = FCMDevice.objects.filter(user_id__in=receiver_ids, active=True)
    message = Message(
        notification=Notification(title=title, body=body),
        data=data or {}
    )
    response = devices.send_message(message)
    return response.response.success_count


# Periodic (celery beat, CELERY_BEAT_SCHEDULE)

@shared_task
def run_periodic_tasks():
    """
    Every 5 minutes ('periodic-tasks'). New periodic checks are added here;
    each runs on its own, a failing one is logged and does not stop the
    others (its result is None).
    """
    checks = (
        ('expired_transfers', check_transfers_expiring),
        ('reminded_transfers', check_pickup_reminders),
    )
    results = {}
    for name, check in checks:
        try:
            results[name] = a2s(check)()
        except Exception:
            logger.exception('Periodic check %s failed', name)
            results[name] = None
    return results


def get_pickup_reminder_email(transfer):
    """
    pickup_reminder email: be at the pickup point on time, contact the
    operators through messaging. The link opens the transfer's messages
    (guest booking: the booking page, where its messages are).
    """
    link = f'{settings.FRONTEND_URL}/messages/{transfer.pk}'
    if transfer.is_guest_booking:
        link = utils.get_booking_link(transfer)
    return {
        'action': 'pickup_reminder',
        'subject': gettext_noop('Your transfer starts in 1 hour'),
        'transfer': utils.get_email_transfer(transfer),
        'link': link,
    }


async def check_pickup_reminders():
    """
    Emails the customer of each ACCEPTED transfer whose pickup is within
    PICKUP_REMINDER_MINUTES, in their language, once
    (pickup_reminder_sent_at, a conditional update so overlapping runs do
    not send twice). Returns the reminded transfer ids.
    """
    now = timezone.now()
    until = now + timedelta(minutes=settings.PICKUP_REMINDER_MINUTES)
    transfers = models.Transfer.objects.filter(
        status=Status.ACCEPTED, pickup_time__gt=now, pickup_time__lte=until,
        pickup_reminder_sent_at__isnull=True
    ).select_related('customer')
    reminded_ids = []
    async for transfer in transfers:
        unsent = models.Transfer.objects.filter(
            pk=transfer.pk, pickup_reminder_sent_at__isnull=True
        )
        if not await unsent.aupdate(pickup_reminder_sent_at=now):
            continue
        customer = transfer.customer
        if not customer or not customer.is_active or not customer.email:
            continue
        await utils.send_email_to(customer, get_pickup_reminder_email(transfer))
        reminded_ids.append(transfer.pk)
    if reminded_ids:
        logger.info('Pickup reminders: %s', reminded_ids)
    return reminded_ids


async def check_transfers_expiring():
    """
    PENDING (unpaid) transfers whose pickup time has passed, and guest
    bookings (without an account) unpaid for GUEST_PENDING_HOURS, become
    EXPIRED and their payment links are expired. Returns the expired ids.
    """
    now = timezone.now()
    guest_deadline = now - timedelta(hours=settings.GUEST_PENDING_HOURS)
    stale_guest = Q(created_at__lte=guest_deadline) & ~Q(access_nonce='')
    transfers = models.Transfer.objects.filter(
        Q(pickup_time__lte=now) | stale_guest, status=Status.PENDING
    )
    expired_ids = []
    async for transfer in transfers.only('id', 'psp_data'):
        # Conditional update: a payment arriving meanwhile wins
        pending = models.Transfer.objects.filter(
            pk=transfer.pk, status=Status.PENDING
        )
        if not await pending.aupdate(status=Status.EXPIRED):
            continue
        expired_ids.append(transfer.pk)
        try:
            await psp.expire_payment_link(transfer)
        except Error:
            # Logged by psp, the link expires on its own anyway
            continue
        await models.Transfer.objects.filter(pk=transfer.pk).aupdate(
            psp_data=transfer.psp_data
        )
    if expired_ids:
        logger.info('Expired transfers: %s', expired_ids)
    return expired_ids
