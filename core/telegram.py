"""
Telegram notifications: connecting a user's chat to their account.

connectTelegram creates a one-time code (cache, TELEGRAM_CONNECT_MINUTES)
and returns the t.me/<bot>?start=<code> link. Telegram posts the user's
/start <code> message to the webhook (process_telegram_update, secret in
X-Telegram-Bot-Api-Secret-Token), which saves the chat on the user.
"""
from asgiref.sync import sync_to_async as s2a
from django.conf import settings
from django.core.cache import cache
from django.http import (
    HttpResponse, HttpResponseBadRequest, HttpResponseForbidden,
    HttpResponseNotAllowed
)
from django.utils.translation import activate, gettext, gettext_noop
from hmac import compare_digest
from json import loads
from logging import getLogger
from secrets import token_urlsafe
from core import enums, models


logger = getLogger(__name__)
CACHE_PREFIX = 'telegram-connect:'

CONNECTED = gettext_noop(
    'Your Telegram is connected, you will get the notifications you choose '
    'here.'
)
INVALID_LINK = gettext_noop(
    'This link is invalid or expired. Create a new one from the notification '
    'preferences.'
)


def get_connect_link(user):
    """One-time link, a new one replaces nothing (each expires itself)."""
    code = token_urlsafe(24)
    timeout = settings.TELEGRAM_CONNECT_MINUTES * 60
    cache.set(f'{CACHE_PREFIX}{code}', user.pk, timeout)
    return f'https://t.me/{settings.TELEGRAM_BOT_USERNAME}?start={code}'


def pop_connect_code(code):
    key = f'{CACHE_PREFIX}{code}'
    user_id = cache.get(key)
    cache.delete(key)
    return user_id


def get_start_code(update):
    """(chat id, /start code, sender's language) of a private message."""
    message = update.get('message') or {}
    chat = message.get('chat') or {}
    text = (message.get('text') or '').strip()
    if chat.get('type') != 'private' or not text.startswith('/start'):
        return None, None, None
    parts = text.split(maxsplit=1)
    code = parts[1].strip() if len(parts) > 1 else ''
    language = ((message.get('from') or {}).get('language_code') or '')[:2]
    return str(chat.get('id') or ''), code, language


async def connect_chat(chat_id, code, language):
    from core.tasks import send_telegram
    user_id = await s2a(pop_connect_code)(code) if code else None
    user = user_id and await models.User.objects.filter(
        pk=user_id, is_active=True
    ).afirst()
    if not user:
        languages = enums.Language.values
        activate(language if language in languages else enums.Language.EN)
        await s2a(send_telegram.delay)(None, chat_id, gettext(INVALID_LINK))
        return
    # A chat belongs to one account
    await models.User.objects.filter(telegram_chat_id=chat_id).exclude(
        pk=user.pk
    ).aupdate(telegram_chat_id=None)
    user.telegram_chat_id = chat_id
    await user.asave(update_fields=['telegram_chat_id'])
    activate(user.language)
    await s2a(send_telegram.delay)(user.pk, chat_id, gettext(CONNECTED))


async def process_telegram_update(request):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    secret = request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
    expected = settings.TELEGRAM_WEBHOOK_SECRET
    if not (expected and compare_digest(secret, expected)):
        return HttpResponseForbidden()
    try:
        update = loads(request.body)
    except ValueError:
        return HttpResponseBadRequest()
    if not isinstance(update, dict):
        return HttpResponseBadRequest()
    chat_id, code, language = get_start_code(update)
    if chat_id:
        await connect_chat(chat_id, code, language)
    # Telegram retries non-2xx responses, other updates are ignored
    return HttpResponse('OK')
