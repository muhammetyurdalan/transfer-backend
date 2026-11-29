from django.db import migrations


ALL = ['PUSH', 'EMAIL', 'TELEGRAM', 'WHATSAPP']
DEFAULT = ['PUSH', 'EMAIL']


def rule(required):
    return {'allowed': ALL, 'required': required, 'default': DEFAULT}


CHANNELS = [
    # code, is_active, order, names (en, tr, de, ru)
    ('PUSH', True, 1, (
        'Push notification', 'Anlık bildirim', 'Push-Benachrichtigung',
        'Push-уведомление'
    )),
    ('EMAIL', True, 2, ('Email', 'E-posta', 'E-Mail', 'Эл. почта')),
    ('TELEGRAM', False, 3, ('Telegram', 'Telegram', 'Telegram', 'Telegram')),
    ('WHATSAPP', False, 4, ('WhatsApp', 'WhatsApp', 'WhatsApp', 'WhatsApp')),
]

EVENTS = [
    ('TRANSFER_ACCEPTED', 1, (
        'Transfer confirmed', 'Transfer onaylandı', 'Transfer bestätigt',
        'Трансфер подтверждён'
    ), (
        'When a transfer is paid or confirmed',
        'Bir transfer ödendiğinde veya onaylandığında',
        'Wenn ein Transfer bezahlt oder bestätigt wird',
        'Когда трансфер оплачен или подтверждён'
    ), {
        'ADMIN': rule(['PUSH', 'EMAIL']),
        'STAFF': rule(['PUSH', 'EMAIL']),
        'OPERATOR': rule(['PUSH', 'EMAIL']),
        'CUSTOMER': rule(['EMAIL']),
    }),
    ('TRANSFER_CANCELLED', 2, (
        'Transfer cancelled', 'Transfer iptal edildi', 'Transfer storniert',
        'Трансфер отменён'
    ), (
        'When a transfer is cancelled or you are unassigned from it',
        'Bir transfer iptal edildiğinde veya transferden çıkarıldığınızda',
        'Wenn ein Transfer storniert wird oder Sie davon abgezogen werden',
        'Когда трансфер отменён или вас сняли с него'
    ), {
        'ADMIN': rule([]),
        'STAFF': rule([]),
        'OPERATOR': rule(['PUSH']),
        'DRIVER': rule(['PUSH']),
        'CUSTOMER': rule(['EMAIL']),
    }),
]

LANGUAGES = ('en', 'tr', 'de', 'ru')


def translated(field, values):
    fields = {f'{field}_{lang}': value for lang, value in zip(LANGUAGES, values)}
    fields[field] = values[0]
    return fields


def seed(apps, schema_editor):
    Channel = apps.get_model('core', 'NotificationChannel')
    Event = apps.get_model('core', 'NotificationEvent')
    for code, is_active, order, names in CHANNELS:
        Channel.objects.update_or_create(code=code, defaults={
            'is_active': is_active, 'order': order,
            **translated('name', names)
        })
    for code, order, names, descriptions, rules in EVENTS:
        Event.objects.update_or_create(code=code, defaults={
            'order': order, 'rules': rules, 'is_active': True,
            **translated('name', names),
            **translated('description', descriptions)
        })


class Migration(migrations.Migration):
    dependencies = [('core', '0025_notification_preferences')]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
