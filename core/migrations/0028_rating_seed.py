from django.db import migrations
from django.db.models import F


ALL = ['PUSH', 'EMAIL', 'TELEGRAM', 'WHATSAPP']
DEFAULT = ['PUSH', 'EMAIL']
RULE = {'allowed': ALL, 'required': [], 'default': DEFAULT}

EVENTS = [
    # code, order, names (en, tr, de, ru), descriptions, rules
    ('RATING_REQUEST', 3, (
        'Rate your transfer', 'Transferinizi değerlendirin',
        'Bewerten Sie Ihren Transfer', 'Оцените трансфер'
    ), (
        'When your transfer is completed, a request to rate it',
        'Transferiniz tamamlandığında değerlendirme isteği',
        'Nach Abschluss Ihres Transfers eine Bitte um Bewertung',
        'Просьба оценить трансфер после его завершения'
    ), {'CUSTOMER': RULE}),
    ('LOW_RATING', 4, (
        'Low rating', 'Düşük puan', 'Schlechte Bewertung', 'Низкая оценка'
    ), (
        'When a customer gives a transfer a low rating',
        'Bir müşteri transfere düşük puan verdiğinde',
        'Wenn ein Kunde einen Transfer schlecht bewertet',
        'Когда клиент ставит трансферу низкую оценку'
    ), {'ADMIN': RULE, 'STAFF': RULE, 'OPERATOR': RULE}),
]

LANGUAGES = ('en', 'tr', 'de', 'ru')


def translated(field, values):
    fields = {f'{field}_{lang}': value for lang, value in zip(LANGUAGES, values)}
    fields[field] = values[0]
    return fields


def seed(apps, schema_editor):
    Event = apps.get_model('core', 'NotificationEvent')
    for code, order, names, descriptions, rules in EVENTS:
        Event.objects.update_or_create(code=code, defaults={
            'order': order, 'rules': rules, 'is_active': True,
            **translated('name', names),
            **translated('description', descriptions)
        })
    # Already completed transfers: the rating period counts from end_time
    Transfer = apps.get_model('core', 'Transfer')
    Transfer.objects.filter(status='COMPLETED', completed_at__isnull=True).update(
        completed_at=F('end_time')
    )


def unseed(apps, schema_editor):
    Event = apps.get_model('core', 'NotificationEvent')
    Event.objects.filter(code__in=[event[0] for event in EVENTS]).delete()


class Migration(migrations.Migration):
    dependencies = [('core', '0027_transfer_rating')]
    operations = [migrations.RunPython(seed, unseed)]
