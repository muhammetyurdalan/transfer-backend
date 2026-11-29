from transfer.settings.base import *


# Security Settings

DEBUG = False
SECRET_KEY = 'test-secret-key'
JWT_SECRET = 'test-jwt-secret-with-at-least-32-bytes-length'
FERNET_KEY = 'PrfC6-ryvvydMXHK6qp8cCLvYkLu-CaRwE7hmxCd6t4='
PSP_MS_URL = 'https://psp.test'
MAIL_MS_URL = 'https://mail.test/mail/v1/sendTransferEmail'
MS_ACCESS_TOKEN = 'test-ms-access-token'
TELEGRAM_BOT_USERNAME = 'test_transfer_bot'
TELEGRAM_MS_URL = 'https://telegram.test/telegram/v1/sendMessage'
TELEGRAM_WEBHOOK_SECRET = 'test-telegram-secret'
GOOGLE_CLIENT_IDS = ['test-google-client-id']
MICROSOFT_CLIENT_IDS = ['test-microsoft-client-id']


# Databases

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': BASE_DIR / 'test.sqlite3',
    }
}


# Channels / Celery: in-process

CHANNEL_LAYERS = {
    'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}
}

# Cache: in-process, no Redis needed

CACHES = {
    'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}
}
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']


# Files / Push: local storage, no FCM

USE_S3 = False
STORAGES['default'] = {
    'BACKEND': 'django.core.files.storage.FileSystemStorage',
}
FCM_ENABLED = False
