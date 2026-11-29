import strawberry as sb
import strawberry_django as sbd
from asgiref.sync import sync_to_async as s2a
from django.utils.translation import activate
from json import dumps
from strawberry import Info
from strawberry_django.pagination import OffsetPaginationInput
from typing import List, Optional
from core import enums, inputs, models, outputs, telegram, utils
from core.decorators import permission_required


Channel = enums.NotificationChannelCode
LANGUAGES = ('en', 'tr', 'de', 'ru')


def check_texts(data, limits):
    """
    Translated fields (field: max length) stripped and limited, en can't be
    emptied, order in range (ERR030).
    """
    fields = utils.get_fields(data)
    for field, limit in limits.items():
        for language in LANGUAGES:
            key = f'{field}_{language}'
            value = fields.get(key)
            if isinstance(value, str):
                value = value.strip()
                setattr(data, key, value)
            valid = value is None or len(value) <= limit
            if language == 'en' and field == 'name':
                valid = valid and value != ''
            assert valid, dumps({'code': 'ERR030'})
    order = fields.get('order')
    valid = order is None or 0 <= order <= 32767
    assert valid, dumps({'code': 'ERR030'})


def get_rules(rules, channel_codes):
    """
    Rules input -> stored dict (ERR030): one rule per role, known channels
    without repeats, required ⊆ default ⊆ allowed, required only PUSH/EMAIL.
    """
    stored = {}
    for rule in rules:
        allowed, required, default = rule.allowed, rule.required, rule.default
        lists = (allowed, required, default)
        valid = rule.role not in stored and all(
            len(set(codes)) == len(codes) and set(codes) <= channel_codes
            for codes in lists
        )
        valid = valid and set(required) <= set(default) <= set(allowed)
        valid = valid and set(required) <= set(utils.CORE_CHANNELS)
        assert valid, dumps({'code': 'ERR030'})
        stored[rule.role] = {
            'allowed': [str(code) for code in allowed],
            'required': [str(code) for code in required],
            'default': [str(code) for code in default],
        }
    return stored


async def get_preference_context(user):
    """Active events with a rule for user's role, available channels."""
    events = models.NotificationEvent.objects.filter(is_active=True)
    events = [
        event async for event in events if event.rules.get(user.role)
    ]
    channels = [
        channel async for channel in models.NotificationChannel.objects.all()
        if utils.is_channel_available(channel)
    ]
    return events, channels


async def get_preferences(user):
    activate(user.language)
    events, channels = await get_preference_context(user)
    choices = await s2a(lambda: {
        (setting.event_id, setting.channel_id): setting.is_enabled
        for setting in user.notification_settings.all()
    })()
    preferences = []
    for event in events:
        rule = event.rules[user.role]
        required, default = set(rule['required']), set(rule['default'])
        items = []
        for channel in channels:
            if channel.code not in rule['allowed']:
                continue
            is_required = channel.code in required
            choice = choices.get((event.id, channel.id))
            enabled = is_required or (
                choice if choice is not None else channel.code in default
            )
            items.append(outputs.ChannelPreference(
                channel=channel.code, name=channel.name,
                required=is_required, enabled=enabled
            ))
        preferences.append(outputs.EventPreference(
            event=event.code, name=event.name,
            description=event.description or '', channels=items
        ))
    telegram_available = any(
        channel.code == Channel.TELEGRAM for channel in channels
    )
    return outputs.NotificationPreferences(
        events=preferences,
        telegram_available=telegram_available,
        telegram_connected=bool(user.telegram_chat_id)
    )


async def get_telegram_channel():
    channel = await models.NotificationChannel.objects.filter(
        code=Channel.TELEGRAM
    ).afirst()
    available = channel and utils.is_channel_available(channel)
    assert available, dumps({'code': 'ERR067'})
    return channel


@sb.type
class Query:
    @sbd.field(description='ALL')
    @permission_required('ALL')
    async def notifications(
        root, info: Info,
        filters: Optional[outputs.NotificationFilter] = sb.UNSET,
        ordering: Optional[List[outputs.NotificationOrder]] = sb.UNSET,
        pagination: Optional[OffsetPaginationInput] = sb.UNSET
    ) -> outputs.NotificationsPaginated:
        user = info.context['user']
        notifications = user.notifications.all()
        if filters:
            args = (filters, notifications, info)
            notifications = sbd.filters.apply(*args)
        count = await utils.get_count(info, notifications)
        if ordering:
            args = (outputs.NotificationOrder, ordering, info, notifications)
            notifications = sbd.ordering.apply_ordering(*args)
        if pagination:
            notifications = sbd.pagination.apply(pagination, notifications)
        kwargs = {'notifications': notifications, 'count': count}
        return outputs.NotificationsPaginated(**kwargs)

    @sbd.field(description='ALL')
    @permission_required('ALL')
    async def unseen_notification_count(root, info: Info) -> int:
        user = info.context['user']
        return await user.notifications.filter(is_seen=False).acount()

    @sb.field(description='ALL')
    @permission_required('ALL')
    async def notification_preferences(
        root, info: Info
    ) -> outputs.NotificationPreferences:
        """
        The active events the user's role gets, each with its available
        channels (in-app notifications always exist). Names in the user's
        language.
        """
        return await get_preferences(info.context['user'])

    @sbd.field(description='ADMIN, STAFF')
    @permission_required('ADMIN', 'STAFF')
    async def notification_channels(
        root, info: Info
    ) -> List[outputs.NotificationChannel]:
        activate(info.context['user'].language)
        return models.NotificationChannel.objects.all()

    @sbd.field(description='ADMIN, STAFF')
    @permission_required('ADMIN', 'STAFF')
    async def notification_events(
        root, info: Info
    ) -> List[outputs.NotificationEvent]:
        activate(info.context['user'].language)
        return models.NotificationEvent.objects.all()


@sb.type
class Mutation:
    @sb.mutation(description='ALL')
    @permission_required('ALL')
    async def see_notifications(
        root, info: Info,
        ids: Optional[List[sb.ID]] = sb.UNSET
    ) -> outputs.SuccessResponse:
        user = info.context['user']
        notifications = user.notifications.filter(is_seen=False)
        if ids:
            notifications = notifications.filter(id__in=ids)
        await notifications.aupdate(is_seen=True)
        return outputs.SuccessResponse(success=True)

    @sb.mutation(description='ALL')
    @permission_required('ALL')
    async def delete_notifications(
        root, info: Info,
        ids: Optional[List[sb.ID]] = sb.UNSET
    ) -> outputs.SuccessResponse:
        user = info.context['user']
        notifications = user.notifications.all()
        if ids:
            notifications = notifications.filter(id__in=ids)
        await notifications.adelete()
        return outputs.SuccessResponse(success=True)

    @sb.mutation(description='ADMIN, STAFF')
    @permission_required('ADMIN', 'STAFF')
    async def send_notification(
        root, info: Info,
        data: inputs.SendNotification
    ) -> outputs.SuccessResponse:
        sender = info.context['user']
        kwargs = utils.get_fields(data, ignored=['user_ids'])
        await utils.create_notifications(
            data.user_ids, sender_id=sender.id, **kwargs
        )
        return outputs.SuccessResponse(success=True)

    @sb.mutation(description='ALL')
    @permission_required('ALL')
    async def update_notification_preference(
        root, info: Info,
        data: inputs.UpdateNotificationPreference
    ) -> outputs.NotificationPreferences:
        """
        ERR067: the channel isn't available for the event and the user's
        role (or the event is inactive), ERR066: a required channel can't be
        turned off, ERR068: TELEGRAM needs connectTelegram first.
        """
        user = info.context['user']
        events, channels = await get_preference_context(user)
        event = next((e for e in events if e.code == data.event), None)
        channel = next((c for c in channels if c.code == data.channel), None)
        rule = event and event.rules[user.role]
        valid = bool(rule and channel and channel.code in rule['allowed'])
        assert valid, dumps({'code': 'ERR067'})
        required = channel.code in rule['required']
        assert data.enabled or not required, dumps({'code': 'ERR066'})
        connected = bool(user.telegram_chat_id)
        valid = not data.enabled or channel.code != Channel.TELEGRAM
        assert valid or connected, dumps({'code': 'ERR068'})
        await models.UserNotificationSetting.objects.aupdate_or_create(
            user=user, event=event, channel=channel,
            defaults={'is_enabled': data.enabled}
        )
        return await get_preferences(user)

    @sb.mutation(description='ALL')
    @permission_required('ALL')
    async def connect_telegram(root, info: Info) -> str:
        """
        One-time t.me link (TELEGRAM_CONNECT_MINUTES): starting the bot with
        it connects the chat to the account. ERR067: Telegram unavailable.
        """
        await get_telegram_channel()
        return await s2a(telegram.get_connect_link)(info.context['user'])

    @sb.mutation(description='ALL')
    @permission_required('ALL')
    async def disconnect_telegram(
        root, info: Info
    ) -> outputs.SuccessResponse:
        user = info.context['user']
        user.telegram_chat_id = None
        await user.asave(update_fields=['telegram_chat_id'])
        return outputs.SuccessResponse(success=True)

    @sb.mutation(description='ADMIN')
    @permission_required('ADMIN')
    async def update_notification_channel(
        root, info: Info,
        data: inputs.UpdateNotificationChannel
    ) -> outputs.NotificationChannel:
        """Rows can't be added or deleted. ERR066: PUSH/EMAIL stay active."""
        check_texts(data, {'name': 50})
        channel = await models.NotificationChannel.objects.filter(
            pk=data.id
        ).afirst()
        assert channel, dumps({'code': 'ERR030'})
        core = channel.code in utils.CORE_CHANNELS
        assert not (core and data.is_active is False), dumps({'code': 'ERR066'})
        utils.set_attributes(channel, data, ignored=['id'], set_nulls=False)
        await channel.asave()
        activate(info.context['user'].language)
        return channel

    @sb.mutation(description='ADMIN')
    @permission_required('ADMIN')
    async def update_notification_event(
        root, info: Info,
        data: inputs.UpdateNotificationEvent
    ) -> outputs.NotificationEvent:
        """Rows can't be added or deleted. Invalid rules: ERR030."""
        check_texts(data, {'name': 100, 'description': 200})
        event = await models.NotificationEvent.objects.filter(
            pk=data.id
        ).afirst()
        assert event, dumps({'code': 'ERR030'})
        if data.rules is not None and data.rules is not sb.UNSET:
            codes = models.NotificationChannel.objects.values_list(
                'code', flat=True
            )
            channel_codes = {code async for code in codes}
            event.rules = get_rules(data.rules, channel_codes)
        ignored = ['id', 'rules']
        utils.set_attributes(event, data, ignored=ignored, set_nulls=False)
        await event.asave()
        activate(info.context['user'].language)
        return event
