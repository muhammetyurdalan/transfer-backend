from asgiref.sync import sync_to_async as s2a
import strawberry as sb
from channels.layers import get_channel_layer
from cryptography.fernet import Fernet, InvalidToken
from datetime import timedelta
from django.apps import apps
from django.conf import settings
from django.db.models import DecimalField, Exists, OuterRef, Q, Subquery, Sum
from django.contrib.auth import get_user_model
from django.utils import timezone
from django.utils.translation import activate, gettext
from base64 import urlsafe_b64encode
from hashlib import sha256
from hmac import compare_digest, new as hmac_new
from json import dumps
from secrets import token_hex
from jwt import encode, decode, DecodeError, ExpiredSignatureError
from strawberry.exceptions import StrawberryGraphQLError as Error
from core import enums, models


User = get_user_model()
fernet = Fernet(settings.FERNET_KEY)
channel_layer = get_channel_layer()
SUBSCRIPTION_TYPE = 'subscription'
ZERO = models.ZERO
AUTHORIZED_ROLES = [enums.Role.ADMIN, enums.Role.STAFF, enums.Role.OPERATOR]


# Input -> Model

def get_fields(data, ignored=[]):
    data = sb.asdict(data)
    fields = {}
    for key, value in data.items():
        if key == 'id' or key in ignored or value is sb.UNSET:
            continue
        fields[key] = value
    return fields


def check_phone(phone):
    """Users must have a phone: stripped, not empty, ERR043 otherwise."""
    phone = (phone or '').strip()
    assert phone, dumps({'code': 'ERR043'})
    assert len(phone) <= 20, dumps({'code': 'ERR030'})
    return phone


def set_attributes(instance, data, ignored=None, set_nulls=True, fields=None):
    """
    Copies the input's values to the instance, skipping UNSET (and None
    unless set_nulls). ignored: fields to skip; fields: only these (None:
    all of the input's fields).
    """
    ignored = ignored or []
    if not isinstance(data, dict):
        data = sb.asdict(data)
    for attribute, value in data.items():
        if fields is not None and attribute not in fields:
            continue
        if attribute in ignored or value is sb.UNSET:
            continue
        if not set_nulls and value is None:
            continue
        setattr(instance, attribute, value)


async def set_m2m(instance, data, m2m_fields, is_update=False):
    data = sb.asdict(data)
    for m2m_field in m2m_fields:
        if m2m_field[-3:] == 'ies':
            m2m_input = m2m_field[:-3] + 'y_ids'
        else:
            m2m_input = m2m_field[:-1] + '_ids'
        if data.get(m2m_input, sb.UNSET) is sb.UNSET:
            continue
        m2m = getattr(instance, m2m_field)
        if is_update:
            await m2m.aset(data[m2m_input], clear=True)
        else:
            await m2m.aadd(*data[m2m_input])


async def create_update_instances(items, model, parent, parent_id, update=False):
    if not items:
        return
    Model = apps.get_model('core', model)
    if update:
        kwargs = {f'{parent}_id': parent_id}
        await Model.objects.filter(**kwargs).adelete()
    instances = []
    for item in items:
        instance = Model()
        set_attributes(instance, item)
        setattr(instance, f'{parent}_id', parent_id)
        instances.append(instance)
    await Model.objects.abulk_create(instances)


def get_dict(instance):
    if not instance:
        return {}
    data = {}
    for key, value in instance.__dict__.items():
        if key == 'password' or key.startswith('_'):
            continue
        if value.__class__.__name__ == 'FieldFile':
            try:
                data[key] = value.url
            except ValueError:
                data[key] = None
        else:
            data[key] = value
    return data


# Query

async def get_count(info, qs):
    requested_fields = {
        selection.name for field in info.selected_fields
        for selection in field.selections
    }
    count = None
    if 'count' in requested_fields:
        count = await qs.acount()
    return count


# Realtime

def get_group_id(user_id):
    return f'user_{user_id}'


async def broadcast(sender_id, action, receiver_ids, **kwargs):
    message = {'sender_id': sender_id, 'action': action}
    message.update(kwargs)
    payload = {'type': SUBSCRIPTION_TYPE, 'message': message}
    for receiver_id in receiver_ids:
        await channel_layer.group_send(get_group_id(receiver_id), payload)


# Transfer

STAFF_ROLES = (enums.Role.ADMIN, enums.Role.STAFF)
DISPATCH_ROLES = STAFF_ROLES + (enums.Role.OPERATOR, )


async def get_driver_ids(transfer):
    '''Internal (DRIVER user) drivers of the transfer.'''
    drivers = models.TransferDriver.objects.filter(
        transfer_id=transfer.pk, driver__isnull=False
    ).values_list('driver_id', flat=True)
    return {driver_id async for driver_id in drivers}


async def get_participant_ids(transfer):
    user_ids = {transfer.customer_id, transfer.operator_id}
    user_ids |= await get_driver_ids(transfer)
    return {user_id for user_id in user_ids if user_id}


async def check_participant(user, transfer):
    authorized = user.id in await get_participant_ids(transfer)
    assert authorized, dumps({'code': 'ERR001'})


async def get_receiver_ids(sender_id, transfer):
    return await get_participant_ids(transfer) - {sender_id}


async def check_messaging_access(user, transfer):
    '''ADMIN/STAFF can join every transfer's messaging.'''
    check_guest_scope(user, transfer.pk)
    if user.role not in STAFF_ROLES:
        await check_participant(user, transfer)


async def get_admin_ids():
    admins = User.objects.filter(role__in=STAFF_ROLES, is_active=True)
    admins = admins.values_list('id', flat=True)
    admin_ids = {user_id async for user_id in admins}
    return admin_ids


async def get_messaging_receiver_ids(sender_id, transfer):
    '''Participants and all active ADMIN/STAFF users, except the sender.'''
    admin_ids = await get_admin_ids()
    return (await get_participant_ids(transfer) | admin_ids) - {sender_id}


def get_transfers(user, expand=()):
    transfers = models.Transfer.objects.select_related(*expand).all()
    if get_guest_transfer_id(user) is not None:
        ids = get_guest_transfer_ids(user)
        return transfers.filter(pk__in=ids, customer=user)
    if user.role in STAFF_ROLES:
        return transfers
    if user.role == enums.Role.OPERATOR:
        return transfers.filter(operator=user)
    if user.role == enums.Role.DRIVER:
        assignments = models.TransferDriver.objects.filter(
            transfer_id=OuterRef('pk'), driver=user
        )
        return transfers.filter(Exists(assignments))
    return transfers.filter(customer=user, is_claimed=True)


def get_transactions(user):
    '''
    ADMIN/STAFF: all. OPERATOR: transactions of the transfers they operate.
    DRIVER: tips (and their refunds) they received.
    Others: own payments, tips and refunds.
    completed_refund_amount is annotated for Transaction.refunded_amount
    (one query for the whole list instead of one per row).
    '''
    Category = enums.TransactionCategory
    completed_refunds = models.Transaction.objects.filter(
        parent=OuterRef('pk'), status=enums.TransactionStatus.COMPLETED
    ).order_by().values('parent').annotate(total=Sum('order_amount'))
    transactions = models.Transaction.objects.annotate(
        completed_refund_amount=Subquery(
            completed_refunds.values('total'),
            output_field=DecimalField(**models.DECIMAL_10)
        )
    )
    if get_guest_transfer_id(user) is not None:
        ids = get_guest_transfer_ids(user)
        return transactions.filter(user=user, transfer_id__in=ids)
    if user.role in STAFF_ROLES:
        return transactions
    if user.role == enums.Role.OPERATOR:
        return transactions.filter(transfer__operator=user)
    if user.role == enums.Role.DRIVER:
        tips = Q(category=Category.TIP, driver=user)
        refunds = Q(parent__category=Category.TIP, parent__driver=user)
        return transactions.filter(tips | refunds)
    return transactions.filter(user=user)


async def get_operator_ids():
    operators = User.objects.filter(role=enums.Role.OPERATOR, is_active=True)
    return [user_id async for user_id in operators.values_list('id', flat=True)]


def get_transfer_data(transfer):
    return {'model': 'Transfer', 'id': str(transfer.id)}


# Notification

async def create_notifications(
    receiver_ids,
    title,
    body,
    action=None,
    data=None,
    sender_id=None,
    push=True
):
    receivers = User.objects.filter(
        id__in=receiver_ids, is_active=True, is_guest=False
    )
    receiver_ids = [
        receiver_id async for receiver_id in
        receivers.values_list('id', flat=True)
    ]
    notifications = [
        models.Notification(
            user_id=receiver_id,
            title=title,
            body=body,
            action=action,
            data=data or {}
        )
        for receiver_id in receiver_ids
    ]
    created = await models.Notification.objects.abulk_create(notifications)
    for notification in created:
        await broadcast(
            sender_id,
            enums.Action.NOTIFICATION,
            [notification.user_id],
            notification_id=str(notification.id),
            message=notification.title
        )
    if push and settings.FCM_ENABLED and receiver_ids:
        from core.tasks import send_push
        push_data = {key: str(value) for key, value in (data or {}).items()}
        if action:
            push_data['action'] = str(action)
        args = (receiver_ids, title, body, push_data)
        await s2a(send_push.delay)(*args)
    return created


Channel = enums.NotificationChannelCode
CORE_CHANNELS = (Channel.PUSH, Channel.EMAIL)


def is_channel_configured(code):
    """Whether the sender of an external channel is set up (.env)."""
    if code == Channel.TELEGRAM:
        return bool(
            settings.TELEGRAM_BOT_USERNAME and settings.TELEGRAM_MS_URL
        )
    if code == Channel.WHATSAPP:
        return False
    return True


def is_channel_available(channel):
    return channel.code in CORE_CHANNELS or (
        channel.is_active and is_channel_configured(channel.code)
    )


async def get_notification_config(event_code):
    """The event and the available channel codes (None: unknown event)."""
    event = await models.NotificationEvent.objects.filter(
        code=event_code
    ).afirst()
    channels = models.NotificationChannel.objects.all()
    available = {
        channel.code async for channel in channels
        if is_channel_available(channel)
    }
    return event, available


def get_channels(user, event, available, choices):
    """
    Where `user` gets `event`: None (no notification at all) or the set of
    external channel codes (in-app notification exists). choices: the
    user's {channel code: enabled} for the event.
    - Inactive event: in-app only. Role missing from rules: nothing.
    - Only allowed and available channels. Guests: EMAIL only.
    - Required channels always, the others by choice or default.
    - TELEGRAM needs a connected chat.
    """
    if not event.is_active:
        return set()
    rule = event.rules.get(user.role)
    if not rule:
        return None
    allowed = set(rule.get('allowed', [])) & available
    if user.is_guest:
        return allowed & {Channel.EMAIL}
    required = set(rule.get('required', []))
    default = set(rule.get('default', []))
    channels = {
        code for code in allowed
        if code in required or choices.get(code, code in default)
    }
    if not user.telegram_chat_id:
        channels.discard(Channel.TELEGRAM)
    return channels


async def get_user_choices(user_ids, event):
    """{user id: {channel code: enabled}} of the users' saved choices."""
    settings_ = models.UserNotificationSetting.objects.filter(
        user_id__in=user_ids, event=event
    ).values_list('user_id', 'channel__code', 'is_enabled')
    choices = {}
    async for user_id, code, enabled in settings_:
        choices.setdefault(user_id, {})[code] = enabled
    return choices


async def notify_users(
    receiver_ids,
    title,
    body,
    action,
    transfer,
    sender_id=None,
    email_data=None,
    event=None
):
    '''
    Notification in each receiver's language, title/body are gettext_noop.
    With an event (NotificationEventCode) its rules and the receivers'
    choices pick the channels (get_channels); without, in-app + push and
    email_data's email to everyone. The customer of a guest booking gets the
    booking link in the email.
    '''
    receivers = User.objects.filter(id__in=receiver_ids, is_active=True)
    receivers = receivers.only(
        'id', 'language', 'email', 'role', 'is_guest', 'telegram_chat_id'
    )
    config, choices = None, {}
    if event:
        config, available = await get_notification_config(event)
        if config:
            choices = await get_user_choices(receiver_ids, config)
    async for receiver in receivers:
        if config:
            args = (receiver, config, available, choices.get(receiver.id, {}))
            channels = get_channels(*args)
            if channels is None:
                continue
        else:
            channels = {Channel.PUSH, Channel.EMAIL}
        activate(receiver.language)
        text = (gettext(title), gettext(body) % {'id': transfer.id})
        await create_notifications(
            [receiver.id],
            *text,
            action=action,
            data=get_transfer_data(transfer),
            sender_id=sender_id,
            push=Channel.PUSH in channels
        )
        if email_data and Channel.EMAIL in channels:
            data = email_data
            if receiver.id == transfer.customer_id and transfer.is_guest_booking:
                data = {**email_data, 'link': get_booking_link(transfer)}
            await send_email_to(receiver, data)
        if Channel.TELEGRAM in channels:
            await send_telegram_to(receiver, *text, get_transfer_link(transfer))


def get_transfer_link(transfer):
    return f'{settings.FRONTEND_URL}/transfers/{transfer.pk}'


async def send_telegram_to(receiver, title, body, link=None):
    """
    Message to receiver's connected Telegram chat (celery), the link as a
    button in the active language.
    """
    from core.tasks import send_telegram
    text = f'{title}\n{body}' if title else body
    button = gettext('View Transfer') if link else None
    args = (receiver.id, receiver.telegram_chat_id, text, link, button)
    await s2a(send_telegram.delay)(*args)


# Email

EMAIL_TRANSFER_FIELDS = (
    'id', 'pickup_time', 'pickup_address', 'dropoff_address', 'price',
    'currency', 'name_plate'
)


RETURN_EMAIL_FIELDS = (
    'id', 'pickup_time', 'pickup_address', 'dropoff_address',
    'discount_amount'
)


def get_email_transfer(transfer, return_transfer=None):
    """
    With the return transfer of a round trip: price is the round trip's
    total (one payment) and return_transfer has the return's details.
    """
    data = {field: getattr(transfer, field) for field in EMAIL_TRANSFER_FIELDS}
    if return_transfer:
        data['price'] = get_round_trip_price(transfer, return_transfer)
        data['return_transfer'] = {
            field: getattr(return_transfer, field)
            for field in RETURN_EMAIL_FIELDS
        }
    return data


def get_round_trip_price(transfer, return_transfer=None):
    """Paid together: the transfer's price plus its return's."""
    if transfer.price is None or not return_transfer:
        return transfer.price
    return transfer.price + (return_transfer.price or ZERO)


async def send_email_to(receiver, email_data):
    """
    Sends a copy of email_data to receiver (needs email, language loaded),
    subject (gettext_noop) is translated to the receiver's language.
    """
    from core.tasks import send_email
    activate(receiver.language)
    data = {
        **email_data,
        'subject': gettext(email_data.get('subject') or ''),
        'to_user': {'email': receiver.email, 'language': receiver.language},
    }
    await s2a(send_email.delay)(data)


# Auth

def normalize_email(email):
    return User.objects.normalize_email(email).lower()


def create_token(email, token_version=0):
    """Session token, User.token_version (tv) revokes it when raised."""
    exp = timezone.now() + timedelta(days=settings.JWT_EXPIRE_DAYS)
    payload = {'email': email, 'tv': token_version, 'exp': exp}
    return encode(payload, settings.JWT_SECRET, settings.JWT_ALGORITHM)


# Booking without an account

def new_access_nonce():
    return token_hex(16)


def get_access_token(transfer):
    """
    The booking link token of a guest booking: HMAC(SECRET_KEY, id:nonce),
    nothing to store but the nonce (a database leak alone gives no link).
    """
    message = f'{transfer.pk}:{transfer.access_nonce}'.encode()
    digest = hmac_new(settings.SECRET_KEY.encode(), message, sha256).digest()
    return urlsafe_b64encode(digest).decode().rstrip('=')


def check_access_token(transfer, token):
    valid = bool(transfer and transfer.access_nonce and token)
    valid = valid and compare_digest(get_access_token(transfer), token)
    assert valid, dumps({'code': 'ERR063'})


def get_booking_link(transfer):
    """Guest booking page, the token is in the fragment (never sent)."""
    token = get_access_token(transfer)
    return f'{settings.FRONTEND_URL}/booking/{transfer.pk}#{token}'


def create_guest_token(user, transfer):
    """
    Short lived session limited to one transfer (scope guest). an: the
    nonce's prefix, a new booking link (new nonce) revokes it.
    """
    hours = settings.GUEST_SESSION_HOURS
    payload = {
        'email': user.email,
        'tv': user.token_version,
        'scope': 'guest',
        'tid': str(transfer.pk),
        'an': transfer.access_nonce[:8],
        'exp': timezone.now() + timedelta(hours=hours),
    }
    return encode(payload, settings.JWT_SECRET, settings.JWT_ALGORITHM)


def get_guest_transfer_id(user):
    """The only transfer of a guest session, None for a full session."""
    return getattr(user, 'guest_transfer_id', None)


def get_guest_transfer_ids(user):
    """
    Transfers of a guest session: its transfer and the other transfer of
    its round trip (set when the session starts), None for a full session.
    """
    guest_transfer_id = get_guest_transfer_id(user)
    if guest_transfer_id is None:
        return None
    return getattr(user, 'guest_transfer_ids', None) or {guest_transfer_id}


async def get_round_trip_ids(transfer_id):
    """The transfer and its outbound or return transfer, as strings."""
    transfers = models.Transfer.objects.filter(
        Q(pk=transfer_id) | Q(return_of_id=transfer_id)
        | Q(return_transfer__id=transfer_id)
    ).values_list('pk', flat=True)
    return {str(pk) async for pk in transfers}


def check_guest_scope(user, transfer_id):
    guest_transfer_ids = get_guest_transfer_ids(user)
    valid = guest_transfer_ids is None or str(transfer_id) in guest_transfer_ids
    assert valid, dumps({'code': 'ERR001'})


def encode_secret(payload):
    secret, algorithm = settings.JWT_SECRET, settings.JWT_ALGORITHM
    token = encode(payload, secret, algorithm)
    return fernet.encrypt(token.encode()).decode()


def decode_secret(secret):
    try:
        token = fernet.decrypt(secret.encode()).decode()
        data = decode(token, settings.JWT_SECRET, [settings.JWT_ALGORITHM])
    except (InvalidToken, DecodeError):
        raise Error(dumps({'code': 'ERR002'}))
    except ExpiredSignatureError:
        raise Error(dumps({'code': 'ERR009'}))
    return data


def uppercase(text: str, lang: str = 'en') -> str:
    TR_UPPER = str.maketrans({'i': 'İ', 'ı': 'I'})
    if lang.lower().startswith('tr'):
        text = text.translate(TR_UPPER)
    return text.upper()


def get_district_filters(district_name):
    filters = Q()
    district_name = district_name.strip()
    for lang in settings.LANGUAGES:
        name = uppercase(district_name, lang[0])
        filters |= Q(name__iexact=name)
    return filters