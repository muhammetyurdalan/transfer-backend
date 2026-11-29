from modeltranslation.translator import TranslationOptions, register
from core import models


@register(models.VehicleCategory)
class VehicleCategoryTranslationOptions(TranslationOptions):
    fields = ('name', 'description')


@register(models.NotificationChannel)
class NotificationChannelTranslationOptions(TranslationOptions):
    fields = ('name', )


@register(models.NotificationEvent)
class NotificationEventTranslationOptions(TranslationOptions):
    fields = ('name', 'description')


@register(models.Reason)
class ReasonTranslationOptions(TranslationOptions):
    fields = ('description', )
