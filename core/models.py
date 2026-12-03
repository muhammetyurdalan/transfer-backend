from datetime import timedelta
from django.conf import settings
from decimal import Decimal
from django.contrib.auth.models import AbstractBaseUser
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from strawberry_django.descriptors import model_property
from typing import Optional
from uuid import uuid4
from core import enums
from core.managers import (
    TransferQuerySet, UserManager, VehicleCategoryQuerySet, VehicleQuerySet
)


ZERO = Decimal('0.00')
DECIMAL_10 = {'max_digits': 10, 'decimal_places': 2}
DECIMAL_10_ZERO = {'max_digits': 10, 'decimal_places': 2, 'default': ZERO}
COORDINATE = {'max_digits': 9, 'decimal_places': 6}


def upload_to(instance, filename):
    folder = instance.__class__.__name__.lower()
    extension = filename.split('.')[-1]
    return f'{folder}/{uuid4()}.{extension}'


class State(models.Model):
    name = models.CharField(max_length=50)
    code = models.CharField(max_length=4, unique=True)
    psp = models.CharField(max_length=20)
    customer_imposed_hours = models.JSONField(default=list)
    customer_imposed_rates = models.JSONField(
        default=list,
        encoder=DjangoJSONEncoder
    )
    driver_buffer_minutes = models.PositiveSmallIntegerField(default=30)
    allow_multiple_vehicles = models.BooleanField(
        default=False,
        help_text='Customers may book several vehicles of a category'
    )
    payment_enabled = models.BooleanField(
        default=True,
        help_text='Transfers are paid online. Off: customers confirm without '
        'paying (the fare is collected outside the app) and tips are off'
    )
    allow_unconditional_refund = models.BooleanField(
        default=False,
        help_text='Customers may buy a cancellation protection at payment'
    )
    cancel_price_rate = models.DecimalField(
        max_digits=5, decimal_places=4, default=ZERO,
        help_text='Share (0-1) of the price paid for the cancellation '
        'protection (Transfer.cancel_price)'
    )
    round_trip_enabled = models.BooleanField(
        default=False,
        help_text='Customers may book a return transfer with the transfer '
        '(round trip)'
    )
    round_trip_discount_rate = models.DecimalField(
        max_digits=5, decimal_places=4, default=ZERO,
        help_text='Discount (0-1) on the return transfer of a round trip '
        '(Transfer.discount_amount)'
    )
    name_plate_enabled = models.BooleanField(
        default=False,
        help_text='Customers may order a name plate (meet and greet sign) '
        'for an airport pickup (Transfer.name_plate)'
    )
    name_plate_price = models.DecimalField(
        **DECIMAL_10, default=Decimal('5.00'),
        help_text='Price of a name plate, in name_plate_currency'
    )
    name_plate_currency = models.CharField(
        max_length=3,
        choices=enums.Currency.choices,
        default=enums.Currency.EUR,
        help_text='Offered only with a vehicle category of this currency'
    )

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class City(models.Model):
    state = models.ForeignKey(
        State,
        related_name='cities',
        on_delete=models.CASCADE
    )
    name = models.CharField(max_length=50)

    class Meta:
        ordering = ['name']
        verbose_name_plural = 'cities'

    def __str__(self):
        return self.name


class District(models.Model):
    city = models.ForeignKey(
        City,
        related_name='districts',
        on_delete=models.CASCADE
    )
    name = models.CharField(max_length=50)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        indexes = [models.Index(fields=['name'])]

    def __str__(self):
        return self.name


class User(AbstractBaseUser):
    role = models.CharField(
        max_length=10,
        choices=enums.Role.choices,
        default=enums.Role.CUSTOMER
    )
    email = models.EmailField(max_length=100, unique=True)
    first_name = models.CharField(max_length=50)
    last_name = models.CharField(max_length=50)
    phone = models.CharField(max_length=20, blank=True)
    language = models.CharField(
        max_length=2,
        choices=enums.Language.choices,
        default=enums.Language.EN
    )
    profile_image = models.FileField(upload_to=upload_to, blank=True)
    psp_data = models.JSONField(default=dict)
    status = models.CharField(
        max_length=10,
        choices=enums.VerifyStatus.choices,
        default=enums.VerifyStatus.PENDING
    )
    is_active = models.BooleanField(default=True)
    is_guest = models.BooleanField(
        default=False,
        help_text='Created by a booking without an account: no password, '
        'email not verified, no session. Signing up, social sign in or a '
        'password reset claims it'
    )
    token_version = models.PositiveIntegerField(
        default=0,
        help_text='Tokens carry it, raising it signs out every session'
    )
    telegram_chat_id = models.CharField(
        max_length=32, blank=True, null=True,
        help_text='Set by the Telegram bot (connectTelegram link)'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    districts = models.ManyToManyField(District, related_name='users')

    objects = UserManager()
    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = []

    def __str__(self):
        return f'{self.first_name} {self.last_name}'

    def has_perm(self, perm, obj=None):
        return True

    def has_module_perms(self, app_label):
        return True

    @property
    def is_staff(self):
        return self.role == enums.Role.ADMIN

    @model_property(only=['first_name', 'last_name'])
    def name(self) -> Optional[str]:
        return f'{self.first_name} {self.last_name}'


class Invitation(models.Model):
    """
    A customer invitation sent by ADMIN/STAFF/OPERATOR. The email carries a
    secret that signs the receiver up without email verification. ACCEPTED
    once the receiver signs up, PENDING ones past expires_at are expired.
    """
    sender = models.ForeignKey(
        User,
        related_name='invitations_sent',
        on_delete=models.SET_NULL,
        blank=True, null=True
    )
    receiver = models.ForeignKey(
        User,
        related_name='invitations_received',
        on_delete=models.SET_NULL,
        blank=True, null=True
    )
    receiver_role = models.CharField(
        max_length=10,
        choices=enums.Role.choices,
        default=enums.Role.CUSTOMER
    )
    receiver_email = models.EmailField(max_length=100)
    language = models.CharField(
        max_length=2,
        choices=enums.Language.choices,
        default=enums.Language.EN
    )
    status = models.CharField(
        max_length=10,
        choices=enums.InvitationStatus.choices,
        default=enums.InvitationStatus.PENDING
    )
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f'{self.receiver_email}, {self.status}'


class Notification(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='notifications'
    )
    title = models.CharField(max_length=100)
    body = models.TextField()
    action = models.CharField(
        max_length=30,
        choices=enums.Action.choices,
        blank=True, null=True
    )
    data = models.JSONField(default=dict, encoder=DjangoJSONEncoder)
    is_seen = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [models.Index(fields=['user', 'is_seen'])]

    def __str__(self):
        return f'user_id: {self.user_id}, title: {self.title}'


class VehicleCategory(models.Model):
    name = models.CharField(max_length=50)
    description = models.TextField(blank=True)
    image = models.FileField(upload_to=upload_to, blank=True)
    max_passengers = models.PositiveSmallIntegerField()
    max_luggage = models.PositiveSmallIntegerField()
    child_seat_capacity = models.PositiveSmallIntegerField(default=0)
    is_wheelchair_accessible = models.BooleanField(default=False)
    base_fare = models.DecimalField(**DECIMAL_10_ZERO)
    per_km_price = models.DecimalField(**DECIMAL_10_ZERO)
    per_minute_price = models.DecimalField(**DECIMAL_10_ZERO)
    minimum_fare = models.DecimalField(**DECIMAL_10_ZERO)
    currency = models.CharField(
        max_length=3,
        choices=enums.Currency.choices,
        default=enums.Currency.TRY
    )
    order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = VehicleCategoryQuerySet.as_manager()

    class Meta:
        ordering = ['order', 'id']
        verbose_name_plural = 'vehicle categories'

    def __str__(self):
        return self.name

    def get_price(self, distance, duration):
        price = (
            self.base_fare
            + self.per_km_price * Decimal(distance)
            + self.per_minute_price * Decimal(duration)
        )
        price = Decimal(int(float(price) / 5 + 0.5) * 5)
        return max(price, self.minimum_fare).quantize(ZERO)


class Vehicle(models.Model):
    driver = models.ForeignKey(
        User,
        related_name='vehicles',
        on_delete=models.CASCADE
    )
    category = models.ForeignKey(
        VehicleCategory,
        related_name='vehicles',
        on_delete=models.PROTECT
    )
    plate = models.CharField(max_length=20, unique=True)
    brand = models.CharField(max_length=50)
    model = models.CharField(max_length=50)
    year = models.PositiveSmallIntegerField(blank=True, null=True)
    color = models.CharField(max_length=30, blank=True)
    image = models.FileField(upload_to=upload_to, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = VehicleQuerySet.as_manager()

    class Meta:
        ordering = ['plate']

    def __str__(self):
        return self.plate


class NotificationChannel(models.Model):
    """
    External notification channel. Rows come with migrations (code is used
    by the senders), ADMIN only edits them. PUSH and EMAIL can't be
    deactivated.
    """
    code = models.CharField(
        max_length=20, unique=True,
        choices=enums.NotificationChannelCode.choices
    )
    name = models.CharField(max_length=50)
    is_active = models.BooleanField(default=True)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return self.code


class NotificationEvent(models.Model):
    """
    Notified event. Rows come with migrations (code triggers them), ADMIN
    only edits them. rules: {role: {"allowed": [...], "required": [...],
    "default": [...]}} channel codes, required ⊆ default ⊆ allowed,
    required only PUSH/EMAIL. Roles missing from rules don't get it.
    Inactive: only in-app notifications.
    """
    code = models.CharField(
        max_length=30, unique=True,
        choices=enums.NotificationEventCode.choices
    )
    name = models.CharField(max_length=100)
    description = models.CharField(max_length=200, blank=True)
    rules = models.JSONField(default=dict)
    is_active = models.BooleanField(default=True)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return self.code


class UserNotificationSetting(models.Model):
    """A user's choice for an event's channel (missing: the default)."""
    user = models.ForeignKey(
        User,
        related_name='notification_settings',
        on_delete=models.CASCADE
    )
    event = models.ForeignKey(
        NotificationEvent,
        related_name='user_settings',
        on_delete=models.PROTECT
    )
    channel = models.ForeignKey(
        NotificationChannel,
        related_name='user_settings',
        on_delete=models.PROTECT
    )
    is_enabled = models.BooleanField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'event', 'channel'],
                name='unique_user_notification_setting'
            )
        ]


class Reason(models.Model):
    """Predefined reason the client lists (e.g. cancellation reasons)."""
    code = models.CharField(
        max_length=50, unique=True,
        help_text='snake_case key for filters, e.g. driver_vehicle_breakdown'
    )
    category = models.CharField(
        max_length=30,
        choices=enums.ReasonCategory.choices
    )
    description = models.CharField(max_length=200)
    order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(
        default=True,
        help_text='Inactive reasons are not listed but stay on transfers'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['category', 'order', 'id']

    def __str__(self):
        return self.description


class Transfer(models.Model):
    customer = models.ForeignKey(
        User,
        related_name='transfers',
        on_delete=models.CASCADE
    )
    operator = models.ForeignKey(
        User,
        related_name='operator_transfers',
        on_delete=models.SET_NULL,
        blank=True, null=True
    )
    vehicle_category = models.ForeignKey(
        VehicleCategory,
        related_name='transfers',
        on_delete=models.PROTECT,
        blank=True, null=True
    )
    status = models.CharField(
        max_length=10,
        choices=enums.TransferStatus.choices,
        default=enums.TransferStatus.PENDING
    )
    state = models.ForeignKey(
        State,
        related_name='transfers',
        on_delete=models.PROTECT,
        blank=True, null=True
    )
    pickup_district = models.ForeignKey(
        District,
        related_name='pickup_transfers',
        on_delete=models.PROTECT,
        blank=True, null=True
    )
    dropoff_district = models.ForeignKey(
        District,
        related_name='dropoff_transfers',
        on_delete=models.PROTECT,
        blank=True, null=True
    )
    pickup_address = models.CharField(max_length=255)
    pickup_latitude = models.DecimalField(**COORDINATE)
    pickup_longitude = models.DecimalField(**COORDINATE)
    dropoff_address = models.CharField(max_length=255)
    dropoff_latitude = models.DecimalField(**COORDINATE)
    dropoff_longitude = models.DecimalField(**COORDINATE)
    pickup_time = models.DateTimeField()
    end_time = models.DateTimeField(editable=False)
    distance = models.DecimalField(
        max_digits=8, decimal_places=2,
        help_text='Route distance in km'
    )
    duration = models.PositiveIntegerField(help_text='Route duration in minutes')
    passenger_count = models.PositiveSmallIntegerField(default=1)
    luggage_count = models.PositiveSmallIntegerField(default=0)
    child_seat_count = models.PositiveSmallIntegerField(default=0)
    needs_wheelchair = models.BooleanField(default=False)
    passenger_name = models.CharField(max_length=100)
    passenger_phone = models.CharField(max_length=20, blank=True)
    flight_number = models.CharField(max_length=10, blank=True)
    note = models.TextField(blank=True)
    vehicle_count = models.PositiveSmallIntegerField(
        default=1,
        help_text='Vehicles of vehicle_category paid for'
    )
    customer_price = models.DecimalField(
        **DECIMAL_10, blank=True, null=True,
        help_text='Vehicle price: unit price * vehicle_count'
    )
    cancel_price = models.DecimalField(
        **DECIMAL_10, default=ZERO,
        help_text='Cancellation protection (unconditional refund) fee, '
        'never refunded on a customer cancellation. 0: standard refund'
    )
    currency = models.CharField(
        max_length=3,
        choices=enums.Currency.choices,
        blank=True, null=True
    )
    discount_amount = models.DecimalField(
        **DECIMAL_10, default=ZERO,
        help_text='Round trip discount of a return transfer, deducted from '
        'the price'
    )
    return_of = models.OneToOneField(
        'self',
        related_name='return_transfer',
        on_delete=models.CASCADE,
        blank=True, null=True,
        help_text='Return transfer of a round trip: its outbound transfer. '
        'Paid, confirmed and cancelled with it'
    )
    is_offline_payment = models.BooleanField(
        default=False,
        help_text='Confirmed without an online payment (State.payment_enabled '
        'off), the fare is collected outside the app'
    )
    name_plate = models.CharField(
        max_length=100, blank=True,
        help_text='Text of the name plate the driver holds at the pickup '
        '(airport). Blank: no name plate'
    )
    name_plate_price = models.DecimalField(
        **DECIMAL_10, default=ZERO,
        help_text="Name plate fee, the state's name_plate_price when ordered"
    )
    psp_data = models.JSONField(default=dict, encoder=DjangoJSONEncoder)
    access_nonce = models.CharField(
        max_length=32, blank=True,
        help_text='Booked without an account: the booking link token is '
        'HMAC(SECRET_KEY, id:nonce). A new nonce revokes the link'
    )
    is_claimed = models.BooleanField(
        default=True,
        help_text="False: booked without an account with a registered "
        "customer's email, hidden from the customer until they claim it"
    )
    payer_name = models.CharField(max_length=100, blank=True)
    payer_email = models.EmailField(max_length=100, blank=True)
    payer_phone = models.CharField(max_length=20, blank=True)
    terms_accepted_at = models.DateTimeField(blank=True, null=True)
    cancellation_reason = models.ForeignKey(
        Reason,
        related_name='transfers',
        on_delete=models.PROTECT,
        blank=True, null=True
    )
    cancellation_reason_text = models.CharField(
        max_length=200, blank=True,
        help_text='Free text when no predefined reason fits ("Other")'
    )
    completed_at = models.DateTimeField(
        blank=True, null=True,
        help_text='When it became COMPLETED, starts the rating period'
    )
    pickup_reminder_sent_at = models.DateTimeField(
        blank=True, null=True,
        help_text='When the customer was emailed that the pickup is near '
        '(PICKUP_REMINDER_MINUTES), sent once'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TransferQuerySet.as_manager()

    class Meta:
        ordering = ['-pickup_time', '-id']
        indexes = [
            models.Index(fields=['status', 'pickup_time']),
        ]

    def __str__(self):
        return f'id: {self.id}, pickup: {self.pickup_time}'

    @property
    def price(self):
        """
        Total of this transfer: customer_price + cancel_price +
        name_plate_price - discount_amount (None before a choice).
        """
        if self.customer_price is None:
            return None
        extras = self.cancel_price + self.name_plate_price
        return self.customer_price + extras - self.discount_amount

    @property
    def has_unconditional_refund(self):
        return self.cancel_price > ZERO

    @property
    def is_guest_booking(self):
        return bool(self.access_nonce)

    @property
    def rating_deadline(self):
        """
        The customer can rate (and change the rating) until then, None
        unless COMPLETED. Transfers completed before completed_at existed
        count from end_time.
        """
        if self.status != enums.TransferStatus.COMPLETED:
            return None
        completed_at = self.completed_at or self.end_time
        return completed_at + timedelta(days=settings.RATING_DAYS)

    def save(self, *args, **kwargs):
        self.end_time = self.pickup_time + timedelta(minutes=self.duration)
        return super().save(*args, **kwargs)


class TransferRating(models.Model):
    """
    The customer's rating of a completed transfer (one per transfer, all its
    drivers share it), changeable until Transfer.rating_deadline.
    """
    transfer = models.OneToOneField(
        Transfer,
        related_name='rating',
        on_delete=models.CASCADE
    )
    user = models.ForeignKey(
        User,
        related_name='transfer_ratings',
        on_delete=models.CASCADE,
        help_text='The customer who rated'
    )
    stars = models.PositiveSmallIntegerField(help_text='1-5')
    comment = models.TextField(max_length=1000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(stars__gte=1, stars__lte=5),
                name='transfer_rating_stars_range'
            ),
        ]

    def __str__(self):
        return f'transfer: {self.transfer_id}, stars: {self.stars}'


class TransferDriver(models.Model):
    """
    A driver assignment of a transfer, at most Transfer.vehicle_count. An
    internal driver is a DRIVER user (with one of their vehicles), an
    external driver has no account and is kept as name, phone, plate and
    vehicle brand/model. The category is always the transfer's.
    """
    transfer = models.ForeignKey(
        Transfer,
        related_name='drivers',
        on_delete=models.CASCADE
    )
    driver = models.ForeignKey(
        User,
        related_name='transfer_drivers',
        on_delete=models.SET_NULL,
        blank=True, null=True,
        help_text='Empty for an external driver'
    )
    vehicle = models.ForeignKey(
        Vehicle,
        related_name='transfer_drivers',
        on_delete=models.PROTECT,
        blank=True, null=True
    )
    vehicle_category = models.ForeignKey(
        VehicleCategory,
        related_name='transfer_drivers',
        on_delete=models.PROTECT,
        blank=True, null=True,
        help_text="The transfer's vehicle category at assignment"
    )
    driver_name = models.CharField(max_length=100, blank=True)
    driver_phone = models.CharField(max_length=20, blank=True)
    plate = models.CharField(max_length=20, blank=True)
    vehicle_brand = models.CharField(max_length=50, blank=True)
    vehicle_model = models.CharField(max_length=50, blank=True)
    driver_price = models.DecimalField(**DECIMAL_10, blank=True, null=True)
    driver_price_currency = models.CharField(
        max_length=3,
        choices=enums.Currency.choices,
        blank=True, null=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']
        constraints = [
            models.UniqueConstraint(
                fields=['transfer', 'driver'],
                condition=models.Q(driver__isnull=False),
                name='unique_transfer_driver'
            ),
        ]

    def __str__(self):
        return f'transfer: {self.transfer_id}, driver: {self.driver_name}'

    @model_property(only=['driver_id'])
    def is_external(self) -> bool:
        return self.driver_id is None


class Leg(models.Model):
    transfer = models.ForeignKey(
        Transfer,
        related_name='legs',
        on_delete=models.CASCADE
    )
    start_latitude = models.DecimalField(max_digits=10, decimal_places=6)
    start_longitude = models.DecimalField(max_digits=10, decimal_places=6)
    start_address = models.TextField()
    start_time = models.DateTimeField()
    end_latitude = models.DecimalField(max_digits=10, decimal_places=6)
    end_longitude = models.DecimalField(max_digits=10, decimal_places=6)
    end_address = models.TextField()
    end_time = models.DateTimeField()
    order = models.PositiveSmallIntegerField()
    route = models.TextField(blank=True)

    class Meta:
        ordering = ['order', 'id']

    def __str__(self):
        return f'transfer_id: {self.transfer_id}, order: {self.order}'


class Transaction(models.Model):
    transfer = models.ForeignKey(
        Transfer,
        related_name='transactions',
        on_delete=models.CASCADE
    )
    user = models.ForeignKey(
        User,
        related_name='transactions',
        on_delete=models.CASCADE
    )
    category = models.CharField(
        max_length=10,
        choices=enums.TransactionCategory.choices
    )
    status = models.CharField(
        max_length=10,
        choices=enums.TransactionStatus.choices,
        default=enums.TransactionStatus.PENDING
    )
    driver = models.ForeignKey(
        User,
        related_name='tips',
        on_delete=models.SET_NULL,
        blank=True, null=True,
        help_text='Tip receiver (TIP and its refunds)'
    )
    parent = models.ForeignKey(
        'self',
        related_name='refunds',
        on_delete=models.CASCADE,
        blank=True, null=True
    )
    order_amount = models.DecimalField(**DECIMAL_10)
    currency = models.CharField(max_length=3, choices=enums.Currency.choices)
    order_id = models.CharField(max_length=100, blank=True)
    order_time = models.DateTimeField()
    note = models.TextField(blank=True)
    is_payout_sent = models.BooleanField(default=False)
    error_code = models.CharField(max_length=50, blank=True)

    class Meta:
        ordering = ['-order_time', '-id']

    def __str__(self):
        return f'transfer_id: {self.transfer_id}, category: {self.category}'


class Message(models.Model):
    transfer = models.ForeignKey(
        Transfer,
        related_name='messages',
        on_delete=models.CASCADE
    )
    sender = models.ForeignKey(
        User,
        related_name='sent_messages',
        on_delete=models.CASCADE
    )
    receivers = models.ManyToManyField(
        User,
        related_name='received_messages',
        through='ThroughMessage'
    )
    parent = models.ForeignKey(
        'self',
        related_name='replies',
        on_delete=models.CASCADE,
        blank=True, null=True
    )
    time = models.DateTimeField(auto_now_add=True)
    message = models.TextField(blank=True)
    location = models.TextField(blank=True)
    file = models.FileField(upload_to=upload_to, blank=True)
    status = models.CharField(
        max_length=10,
        choices=enums.MessageStatus.choices,
        default=enums.MessageStatus.SENT
    )
    is_edited = models.BooleanField(default=False)
    is_deleted = models.BooleanField(default=False)
    deleted_time = models.DateTimeField(blank=True, null=True)
    deleted_by = models.ForeignKey(
        User,
        related_name='deleted_messages',
        on_delete=models.SET_NULL,
        blank=True, null=True
    )

    class Meta:
        ordering = ['time', 'id']
        indexes = [
            models.Index(
                fields=['transfer'],
                name='undelivered_message_idx',
                condition=models.Q(status=enums.MessageStatus.SENT)
            )
        ]

    def __str__(self):
        return f'transfer_id: {self.transfer_id}, id: {self.id}'


class ThroughMessage(models.Model):
    transfer = models.ForeignKey(
        Transfer,
        related_name='through_messages',
        on_delete=models.CASCADE
    )
    message = models.ForeignKey(
        Message,
        related_name='through_messages',
        on_delete=models.CASCADE
    )
    receiver = models.ForeignKey(
        User,
        related_name='through_messages',
        on_delete=models.CASCADE
    )
    is_seen = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['message', 'receiver'],
                name='unique_message_receiver'
            )
        ]


class MessageReaction(models.Model):
    message = models.ForeignKey(
        Message,
        related_name='reactions',
        on_delete=models.CASCADE
    )
    user = models.ForeignKey(
        User,
        related_name='message_reactions',
        on_delete=models.CASCADE
    )
    emoji = models.CharField(
        max_length=10,
        choices=enums.ReactionEmoji.choices
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']
        constraints = [
            models.UniqueConstraint(
                fields=['message', 'user'],
                name='unique_message_reaction'
            )
        ]

    def __str__(self):
        return f'message_id: {self.message_id}, emoji: {self.emoji}'
