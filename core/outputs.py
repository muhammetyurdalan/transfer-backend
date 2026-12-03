from django.db.models import (
    Avg, Case, Count, DateTimeField, Exists, F, IntegerField, OuterRef, Q,
    QuerySet, Sum, Value, When
)
from django.conf import settings
from django.db.models.expressions import OrderBy
from datetime import timedelta
from django.utils import timezone
import strawberry as sb
import strawberry_django as sbd
from datetime import datetime
from decimal import Decimal
from django.db.models.fields.files import FieldFile
from strawberry import Info
from strawberry.permission import BasePermission, PermissionExtension
from strawberry_django.fields.types import field_type_map
from strawberry_django.ordering import Ordering
from typing import Any, List, Optional
from core import enums, models, utils
from core.decorators import get_user


for key, value in field_type_map.items():
    if 'AutoField' not in key.__name__:
        field_type_map[key] = Optional[value]


AUTHORIZED_ROLES = utils.AUTHORIZED_ROLES


class IsAuthorized(BasePermission):
    message = 'User is not authorized to see this field.'

    def has_permission(self, source: Any, info: Info, **kwargs) -> bool:
        user = get_user(info.context)
        if not user:
            return False
        return user.role in AUTHORIZED_ROLES or user.id == source.id


def private(permission=IsAuthorized, **kwargs):
    extension = PermissionExtension(
        permissions=[permission()], fail_silently=True
    )
    return sbd.field(extensions=[extension], **kwargs)


@sb.type
class SuccessResponse:
    success: bool


@sb.type
class SubscriptionResponse:
    action: enums.Action
    sender_id: Optional[sb.ID] = None
    message: Optional[str] = None
    notification_id: Optional[sb.ID] = None
    transfer_id: Optional[sb.ID] = None
    message_id: Optional[sb.ID] = None
    parent_id: Optional[sb.ID] = None
    location: Optional[str] = None
    file: Optional[str] = None
    message_ids: Optional[List[sb.ID]] = None
    message_status: Optional[enums.MessageStatus] = None


@sb.type
class CodeResponse:
    secret: str
    expire_seconds: int


# User

@sbd.filter_type(models.User)
class UserFilter:
    id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    role: Optional[sbd.BaseFilterLookup[enums.Role]] = sb.UNSET
    email: Optional[sbd.StrFilterLookup] = sb.UNSET
    first_name: Optional[sbd.StrFilterLookup] = sb.UNSET
    last_name: Optional[sbd.StrFilterLookup] = sb.UNSET
    phone: Optional[sbd.StrFilterLookup] = sb.UNSET
    is_active: Optional[bool] = sb.UNSET
    created_at: Optional[sbd.DatetimeFilterLookup] = sb.UNSET


@sbd.order_type(models.User)
class UserOrder:
    id: sb.auto
    email: sb.auto
    first_name: sb.auto
    last_name: sb.auto
    created_at: sb.auto


@sbd.type(
    models.User,
    exclude=[
        'password', 'last_login', 'psp_data', 'telegram_chat_id',
        'notification_settings', 'transfer_ratings'
    ]
)
class User:
    role: Optional[enums.Role]
    status: Optional[enums.VerifyStatus]
    language: Optional[enums.Language]
    profile_image: Optional[str]
    name: Optional[str]
    email: Optional[str] = private()
    phone: Optional[str] = private()
    @sbd.field(
        extensions=[PermissionExtension(
            permissions=[IsAuthorized()], fail_silently=True
        )],
        only=['role'],
        description="Driver: average stars of the rated transfers they were "
        "assigned to (null without ratings). ADMIN, STAFF, OPERATOR, self"
    )
    async def rating_average(self) -> Optional[float]:
        average, _ = await get_driver_rating(self)
        return average

    @sbd.field(
        extensions=[PermissionExtension(
            permissions=[IsAuthorized()], fail_silently=True
        )],
        only=['role'],
        description='Driver: number of rated transfers they were assigned to'
    )
    async def rating_count(self) -> Optional[int]:
        _, count = await get_driver_rating(self)
        return count


async def get_driver_rating(user):
    """(average stars, count) of the ratings of the transfers user drove."""
    if user.role != enums.Role.DRIVER:
        return None, None
    if not hasattr(user, '_driver_rating'):
        ratings = models.TransferRating.objects.filter(
            transfer__drivers__driver_id=user.pk
        )
        stats = await ratings.aaggregate(average=Avg('stars'), count=Count('id'))
        user._driver_rating = (stats['average'], stats['count'])
    return user._driver_rating


@sb.type
class UsersPaginated:
    users: Optional[List[User]]
    count: Optional[int]


@sb.type
class SignInResponse:
    user: User
    token: str


# Invitation

@sbd.filter_type(models.Invitation)
class InvitationFilter:
    id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    receiver_email: Optional[sbd.StrFilterLookup] = sb.UNSET
    status: Optional[sbd.BaseFilterLookup[enums.InvitationStatus]] = sb.UNSET
    sender_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    created_at: Optional[sbd.DatetimeFilterLookup] = sb.UNSET
    expires_at: Optional[sbd.DatetimeFilterLookup] = sb.UNSET


@sbd.order_type(models.Invitation)
class InvitationOrder:
    id: sb.auto
    receiver_email: sb.auto
    status: sb.auto
    created_at: sb.auto
    expires_at: sb.auto


@sbd.type(models.Invitation, fields='__all__')
class Invitation:
    sender_id: Optional[sb.ID]
    sender: Optional[User]
    receiver_id: Optional[sb.ID]
    receiver: Optional[User]
    receiver_role: Optional[enums.Role]
    language: Optional[enums.Language]
    status: Optional[enums.InvitationStatus]


@sb.type
class InvitationsPaginated:
    invitations: Optional[List[Invitation]]
    count: Optional[int]


@sb.type
class InvitationInfo:
    email: str
    language: enums.Language


# Notification

@sbd.filter_type(models.Notification)
class NotificationFilter:
    id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    action: Optional[sbd.BaseFilterLookup[enums.Action]] = sb.UNSET
    is_seen: Optional[bool] = sb.UNSET
    created_at: Optional[sbd.DatetimeFilterLookup] = sb.UNSET


@sbd.order_type(models.Notification)
class NotificationOrder:
    id: sb.auto
    created_at: sb.auto


@sbd.type(models.Notification, exclude=['user'])
class Notification:
    user_id: sb.ID
    action: Optional[enums.Action]


@sb.type
class NotificationsPaginated:
    notifications: Optional[List[Notification]]
    count: Optional[int]


@sb.type
class NotificationRule:
    role: enums.Role
    allowed: List[enums.NotificationChannelCode]
    required: List[enums.NotificationChannelCode]
    default: List[enums.NotificationChannelCode]


@sbd.type(models.NotificationChannel, exclude=['user_settings'])
class NotificationChannel:
    code: enums.NotificationChannelCode
    name: Optional[str] = sbd.field(
        only=['name', 'name_en', 'name_tr', 'name_de', 'name_ru']
    )
    name_en: Optional[str]
    name_tr: Optional[str]
    name_de: Optional[str]
    name_ru: Optional[str]

    @sb.field(description='Its sender is set up (.env)')
    def is_configured(self) -> bool:
        return utils.is_channel_configured(self.code)

    @sb.field(description='PUSH/EMAIL: always active, can be required')
    def is_core(self) -> bool:
        return self.code in utils.CORE_CHANNELS


@sbd.type(models.NotificationEvent, exclude=['user_settings', 'rules'])
class NotificationEvent:
    code: enums.NotificationEventCode
    name: Optional[str] = sbd.field(
        only=['name', 'name_en', 'name_tr', 'name_de', 'name_ru']
    )
    description: Optional[str] = sbd.field(
        only=[
            'description', 'description_en', 'description_tr',
            'description_de', 'description_ru'
        ]
    )
    name_en: Optional[str]
    name_tr: Optional[str]
    name_de: Optional[str]
    name_ru: Optional[str]
    description_en: Optional[str]
    description_tr: Optional[str]
    description_de: Optional[str]
    description_ru: Optional[str]

    @sbd.field(only=['rules'])
    def rules(self) -> List[NotificationRule]:
        return [
            NotificationRule(
                role=role,
                allowed=self.rules[role].get('allowed', []),
                required=self.rules[role].get('required', []),
                default=self.rules[role].get('default', [])
            )
            for role in enums.Role.values if role in self.rules
        ]


@sb.type
class ChannelPreference:
    channel: enums.NotificationChannelCode
    name: str
    required: bool = sb.field(description='Can\'t be turned off')
    enabled: bool = sb.field(
        description='Saved choice or the default (TELEGRAM sends only while '
        'connected)'
    )


@sb.type
class EventPreference:
    event: enums.NotificationEventCode
    name: str
    description: str
    channels: List[ChannelPreference] = sb.field(
        description='Available channels of the event for the user\'s role'
    )


@sb.type
class NotificationPreferences:
    events: List[EventPreference]
    telegram_available: bool = sb.field(
        description='Telegram is active and set up (show the connect card)'
    )
    telegram_connected: bool


# Vehicle category

@sbd.filter_type(models.VehicleCategory)
class VehicleCategoryFilter:
    id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    name: Optional[sbd.StrFilterLookup] = sb.UNSET
    currency: Optional[sbd.BaseFilterLookup[enums.Currency]] = sb.UNSET
    max_passengers: Optional[sbd.ComparisonFilterLookup[int]] = sb.UNSET
    max_luggage: Optional[sbd.ComparisonFilterLookup[int]] = sb.UNSET
    is_wheelchair_accessible: Optional[bool] = sb.UNSET
    is_active: Optional[bool] = sb.UNSET


@sbd.order_type(models.VehicleCategory)
class VehicleCategoryOrder:
    id: sb.auto
    order: sb.auto
    max_passengers: sb.auto
    created_at: sb.auto


@sbd.type(
    models.VehicleCategory,
    exclude=['vehicles', 'transfers', 'transfer_drivers']
)
class VehicleCategory:
    name: Optional[str] = sbd.field(
        only=['name', 'name_en', 'name_tr', 'name_de', 'name_ru']
    )
    description: Optional[str] = sbd.field(
        only=[
            'description', 'description_en', 'description_tr',
            'description_de', 'description_ru'
        ]
    )
    name_en: Optional[str]
    name_tr: Optional[str]
    name_de: Optional[str]
    name_ru: Optional[str]
    description_en: Optional[str]
    description_tr: Optional[str]
    description_de: Optional[str]
    description_ru: Optional[str]
    image: Optional[str]
    currency: Optional[enums.Currency]


@sbd.type(models.Reason, exclude=['transfers'])
class Reason:
    id: sb.ID
    code: str
    category: enums.ReasonCategory
    description: Optional[str] = sbd.field(
        only=[
            'description', 'description_en', 'description_tr',
            'description_de', 'description_ru'
        ]
    )
    description_en: Optional[str]
    description_tr: Optional[str]
    description_de: Optional[str]
    description_ru: Optional[str]
    order: int
    is_active: bool
    created_at: sb.auto


@sb.type
class VehicleCategoriesPaginated:
    vehicle_categories: Optional[List[VehicleCategory]]
    count: Optional[int]


# Location

@sbd.filter_type(models.State)
class StateFilter:
    id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    name: Optional[sbd.StrFilterLookup] = sb.UNSET
    code: Optional[sbd.StrFilterLookup] = sb.UNSET
    psp: Optional[sbd.StrFilterLookup] = sb.UNSET


@sbd.order_type(models.State)
class StateOrder:
    id: sb.auto
    name: sb.auto
    code: sb.auto


@sbd.type(models.State, exclude=['cities', 'transfers'])
class State:
    pass


@sb.type
class StatesPaginated:
    states: Optional[List[State]]
    count: Optional[int]


@sbd.filter_type(models.City)
class CityFilter:
    id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    name: Optional[sbd.StrFilterLookup] = sb.UNSET
    state_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET


@sbd.order_type(models.City)
class CityOrder:
    id: sb.auto
    name: sb.auto


@sbd.type(models.City, exclude=['districts'])
class City:
    state_id: sb.ID
    state: Optional[State]


@sb.type
class CitiesPaginated:
    cities: Optional[List[City]]
    count: Optional[int]


@sbd.filter_type(models.District)
class DistrictFilter:
    id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    name: Optional[sbd.StrFilterLookup] = sb.UNSET
    city_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    is_active: Optional[bool] = sb.UNSET

    @sbd.filter_field
    def state_id(
        self, value: Optional[sb.ID], prefix: str
    ) -> Q:
        return Q(**{f'{prefix}city__state_id': value})


@sbd.order_type(models.District)
class DistrictOrder:
    id: sb.auto
    name: sb.auto


@sbd.type(
    models.District,
    exclude=['pickup_transfers', 'dropoff_transfers', 'users']
)
class District:
    city_id: sb.ID
    city: Optional[City]


@sb.type
class DistrictsPaginated:
    districts: Optional[List[District]]
    count: Optional[int]


# Vehicle

@sbd.filter_type(models.Vehicle)
class VehicleFilter:
    id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    driver_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    category_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    plate: Optional[sbd.StrFilterLookup] = sb.UNSET
    brand: Optional[sbd.StrFilterLookup] = sb.UNSET
    is_active: Optional[bool] = sb.UNSET


@sbd.order_type(models.Vehicle)
class VehicleOrder:
    id: sb.auto
    plate: sb.auto
    created_at: sb.auto


@sbd.type(models.Vehicle, exclude=['transfer_drivers'])
class Vehicle:
    driver_id: sb.ID
    category_id: sb.ID
    driver: Optional[User]
    category: Optional[VehicleCategory]
    image: Optional[str]


@sb.type
class VehiclesPaginated:
    vehicles: Optional[List[Vehicle]]
    count: Optional[int]


# Transfer

@sbd.filter_type(models.Transfer)
class TransferFilter:
    id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    status: Optional[sbd.BaseFilterLookup[enums.TransferStatus]] = sb.UNSET
    customer_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    operator_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    vehicle_category_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    state_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    pickup_district_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    dropoff_district_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    pickup_time: Optional[sbd.DatetimeFilterLookup] = sb.UNSET
    pickup_address: Optional[sbd.StrFilterLookup] = sb.UNSET
    dropoff_address: Optional[sbd.StrFilterLookup] = sb.UNSET
    passenger_name: Optional[sbd.StrFilterLookup] = sb.UNSET
    flight_number: Optional[sbd.StrFilterLookup] = sb.UNSET
    created_at: Optional[sbd.DatetimeFilterLookup] = sb.UNSET
    cancellation_reason_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    AND: Optional[List['TransferFilter']]
    OR: Optional[List['TransferFilter']]
    NOT: Optional[List['TransferFilter']]
    
    @sbd.filter_field
    def has_driver(self, value: bool, prefix: str) -> Q:
        """Has at least one (internal or external) driver."""
        drivers = models.TransferDriver.objects.filter(transfer=OuterRef('pk'))
        return Q(Exists(drivers)) if value else ~Q(Exists(drivers))

    @sbd.filter_field
    def driver_id(self, value: sb.ID, prefix: str) -> Q:
        """One of the transfer's internal drivers."""
        drivers = models.TransferDriver.objects.filter(
            transfer=OuterRef('pk'), driver_id=value
        )
        return Q(Exists(drivers))

    @sbd.filter_field
    def vehicle_id(self, value: sb.ID, prefix: str) -> Q:
        drivers = models.TransferDriver.objects.filter(
            transfer=OuterRef('pk'), vehicle_id=value
        )
        return Q(Exists(drivers))

    @sbd.filter_field
    def cancellation_reason_code(self, value: List[str], prefix: str) -> Q:
        """Cancelled with one of these Reason codes."""
        return Q(**{f'{prefix}cancellation_reason__code__in': value})

    @sbd.filter_field
    def has_cancellation_reason_text(self, value: bool, prefix: str) -> Q:
        """Cancelled with a free text ("Other")."""
        q = Q(**{f'{prefix}cancellation_reason_text': ''})
        return ~q if value else q

    @sbd.filter_field
    def is_return(self, value: bool, prefix: str) -> Q:
        """The return transfer of a round trip."""
        return Q(**{f'{prefix}return_of__isnull': not value})

    @sbd.filter_field
    def has_return(self, value: bool, prefix: str) -> Q:
        """The outbound transfer of a round trip."""
        return Q(**{f'{prefix}return_transfer__isnull': not value})

    @sbd.filter_field
    def has_rating(self, value: bool, prefix: str) -> Q:
        """The customer has rated the transfer."""
        return Q(**{f'{prefix}rating__isnull': not value})

    @sbd.filter_field
    def rating_open(self, value: bool, prefix: str) -> Q:
        """COMPLETED and its ratingDeadline has not passed (still rateable)."""
        since = timezone.now() - timedelta(days=settings.RATING_DAYS)
        q = Q(**{f'{prefix}status': enums.TransferStatus.COMPLETED}) & (
            Q(**{f'{prefix}completed_at__gte': since}) | Q(**{
                f'{prefix}completed_at__isnull': True,
                f'{prefix}end_time__gte': since
            })
        )
        return q if value else ~q


@sbd.order_type(models.Transfer)
class TransferOrder:
    id: sb.auto
    pickup_time: sb.auto
    created_at: sb.auto
    completed_at: sb.auto

    @sbd.order_field(
        description='Closeness to now. ASC: upcoming first (soonest first), '
        'then past (most recent first). DESC: the reverse.'
    )
    def pickup_proximity(
        self, info: Info, queryset: QuerySet, value: Ordering, prefix: str
    ) -> tuple[QuerySet, list[OrderBy]]:
        field = f'{prefix}pickup_time'
        upcoming = Q(**{f'{field}__gte': timezone.now()})
        queryset = queryset.alias(
            _pickup_past=Case(
                When(upcoming, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            ),
            _pickup_upcoming=Case(
                When(upcoming, then=F(field)),
                default=None,
                output_field=DateTimeField(),
            ),
        )
        if value.name.startswith('ASC'):
            return queryset, [
                F('_pickup_past').asc(),
                F('_pickup_upcoming').asc(nulls_last=True),
                F(field).desc(nulls_last=True),
            ]
        return queryset, [
            F('_pickup_past').desc(),
            F('_pickup_upcoming').desc(nulls_last=True),
            F(field).asc(nulls_last=True),
        ]


@sbd.type(models.Leg, exclude=['transfer'])
class Leg:
    transfer_id: sb.ID


@sbd.type(models.TransferDriver, exclude=['transfer'])
class TransferDriver:
    transfer_id: sb.ID
    driver_id: Optional[sb.ID]
    vehicle_id: Optional[sb.ID]
    vehicle_category_id: Optional[sb.ID]
    driver: Optional[User]
    vehicle: Optional[Vehicle]
    vehicle_category: Optional[VehicleCategory]
    driver_price_currency: Optional[enums.Currency]
    is_external: bool = sbd.field(description='No user account (driverId is empty)')


@sbd.filter_type(models.TransferRating)
class TransferRatingFilter:
    transfer_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    stars: Optional[sbd.ComparisonFilterLookup[int]] = sb.UNSET
    created_at: Optional[sbd.DatetimeFilterLookup] = sb.UNSET

    @sbd.filter_field
    def driver_id(self, value: sb.ID, prefix: str) -> Q:
        """One of the transfer's internal drivers."""
        drivers = models.TransferDriver.objects.filter(
            transfer_id=OuterRef(f'{prefix}transfer_id'), driver_id=value
        )
        return Q(Exists(drivers))

    @sbd.filter_field
    def operator_id(self, value: sb.ID, prefix: str) -> Q:
        return Q(**{f'{prefix}transfer__operator_id': value})

    @sbd.filter_field
    def has_comment(self, value: bool, prefix: str) -> Q:
        q = Q(**{f'{prefix}comment': ''})
        return ~q if value else q


@sbd.order_type(models.TransferRating)
class TransferRatingOrder:
    id: sb.auto
    stars: sb.auto
    created_at: sb.auto
    updated_at: sb.auto


@sbd.type(models.TransferRating, exclude=['user'])
class TransferRating:
    transfer_id: sb.ID
    user_id: sb.ID
    transfer: 'Transfer'
    comment: Optional[str] = sbd.field(
        description='ADMIN, STAFF, OPERATOR and the customer, null for drivers'
    )


@sb.type
class TransferRatingsPaginated:
    ratings: Optional[List[TransferRating]]
    count: Optional[int]
    average: Optional[float] = sb.field(
        description='Average stars of the filtered ratings'
    )


@sbd.type(
    models.Transfer,
    exclude=[
        'messages', 'through_messages', 'transactions', 'psp_data',
        'access_nonce'
    ]
)
class Transfer:
    customer_id: sb.ID
    operator_id: Optional[sb.ID]
    vehicle_category_id: Optional[sb.ID]
    state_id: Optional[sb.ID]
    pickup_district_id: Optional[sb.ID]
    dropoff_district_id: Optional[sb.ID]
    customer: Optional[User]
    operator: Optional[User]
    drivers: List[TransferDriver]
    vehicle_category: Optional[VehicleCategory]
    state: Optional[State]
    pickup_district: Optional[District]
    dropoff_district: Optional[District]
    legs: Optional[List[Leg]]
    status: Optional[enums.TransferStatus]
    currency: Optional[enums.Currency]
    price: Optional[Decimal] = sbd.field(
        only=[
            'customer_price', 'cancel_price', 'name_plate_price',
            'discount_amount'
        ],
        description='Total of this transfer: customerPrice + cancelPrice + '
        'namePlatePrice - discountAmount (a round trip is paid at once: plus its return '
        "transfer's price)"
    )
    return_of_id: Optional[sb.ID] = sbd.field(
        description='Return transfer of a round trip: its outbound transfer'
    )
    return_of: Optional['Transfer'] = sbd.field(
        description='Return transfer of a round trip: its outbound transfer'
    )
    return_transfer: Optional['Transfer'] = sbd.field(
        description='Outbound transfer of a round trip: its return transfer, '
        'paid, confirmed and cancelled with it'
    )
    is_guest_booking: bool = sbd.field(
        only=['access_nonce'], description='Booked without an account'
    )
    cancellation_reason_id: Optional[sb.ID]
    cancellation_reason: Optional[Reason] = sbd.field(
        description="Predefined reason, description in the user's language"
    )

    @sbd.field(
        only=[
            'return_of_id', 'customer_price', 'cancel_price',
            'name_plate_price', 'discount_amount',
            'return_transfer__customer_price', 'return_transfer__cancel_price',
            'return_transfer__name_plate_price',
            'return_transfer__discount_amount'
        ],
        select_related=['return_transfer'],
        description='Price to show: null on a round trip\'s return transfer, '
        'outbound + return on its outbound (paid at once), otherwise price'
    )
    def display_price(self) -> Optional[Decimal]:
        if self.return_of_id:
            return None
        try:
            return_transfer = self.return_transfer
        except models.Transfer.DoesNotExist:
            return self.price
        if self.price is None or return_transfer.price is None:
            return None
        return self.price + return_transfer.price

    rating: Optional[TransferRating] = sbd.field(
        description="The customer's rating (COMPLETED transfers)"
    )
    rating_deadline: Optional[datetime] = sbd.field(
        only=['status', 'completed_at', 'end_time'],
        description='COMPLETED: the customer can rate (or change the rating) '
        'until then (rateTransfer)'
    )

    @sbd.field(description='Scoped by role, like the transactions query')
    async def transactions(self, info: Info) -> List['Transaction']:
        user = get_user(info.context)
        if not user:
            return []
        transactions = utils.get_transactions(user).filter(transfer_id=self.id)
        return [transaction async for transaction in transactions]


@sb.type
class TransfersPaginated:
    transfers: Optional[List[Transfer]]
    count: Optional[int]


@sb.type
class VehicleOption:
    vehicle_category: VehicleCategory
    count: int = sb.field(
        description='Vehicles of this category the transfer needs'
    )
    distance: Decimal
    duration: int
    price: Decimal
    currency: enums.Currency
    return_price: Optional[Decimal] = sb.field(
        default=None, description='Round trip: the return transfer, per vehicle'
    )
    discount_amount: Optional[Decimal] = sb.field(
        default=None,
        description='Round trip: discount on the return (state '
        'roundTripDiscountRate), per vehicle'
    )
    total_price: Optional[Decimal] = sb.field(
        default=None,
        description='Round trip: price + returnPrice - discountAmount, per '
        'vehicle'
    )


@sb.type
class TransferResponse:
    transfer: Transfer
    vehicle_options: List[VehicleOption]


@sb.type
class QuoteResponse:
    vehicle_options: List[VehicleOption]
    state: State = sb.field(
        description='State of the route: multiple vehicles and refund options'
    )


@sb.type
class CheckDistrictsResponse:
    success: bool = sb.field(description='At least one district is served')
    state: Optional[State] = sb.field(
        description='State of the route (pickup district\'s, else dropoff\'s) '
        'as createTransfer sets it: roundTripEnabled, roundTripDiscountRate'
    )


@sb.type
class GuestSession:
    session: str = sb.field(
        description='Authorization token limited to the transfer (GUEST), '
        'valid for GUEST_SESSION_HOURS; guestSession renews it'
    )
    transfer_id: sb.ID
    customer_id: sb.ID
    is_claimed: bool = sb.field(
        description="Shown in the customer's account (false: a registered "
        "email's booking until claimTransfer)"
    )
    access_token: Optional[str] = sb.field(
        default=None,
        description='Booking link token (createGuestTransfer, '
        'renewBookingLink), the link is /booking/<id>#<token>'
    )


@sb.type
class GuestBookingResponse:
    transfer: Transfer
    vehicle_options: List[VehicleOption]
    access_token: str = sb.field(description='Booking link token')
    session: str = sb.field(description='See GuestSession.session')


@sb.type
class PaymentResponse:
    payment_link: Optional[str] = None
    link_expire_time: Optional[datetime] = None


# Transaction

@sbd.filter_type(models.Transaction)
class TransactionFilter:
    id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    transfer_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    user_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    parent_id: Optional[sbd.BaseFilterLookup[sb.ID]] = sb.UNSET
    category: Optional[
        sbd.BaseFilterLookup[enums.TransactionCategory]
    ] = sb.UNSET
    status: Optional[
        sbd.BaseFilterLookup[enums.TransactionStatus]
    ] = sb.UNSET
    order_time: Optional[sbd.DatetimeFilterLookup] = sb.UNSET
    is_payout_sent: Optional[bool] = sb.field(
        default=sb.UNSET, description='OPERATOR, ADMIN, STAFF'
    )


@sbd.order_type(models.Transaction)
class TransactionOrder:
    id: sb.auto
    order_time: sb.auto
    order_amount: sb.auto


@sbd.type(models.Transaction, exclude=['refunds'])
class Transaction:
    transfer_id: sb.ID
    user_id: sb.ID
    driver_id: Optional[sb.ID] = sbd.field(description='Tip receiver')
    parent_id: Optional[sb.ID]
    transfer: Optional[Transfer]
    user: Optional[User]
    driver: Optional[User]
    category: Optional[enums.TransactionCategory]
    status: Optional[enums.TransactionStatus]
    currency: Optional[enums.Currency]

    @sbd.field(
        only=['category'],
        description='PAYMENT/TIP: total of COMPLETED refunds, null for REFUND'
    )
    async def refunded_amount(self, info: Info) -> Optional[Decimal]:
        refundable = (
            enums.TransactionCategory.PAYMENT, enums.TransactionCategory.TIP
        )
        if self.category not in refundable:
            return None
        if hasattr(self, 'completed_refund_amount'):
            total = self.completed_refund_amount
        else:
            completed = enums.TransactionStatus.COMPLETED
            refunds = self.refunds.filter(status=completed)
            aggregate = await refunds.aaggregate(total=Sum('order_amount'))
            total = aggregate['total']
        return (total or models.ZERO).quantize(models.ZERO)


@sb.type
class TransactionsPaginated:
    transactions: Optional[List[Transaction]]
    count: Optional[int]


# Message

@sbd.order_type(models.Message)
class MessageOrder:
    id: sb.auto
    time: sb.auto


def mask_deleted(root, info: Info) -> Optional[str]:
    value = getattr(root, info.python_name)
    if root.is_deleted:
        return ''
    if isinstance(value, FieldFile):
        return value.url if value else ''
    return value


def get_message_status(root, info: Info) -> Optional[enums.MessageStatus]:
    '''Only the sender sees it, None for the others and deleted messages.'''
    user = get_user(info.context)
    if root.is_deleted or not user or user.id != root.sender_id:
        return None
    return enums.MessageStatus(root.status)


@sbd.type(
    models.Message,
    exclude=['transfer', 'sender', 'receivers', 'deleted_by', 'parent',
             'replies', 'through_messages', 'status', 'reactions']
)
class ParentMessage:
    sender_id: sb.ID
    is_deleted: Optional[bool]
    message: Optional[str] = sbd.field(
        resolver=mask_deleted, only=['message', 'is_deleted']
    )
    location: Optional[str] = sbd.field(
        resolver=mask_deleted, only=['location', 'is_deleted']
    )
    file: Optional[str] = sbd.field(
        resolver=mask_deleted, only=['file', 'is_deleted']
    )


@sbd.type(models.MessageReaction, exclude=['message'])
class MessageReaction:
    user_id: sb.ID
    user: Optional[User]
    emoji: enums.ReactionEmoji


@sbd.type(
    models.Message,
    exclude=['transfer', 'deleted_by', 'replies', 'through_messages']
)
class Message:
    transfer_id: sb.ID
    sender_id: sb.ID
    parent_id: Optional[sb.ID]
    sender: Optional[User]
    receivers: Optional[List[User]]
    reactions: List[MessageReaction]
    parent: Optional[ParentMessage] = sbd.field(select_related=['parent'])
    is_deleted: Optional[bool]
    status: Optional[enums.MessageStatus] = sbd.field(
        resolver=get_message_status, only=['status', 'sender_id', 'is_deleted']
    )
    message: Optional[str] = sbd.field(
        resolver=mask_deleted, only=['message', 'is_deleted']
    )
    location: Optional[str] = sbd.field(
        resolver=mask_deleted, only=['location', 'is_deleted']
    )
    file: Optional[str] = sbd.field(
        resolver=mask_deleted, only=['file', 'is_deleted']
    )
