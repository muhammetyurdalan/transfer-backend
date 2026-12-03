from asgiref.sync import sync_to_async as s2a
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from django.conf import settings
from django.db import transaction as db_transaction
from django.db.models import Q
from django.db.models.aggregates import Count
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import activate, gettext_noop
from hmac import compare_digest
from json import dumps
import strawberry as sb
import strawberry_django as sbd
from strawberry import Info
from strawberry_django.pagination import OffsetPaginationInput
from typing import List, Optional
from core import enums, inputs, models, outputs, psp, utils
from core.decorators import permission_required
from core.ratelimit import check_key_limit, check_rate_limit


User = utils.User
Status = enums.TransferStatus
Role = enums.Role
Action = enums.Action
NotificationEventCode = enums.NotificationEventCode
VerifyStatus = enums.VerifyStatus
ZERO = models.ZERO
EDITABLE_STATUSES = [Status.PENDING]
ASSIGNABLE_STATUSES = [Status.ACCEPTED]
CANCELLABLE_STATUSES = [Status.PENDING, Status.ACCEPTED]
DELETABLE_STATUSES = [Status.EXPIRED, Status.WITHDRAWN]
TIPPABLE_STATUSES = [Status.COMPLETED]
STATUS_TRANSITIONS = {
    Status.ACCEPTED: [Status.STARTED, Status.COMPLETED],
    Status.STARTED: [Status.COMPLETED],
}
ROUTE_FIELDS = [
    'pickup_time', 'distance', 'duration', 'passenger_count',
    'luggage_count', 'child_seat_count', 'needs_wheelchair'
]
DISTRICT_NAME_FIELDS = ['pickup_district_name', 'dropoff_district_name']
EXTERNAL_DRIVER_FIELDS = [
    'driver_name', 'driver_phone', 'plate', 'vehicle_brand', 'vehicle_model'
]
PRICE_FIELDS = ['driver_price', 'driver_price_currency']
DRIVER_EDITABLE_STATUSES = [Status.ACCEPTED, Status.STARTED]
SELECTION_FIELDS = ['vehicle_category_id', 'vehicle_count', 'refund_option']
IGNORED_CREATE_FIELDS = [
    *DISTRICT_NAME_FIELDS, 'legs', *SELECTION_FIELDS, 'return_trip',
    'name_plate'
]
RETURN_COPIED_FIELDS = [
    'customer_id', 'operator_id', 'distance', 'duration', 'passenger_count',
    'luggage_count', 'child_seat_count', 'needs_wheelchair', 'passenger_name',
    'passenger_phone', 'vehicle_category_id', 'vehicle_count',
    'customer_price', 'currency', 'is_claimed', 'payer_name', 'payer_email',
    'payer_phone', 'terms_accepted_at'
]
RETURN_SWAPPED_FIELDS = ['address', 'latitude', 'longitude', 'district_id']
RETURN_EDITABLE_FIELDS = {'pickup_time', 'flight_number', 'note'}
PASSENGER_FIELDS = {
    'passenger_name': (100, 'ERR058'),
    'passenger_phone': (20, 'ERR057'),
}
MAX_DISTANCE = Decimal('2000')
MAX_DURATION = 2 * 24 * 60
MAX_PASSENGERS = 50
MAX_LUGGAGE = 100
MAX_CHILD_SEATS = 20


async def get_transfer(user, id, statuses=None, expand=()):
    transfers = utils.get_transfers(user, expand=expand).filter(pk=id)
    transfer = await transfers.afirst()
    assert transfer, dumps({'code': 'ERR013'})
    if statuses is not None:
        assert transfer.status in statuses, dumps({'code': 'ERR014'})
    return transfer


def allows_multiple_vehicles(transfer):
    """
    State.allow_multiple_vehicles of the transfer's state, which must be
    loaded (expand=['state'] or set_districts).
    """
    return bool(transfer.state_id and transfer.state.allow_multiple_vehicles)


def get_vehicle_categories(transfer):
    multiple = allows_multiple_vehicles(transfer)
    manager = models.VehicleCategory.objects
    return manager.options_for(transfer, multiple), multiple


async def get_vehicle_options(transfer, round_trip=False):
    """
    Eligible vehicle categories, each priced for this route, with the number
    of vehicles of the category the transfer needs (always 1 unless the
    state allows multiple vehicles). round_trip: the return transfer's
    price, its discount (state round_trip_discount_rate) and the total, per
    vehicle like price.
    """
    categories, _ = get_vehicle_categories(transfer)
    rate = get_discount_rate(transfer)
    options = []
    async for category in categories:
        price = category.get_price(transfer.distance, transfer.duration)
        option = outputs.VehicleOption(
            vehicle_category=category,
            count=category.count,
            distance=transfer.distance,
            duration=transfer.duration,
            price=price,
            currency=category.currency
        )
        if round_trip:
            discount = get_unit_discount(price, rate)
            option.return_price = price
            option.discount_amount = discount
            option.total_price = price * 2 - discount
        options.append(option)
    return options


async def get_return_transfer(transfer, statuses=None):
    """The return transfer of a round trip's outbound transfer, or None."""
    if not transfer.pk or transfer.return_of_id:
        return None
    transfers = models.Transfer.objects.filter(return_of_id=transfer.pk)
    if statuses is not None:
        transfers = transfers.filter(status__in=statuses)
    return await transfers.afirst()


def allows_round_trip(transfer):
    """State round_trip_enabled (state loaded or None)."""
    return bool(transfer.state_id and transfer.state.round_trip_enabled)


def get_discount_rate(transfer):
    """State round_trip_discount_rate (state loaded or None)."""
    if not transfer.state_id:
        return ZERO
    return transfer.state.round_trip_discount_rate


def get_unit_discount(unit_price, rate):
    return (unit_price * rate).quantize(ZERO, ROUND_HALF_UP)


def check_return_time(transfer, pickup_time):
    """The return pickup is not before the outbound's end (no buffer)."""
    end_time = transfer.pickup_time + timedelta(minutes=transfer.duration)
    assert pickup_time >= end_time, dumps({'code': 'ERR070'})


def sync_return_transfer(transfer, return_transfer):
    """
    The return transfer follows its outbound: the reverse route, the same
    state, operator, needs, passenger and vehicle choice, discounted by the
    state's round_trip_discount_rate (per vehicle), with the cancellation
    protection if the outbound has it. Needs transfer.state.
    """
    for field in RETURN_COPIED_FIELDS:
        setattr(return_transfer, field, getattr(transfer, field))
    for field in RETURN_SWAPPED_FIELDS:
        pickup = getattr(transfer, f'pickup_{field}')
        dropoff = getattr(transfer, f'dropoff_{field}')
        setattr(return_transfer, f'pickup_{field}', dropoff)
        setattr(return_transfer, f'dropoff_{field}', pickup)
    return_transfer.state = transfer.state if transfer.state_id else None
    return_transfer.discount_amount = ZERO
    return_transfer.cancel_price = ZERO
    if transfer.customer_price is None:
        return
    count = transfer.vehicle_count
    unit_price = transfer.customer_price / count
    rate = get_discount_rate(transfer)
    return_transfer.discount_amount = get_unit_discount(unit_price, rate) * count
    if transfer.has_unconditional_refund:
        unconditional = enums.RefundOption.UNCONDITIONAL
        cancel_price = get_cancel_price(return_transfer, unconditional)
        return_transfer.cancel_price = cancel_price


def build_return_transfer(transfer, data):
    """
    A new return transfer (data: CreateReturnTrip) of a new outbound
    transfer, a guest booking's has its own booking link.
    """
    return_transfer = models.Transfer()
    utils.set_attributes(return_transfer, data, set_nulls=False)
    if transfer.access_nonce:
        return_transfer.access_nonce = utils.new_access_nonce()
    sync_return_transfer(transfer, return_transfer)
    return return_transfer


@sb.type
class Query:
    @sbd.field(description='ALL, GUEST')
    @permission_required('ALL', 'GUEST')
    async def transfer(
        root, info: Info,
        id: sb.ID
    ) -> Optional[outputs.Transfer]:
        user = info.context['user']
        activate(user.language)
        return await utils.get_transfers(user).filter(pk=id).afirst()

    @sbd.field(description='ALL')
    @permission_required('ALL')
    async def transfers(
        root, info: Info,
        filters: Optional[outputs.TransferFilter] = sb.UNSET,
        ordering: Optional[List[outputs.TransferOrder]] = sb.UNSET,
        pagination: Optional[OffsetPaginationInput] = sb.UNSET
    ) -> outputs.TransfersPaginated:
        user = info.context['user']
        activate(user.language)
        transfers = utils.get_transfers(user)
        if filters:
            transfers = sbd.filters.apply(filters, transfers, info)
        count = await utils.get_count(info, transfers)
        if ordering:
            args = (outputs.TransferOrder, ordering, info, transfers)
            transfers = sbd.ordering.apply_ordering(*args)
        if pagination:
            transfers = sbd.pagination.apply(pagination, transfers)
        return outputs.TransfersPaginated(transfers=transfers, count=count)

    @sbd.field(description='CUSTOMER, OPERATOR, ADMIN, STAFF, GUEST')
    @permission_required('CUSTOMER', 'OPERATOR', 'ADMIN', 'STAFF', 'GUEST')
    async def vehicle_options(
        root, info: Info,
        transfer_id: sb.ID
    ) -> List[outputs.VehicleOption]:
        user = info.context['user']
        transfer = await get_transfer(user, transfer_id, expand=['state'])
        activate(user.language)
        round_trip = bool(await get_return_transfer(transfer))
        return await get_vehicle_options(transfer, round_trip)
    
    @sbd.field(description='Public, rate limited per client IP (ERR056)')
    async def quote_transfer(
        root, info: Info,
        data: inputs.QuoteTransfer,
        language: Optional[enums.Language] = sb.UNSET
    ) -> outputs.QuoteResponse:
        """
        Price preview before sign in: the vehicle options createTransfer would
        return for the same route and needs (same checks, districts, state and
        prices), nothing is saved. The token is not read, so a stale token in
        a guest's browser can't fail it. Names are in `language` (default en).
        """
        limit = settings.QUOTE_RATE_LIMIT
        window = settings.QUOTE_RATE_WINDOW
        await check_rate_limit(info, 'quote', limit, window)
        transfer = models.Transfer()
        ignored = [*DISTRICT_NAME_FIELDS, 'round_trip']
        utils.set_attributes(transfer, data, ignored=ignored, set_nulls=False)
        check_transfer(transfer)
        if transfer.pickup_time:
            check_pickup_time(transfer.pickup_time)
        await set_districts(transfer, data)
        activate(language or enums.Language.EN)
        round_trip = bool(data.round_trip) and allows_round_trip(transfer)
        vehicle_options = await get_vehicle_options(transfer, round_trip)
        return outputs.QuoteResponse(
            vehicle_options=vehicle_options,
            state=transfer.state
        )

    @sbd.field(description='Public')
    async def check_districts(
        root, info: Info,
        data: inputs.CheckDistricts
    ) -> outputs.CheckDistrictsResponse:
        """
        Whether the route is served, with its state (the same as
        createTransfer's, set_districts) for the booking form's options.
        """
        pickup = await get_district(None, data, 'pickup')
        dropoff = await get_district(None, data, 'dropoff')
        district = pickup or dropoff
        state = None
        if district:
            states = models.State.objects.filter(pk=district['city__state_id'])
            state = await states.afirst()
        return outputs.CheckDistrictsResponse(
            success=bool(district), state=state
        )

    @sbd.field(description='OPERATOR, ADMIN, STAFF')
    @permission_required('OPERATOR', 'ADMIN', 'STAFF')
    async def available_drivers(
        root, info: Info,
        transfer_id: sb.ID,
        filters: Optional[outputs.UserFilter] = sb.UNSET,
        ordering: Optional[List[outputs.UserOrder]] = sb.UNSET,
        pagination: Optional[OffsetPaginationInput] = sb.UNSET
    ) -> outputs.UsersPaginated:
        """
        Drivers with an active vehicle in the transfer's vehicle category and
        no other assigned/started transfer at that time.
        """
        user = info.context['user']
        expand = ['state']
        args = (user, transfer_id, ASSIGNABLE_STATUSES, expand)
        transfer = await get_transfer(*args)
        drivers = User.objects.available_drivers(transfer)
        if filters:
            drivers = sbd.filters.apply(filters, drivers, info)
        count = await utils.get_count(info, drivers)
        if ordering:
            args = (outputs.UserOrder, ordering, info, drivers)
            drivers = sbd.ordering.apply_ordering(*args)
        if pagination:
            drivers = sbd.pagination.apply(pagination, drivers)
        return outputs.UsersPaginated(users=drivers, count=count)

    @sbd.field(description='OPERATOR, ADMIN, STAFF')
    @permission_required('OPERATOR', 'ADMIN', 'STAFF')
    async def available_vehicles(
        root, info: Info,
        transfer_id: sb.ID
    ) -> List[outputs.Vehicle]:
        """Suitable vehicles of the available drivers, with their driver."""
        user = info.context['user']
        expand = ['state']
        args = (user, transfer_id, ASSIGNABLE_STATUSES, expand)
        transfer = await get_transfer(*args)
        activate(user.language)
        return models.Vehicle.objects.available_for(transfer)


def check_transfer(transfer):
    valid = (
        ZERO < transfer.distance <= MAX_DISTANCE
        and 0 < transfer.duration <= MAX_DURATION
        and 1 <= transfer.passenger_count <= MAX_PASSENGERS
        and 0 <= transfer.luggage_count <= MAX_LUGGAGE
        and 0 <= transfer.child_seat_count <= MAX_CHILD_SEATS
    )
    assert valid, dumps({'code': 'ERR030'})
    transfer.distance = transfer.distance.quantize(ZERO)


async def get_district(transfer, data, prefix, require_serviceable=True):
    """By name if given, otherwise the transfer's current district."""
    districts = models.District.objects.values('id', 'city__state_id')
    district_name = getattr(data, f'{prefix}_district_name')
    if district_name:
        filters = utils.get_district_filters(district_name)
        if require_serviceable:
            filters &= Q(**{
                'is_active': True, 
                'users__role': 'OPERATOR', 
                'users__is_active': True,
                'users__status': VerifyStatus.ACCEPTED
            })
        return await districts.filter(filters).distinct().afirst()
    district_id = getattr(transfer, f'{prefix}_district_id')
    if district_id:
        return await districts.filter(pk=district_id).afirst()
    return None


async def set_districts(transfer, data):
    """
    Sets the pickup and dropoff districts. At least one must be found, the
    state is the pickup district's state, or the dropoff's if not found.
    """
    pickup = await get_district(transfer, data, 'pickup')
    dropoff = await get_district(transfer, data, 'dropoff')
    assert pickup or dropoff, dumps({'code': 'ERR035'})
    transfer.pickup_district_id = pickup['id'] if pickup else None
    transfer.dropoff_district_id = dropoff['id'] if dropoff else None
    state_id = (pickup or dropoff)['city__state_id']
    loaded = models.Transfer.state.is_cached(transfer)
    if state_id != transfer.state_id or not loaded:
        transfer.state = await models.State.objects.aget(pk=state_id)
    await set_operator(transfer)


async def set_operator(transfer):
    """Sets the first active, ACCEPTED operator of the transfer's districts."""
    assert transfer.state_id, dumps({'code': 'ERR035'})
    district_ids = [transfer.pickup_district_id, transfer.dropoff_district_id]
    operators = User.objects.filter(
        role=Role.OPERATOR,
        is_active=True,
        status=VerifyStatus.ACCEPTED,
        districts__id__in=district_ids
    ).annotate(
        pickup_district=Count('districts', 
            filter=Q(districts__id=transfer.pickup_district_id), distinct=True
        ),
        transfer_count=Count('operator_transfers', 
            filter=Q(operator_transfers__status='ACCEPTED'), distinct=True
        )
    )
    operators = operators.order_by('-pickup_district', 'transfer_count')
    operator = await operators.afirst()
    assert operator, dumps({'code': 'ERR035'})
    transfer.operator = operator


def check_legs(legs):
    for leg in legs or []:
        valid = (
            leg.start_time < leg.end_time
            and (leg.order is sb.UNSET or leg.order is None or leg.order >= 0)
        )
        assert valid, dumps({'code': 'ERR030'})


def get_legs(transfer, legs):
    """Leg instances, order defaults to the position in the list."""
    instances = []
    for index, data in enumerate(legs or []):
        leg = models.Leg(transfer=transfer, order=index)
        utils.set_attributes(leg, data, set_nulls=False)
        instances.append(leg)
    return instances


async def set_legs(transfer, legs):
    """Saves the legs, order defaults to the position in the list."""
    instances = get_legs(transfer, legs)
    if instances:
        await models.Leg.objects.abulk_create(instances)


def set_default_passenger(transfer, customer):
    """Blank passenger name/phone default to the customer's."""
    if not (transfer.passenger_name or '').strip():
        name = f'{customer.first_name} {customer.last_name}'.strip()
        transfer.passenger_name = name[:100]
    if not (transfer.passenger_phone or '').strip():
        transfer.passenger_phone = (customer.phone or '').strip()[:20]


def check_passenger(transfer, required=()):
    """
    Trims the passenger name and phone, too long is ERR030. The required
    ones can't be blank (name ERR058, phone ERR057): none on create, the
    given ones on update, both on payTransfer.
    """
    for field, (max_length, code) in PASSENGER_FIELDS.items():
        value = (getattr(transfer, field) or '').strip()
        assert len(value) <= max_length, dumps({'code': 'ERR030'})
        assert value or field not in required, dumps({'code': code})
        setattr(transfer, field, value)


async def set_vehicle_selection(transfer, category_id, vehicle_count, refund_option):
    """
    The chosen category (one of the vehicle options, ERR025), vehicle count
    (at least the option's count ERR046, 1 unless the state allows multiple
    vehicles ERR047), customerPrice and cancelPrice. Needs transfer.state.
    """
    categories, multiple = get_vehicle_categories(transfer)
    category = await categories.filter(pk=category_id).afirst()
    assert category, dumps({'code': 'ERR025'})
    if vehicle_count in (sb.UNSET, None):
        vehicle_count = category.count
    assert vehicle_count >= category.count, dumps({'code': 'ERR046'})
    assert multiple or vehicle_count == 1, dumps({'code': 'ERR047'})
    price = category.get_price(transfer.distance, transfer.duration)
    transfer.vehicle_category = category
    transfer.vehicle_count = vehicle_count
    transfer.customer_price = price * vehicle_count
    transfer.cancel_price = get_cancel_price(transfer, refund_option)
    transfer.currency = category.currency
    check_name_plate_currency(transfer)


def check_name_plate_currency(transfer):
    """
    A name plate is priced in the state's name_plate_currency, the chosen
    vehicle's currency must match (ERR074).
    """
    if not transfer.name_plate or not transfer.currency:
        return
    same = transfer.currency == transfer.state.name_plate_currency
    assert same, dumps({'code': 'ERR074'})


def clean_name_plate(name_plate):
    """Trimmed name plate text, 100 chars max (ERR030)."""
    text = (name_plate or '').strip()
    assert len(text) <= 100, dumps({'code': 'ERR030'})
    return text


def set_name_plate(transfer, name_plate):
    """
    The name plate text and, for a new one, the state's name_plate_price
    (state off ERR073, ERR074). Changing the text of an ordered name plate
    keeps its price (whatever the state's settings now). Blank removes it.
    Whether the pickup is an airport is checked by the client. Needs
    transfer.state.
    """
    text = clean_name_plate(name_plate)
    ordered = bool(transfer.name_plate)
    transfer.name_plate = text
    if not text:
        transfer.name_plate_price = ZERO
        return
    if ordered:
        return
    state = transfer.state if transfer.state_id else None
    assert state and state.name_plate_enabled, dumps({'code': 'ERR073'})
    transfer.name_plate_price = state.name_plate_price
    check_name_plate_currency(transfer)


async def prepare_new_transfer(transfer, data):
    """
    Checks a new transfer (data: CreateTransfer, passenger already set),
    sets its districts, state, operator and the vehicle choice. Not saved.
    """
    check_transfer(transfer)
    check_passenger(transfer)
    check_pickup_time(transfer.pickup_time)
    check_legs(data.legs)
    if data.return_trip:
        check_return_time(transfer, data.return_trip.pickup_time)
    await set_districts(transfer, data)
    if data.return_trip:
        assert allows_round_trip(transfer), dumps({'code': 'ERR072'})
    if data.name_plate:
        set_name_plate(transfer, data.name_plate)
    if data.vehicle_category_id:
        await set_vehicle_selection(
            transfer, data.vehicle_category_id, data.vehicle_count,
            data.refund_option
        )


async def save_new_transfer(transfer, data):
    """
    Saves a prepared transfer with its legs and, with data.return_trip, its
    return transfer (one database transaction). Returns the return transfer.
    """
    return_transfer = None
    if data.return_trip:
        return_transfer = build_return_transfer(transfer, data.return_trip)

    def save():
        with db_transaction.atomic():
            transfer.save()
            legs = get_legs(transfer, data.legs)
            if legs:
                models.Leg.objects.bulk_create(legs)
            if return_transfer:
                return_transfer.return_of = transfer
                return_transfer.save()

    await s2a(save)()
    return return_transfer


async def check_confirm_code(transfer, data):
    """
    A guest session confirms without payment only with the code emailed by
    sendConfirmCode (ERR065 without it, wrong or expired ERR004/ERR009),
    GUEST_CODE_ATTEMPTS tries per code lifetime (ERR056). ADMIN_CODE (when
    set) passes too, with a secret of this transfer.
    """
    assert data.code_secret and data.code, dumps({'code': 'ERR065'})
    attempts = settings.GUEST_CODE_ATTEMPTS
    window = settings.CODE_EXPIRE_SECONDS
    await check_key_limit(f'guest_code:{transfer.pk}', attempts, window)
    decoded_data = utils.decode_secret(data.code_secret)
    expected = str(decoded_data.get('code', ''))
    valid = (
        decoded_data.get('purpose') == 'guest_confirm'
        and decoded_data.get('tid') == str(transfer.pk)
        and (
            compare_digest(expected, data.code)
            or bool(settings.ADMIN_CODE)
            and compare_digest(data.code, settings.ADMIN_CODE)
        )
    )
    assert valid, dumps({'code': 'ERR004'})


def check_pickup_time(pickup_time):
    assert pickup_time > timezone.now(), dumps({'code': 'ERR016'})


def set_driver_fields(transfer_driver, data):
    """
    Price fields, and the name, phone, plate and vehicle brand/model of an
    external driver (an internal driver's are taken from the user and the
    vehicle).
    """
    external = transfer_driver.driver_id is None
    keys = PRICE_FIELDS
    if external:
        keys = keys + EXTERNAL_DRIVER_FIELDS
    fields = {
        key: value.strip() if isinstance(value, str) else value
        for key, value in utils.get_fields(data).items()
        if key in keys
    }
    utils.set_attributes(transfer_driver, fields, set_nulls=False)
    if price := data.driver_price:
        transfer_driver.driver_price = max(price, ZERO).quantize(ZERO)
    if external:
        valid = bool(transfer_driver.driver_name)
        valid = valid and len(transfer_driver.driver_name) <= 100
        valid = valid and len(transfer_driver.driver_phone) <= 20
        valid = valid and len(transfer_driver.plate) <= 20
        valid = valid and len(transfer_driver.vehicle_brand) <= 50
        valid = valid and len(transfer_driver.vehicle_model) <= 50
        assert valid, dumps({'code': 'ERR030'})


def get_driver_name(driver):
    return f'{driver.first_name} {driver.last_name}'.strip()[:100]


async def get_transfer_driver(user, id, statuses):
    """Assignment of a transfer the user can see, in one of the statuses."""
    transfer_drivers = models.TransferDriver.objects.select_related(
        'transfer', 'transfer__state'
    ).filter(pk=id, transfer__in=utils.get_transfers(user))
    transfer_driver = await transfer_drivers.afirst()
    assert transfer_driver, dumps({'code': 'ERR049'})
    status = transfer_driver.transfer.status
    assert status in statuses, dumps({'code': 'ERR014'})
    return transfer_driver


async def get_tip_driver(transfer, transfer_driver_id):
    """
    The internal driver to tip: the given assignment, or the only internal
    driver of the transfer. ERR033 if there is none (external drivers can't
    be tipped), ERR030 if there are several and none is given.
    """
    drivers = models.TransferDriver.objects.select_related('driver').filter(
        transfer=transfer, driver__isnull=False
    )
    if transfer_driver_id:
        drivers = drivers.filter(pk=transfer_driver_id)
    transfer_drivers = [transfer_driver async for transfer_driver in drivers[:2]]
    assert transfer_drivers, dumps({'code': 'ERR033'})
    assert len(transfer_drivers) == 1, dumps({'code': 'ERR030'})
    return transfer_drivers[0].driver


def get_cancelled_email(transfer, refund=None, return_transfer=None):
    email_transfer = utils.get_email_transfer(transfer, return_transfer)
    if refund:
        email_transfer['refund_amount'] = refund.order_amount
    return {
        'action': 'transfer_cancelled',
        'subject': gettext_noop('Transfer Cancelled'),
        'transfer': email_transfer,
    }


async def notify_unassigned(user, transfer, driver_id):
    await utils.notify_users(
        [driver_id],
        gettext_noop('Transfer Unassigned'),
        gettext_noop('Transfer #%(id)s was unassigned from you'),
        Action.TRANSFER_CANCELLED,
        transfer,
        sender_id=user.id,
        email_data=get_cancelled_email(transfer),
        event=NotificationEventCode.TRANSFER_CANCELLED
    )
    args = (user.id, Action.TRANSFER_CANCELLED, [driver_id])
    await utils.broadcast(*args, transfer_id=str(transfer.id))


def keep_name_plate(transfer):
    """
    After a district (state) change: the name plate is repriced by the new
    state, dropped if it doesn't offer name plates or another currency.
    """
    if not transfer.name_plate:
        return
    state = transfer.state
    offered = state.name_plate_enabled and (
        not transfer.currency or transfer.currency == state.name_plate_currency
    )
    if offered:
        transfer.name_plate_price = state.name_plate_price
    else:
        transfer.name_plate = ''
        transfer.name_plate_price = ZERO


def clear_vehicle_selection(transfer):
    transfer.vehicle_category = None
    transfer.vehicle_count = 1
    transfer.customer_price = None
    transfer.cancel_price = ZERO
    transfer.currency = None


def get_cancel_price(transfer, refund_option):
    """Cancellation protection fee, ZERO for the standard refund."""
    if refund_option != enums.RefundOption.UNCONDITIONAL:
        return ZERO
    state = transfer.state
    allowed = state is not None and state.allow_unconditional_refund
    allowed = allowed and state.payment_enabled
    assert allowed, dumps({'code': 'ERR055'})
    rate = state.cancel_price_rate
    price = transfer.customer_price - transfer.discount_amount
    return (price * rate).quantize(ZERO, ROUND_HALF_UP)


def get_payment_response(link, expire_time):
    if isinstance(expire_time, str):
        expire_time = parse_datetime(expire_time)
    return outputs.PaymentResponse(
        payment_link=link,
        link_expire_time=expire_time
    )


def payment_enabled(transfer):
    """Online payment (and tips), off when the transfer's state turns it off."""
    return transfer.state is None or transfer.state.payment_enabled


def cancellation_category(user, transfer):
    """Reason category a user may cancel this transfer with."""
    if user.role == Role.CUSTOMER:
        if transfer.status == Status.PENDING:
            return enums.ReasonCategory.CUSTOMER_TERMINATION
        return enums.ReasonCategory.CUSTOMER_CANCELLATION
    return enums.ReasonCategory.OPERATOR_CANCELLATION


async def set_cancellation_reason(user, transfer, data):
    """
    Exactly one of an active Reason (ERR050, wrong category ERR052) or a
    3-200 chars free text (ERR030). Neither: ERR051.
    """
    reason_id = data.cancellation_reason_id or None
    text = (data.cancellation_reason_text or '').strip()
    assert reason_id or text, dumps({'code': 'ERR051'})
    assert not (reason_id and text), dumps({'code': 'ERR030'})
    if text:
        assert 3 <= len(text) <= 200, dumps({'code': 'ERR030'})
        transfer.cancellation_reason_text = text
        return
    reasons = models.Reason.objects.filter(is_active=True)
    reason = await reasons.filter(pk=reason_id).afirst()
    assert reason, dumps({'code': 'ERR050'})
    category = cancellation_category(user, transfer)
    assert reason.category == category, dumps({'code': 'ERR052'})
    transfer.cancellation_reason = reason


async def update_return_transfer(user, transfer, fields):
    """
    updateTransfer of a return transfer: only RETURN_EDITABLE_FIELDS (the
    rest follows the outbound, ERR071). The options are the round trip's.
    """
    assert set(fields) <= RETURN_EDITABLE_FIELDS, dumps({'code': 'ERR071'})
    outbounds = models.Transfer.objects.select_related('state')
    outbound = await outbounds.aget(pk=transfer.return_of_id)
    for field, value in fields.items():
        setattr(transfer, field, value)
    check_pickup_time(transfer.pickup_time)
    check_return_time(outbound, transfer.pickup_time)
    await transfer.asave()
    activate(user.language)
    return outputs.TransferResponse(
        transfer=transfer,
        vehicle_options=await get_vehicle_options(outbound, round_trip=True)
    )


@sb.type
class Mutation:
    @sb.mutation(description='CUSTOMER, OPERATOR, ADMIN, STAFF')
    @permission_required('CUSTOMER', 'OPERATOR', 'ADMIN', 'STAFF')
    async def create_transfer(
        root, info: Info,
        data: inputs.CreateTransfer
    ) -> outputs.TransferResponse:
        """
        Creates a PENDING transfer and returns its vehicle options. A blank
        passenger name/phone is the customer's. With vehicleCategoryId the
        choice and its price are saved (no payment link). With returnTrip
        the return transfer is created too (transfer.returnTransfer).
        """
        user = info.context['user']
        customer_id = user.id
        if user.role != Role.CUSTOMER and data.customer_id:
            user = await User.objects.filter(pk=data.customer_id).afirst()
            assert user and user.is_active, dumps({'code': 'ERR010'})
            customer_id = data.customer_id
        assert user.phone.strip(), dumps({'code': 'ERR043'})
        transfer = models.Transfer(customer_id=customer_id)
        ignored = IGNORED_CREATE_FIELDS
        utils.set_attributes(transfer, data, ignored=ignored, set_nulls=False)
        set_default_passenger(transfer, user)
        await prepare_new_transfer(transfer, data)
        return_transfer = await save_new_transfer(transfer, data)
        activate(user.language)
        round_trip = bool(return_transfer)
        vehicle_options = await get_vehicle_options(transfer, round_trip)
        return outputs.TransferResponse(
            transfer=transfer,
            vehicle_options=vehicle_options
        )

    @sb.mutation(description='CUSTOMER, OPERATOR, ADMIN, STAFF, GUEST')
    @permission_required('CUSTOMER', 'OPERATOR', 'ADMIN', 'STAFF', 'GUEST')
    async def update_transfer(
        root, info: Info,
        data: inputs.UpdateTransfer
    ) -> outputs.TransferResponse:
        """
        Only while PENDING. A route change (route fields or legs) clears the
        chosen vehicle category and expires its payment link, the customer
        chooses again. vehicleCategoryId saves a new choice (priced for the
        updated transfer, payTransfer rules) and expires the payment link.
        Given legs replace all of the transfer's legs. The return transfer
        of a round trip follows its outbound; on its own only pickupTime
        (ERR070), flightNumber and note change (others ERR071). On the
        outbound returnPickupTime moves the return with it (no return:
        ERR030).
        """
        user = info.context['user']
        expand = ['customer', 'state']
        fields = {
            key: value for key, value in utils.get_fields(data).items()
            if value is not None
        }
        transfer = await get_transfer(user, data.id, EDITABLE_STATUSES, expand)
        if transfer.return_of_id:
            return await update_return_transfer(user, transfer, fields)
        return_transfer = await get_return_transfer(transfer)
        ignored = [
            'id', 'legs', 'return_pickup_time', 'name_plate',
            *DISTRICT_NAME_FIELDS, *SELECTION_FIELDS
        ]
        utils.set_attributes(transfer, data, ignored=ignored, set_nulls=False)
        if data.return_pickup_time:
            assert return_transfer, dumps({'code': 'ERR030'})
            check_pickup_time(data.return_pickup_time)
            return_transfer.pickup_time = data.return_pickup_time
        check_transfer(transfer)
        check_passenger(transfer, required=[
            field for field in PASSENGER_FIELDS if field in fields
        ])
        check_pickup_time(transfer.pickup_time)
        legs_given = data.legs is not sb.UNSET and data.legs is not None
        if legs_given:
            check_legs(data.legs)
        name_plate_price = transfer.name_plate_price
        if any(fields.get(key) for key in DISTRICT_NAME_FIELDS):
            await set_districts(transfer, data)
            keep_name_plate(transfer)
        route_changed = any(fields.get(key) is not None for key in ROUTE_FIELDS)
        if route_changed or legs_given:
            clear_vehicle_selection(transfer)
        name_plate_given = 'name_plate' in fields
        if name_plate_given:
            set_name_plate(transfer, fields['name_plate'])
        if data.vehicle_category_id:
            await set_vehicle_selection(
                transfer, data.vehicle_category_id, data.vehicle_count,
                data.refund_option
            )
        # The total changes with the name plate's price (not its text)
        plate_repriced = transfer.name_plate_price != name_plate_price
        changed = route_changed or legs_given or plate_repriced
        if changed or data.vehicle_category_id:
            await psp.expire_payment_link(transfer)
        if return_transfer:
            check_return_time(transfer, return_transfer.pickup_time)
            sync_return_transfer(transfer, return_transfer)
        await transfer.asave()
        if return_transfer:
            await return_transfer.asave()
        if legs_given:
            await transfer.legs.all().adelete()
            await set_legs(transfer, data.legs)
        activate(user.language)
        round_trip = bool(return_transfer)
        vehicle_options = await get_vehicle_options(transfer, round_trip)
        return outputs.TransferResponse(
            transfer=transfer,
            vehicle_options=vehicle_options
        )

    @sb.mutation(description='CUSTOMER, OPERATOR, ADMIN, STAFF, GUEST')
    @permission_required('CUSTOMER', 'OPERATOR', 'ADMIN', 'STAFF', 'GUEST')
    async def update_name_plate(
        root, info: Info,
        data: inputs.UpdateNamePlate
    ) -> outputs.Transfer:
        """
        Changes the text of a transfer's name plate until it starts
        (PENDING, ACCEPTED; else ERR014), also after payment. The price is
        not changed. No name plate (adding one is updateTransfer, PENDING)
        or a blank text: ERR030.
        """
        user = info.context['user']
        transfer = await get_transfer(user, data.id, CANCELLABLE_STATUSES)
        assert transfer.name_plate, dumps({'code': 'ERR030'})
        text = clean_name_plate(data.name_plate)
        assert text, dumps({'code': 'ERR030'})
        transfer.name_plate = text
        await transfer.asave(update_fields=['name_plate', 'updated_at'])
        activate(user.language)
        return transfer

    @sb.mutation(description='CUSTOMER, OPERATOR, ADMIN, STAFF, GUEST')
    @permission_required('CUSTOMER', 'OPERATOR', 'ADMIN', 'STAFF', 'GUEST')
    async def pay_transfer(
        root, info: Info,
        data: inputs.PayTransfer
    ) -> outputs.PaymentResponse:
        """
        Fills a blank passenger name/phone from the customer (still blank:
        ERR058/ERR057), sets the chosen vehicle category, vehicle count (at least the
        category's count in vehicleOptions, only 1 unless the state allows
        multiple vehicles), customerPrice (unit price * count) and with
        refundOption UNCONDITIONAL cancelPrice (ERR055 if the state doesn't
        allow it), then returns a payment link for price (customerPrice +
        cancelPrice). The transfer becomes ACCEPTED when the payment service
        reports a successful payment (psp-return), then operators are
        notified. ERR060 if the state turned payment off (confirmTransfer).
        A round trip is paid at once on its outbound transfer (the link is
        for both prices, the return gets the same choice), ERR071 on the
        return transfer.
        """
        user = info.context['user']
        expand = ['customer', 'state']
        transfer = await get_transfer(user, data.id, EDITABLE_STATUSES, expand)
        assert not transfer.return_of_id, dumps({'code': 'ERR071'})
        assert payment_enabled(transfer), dumps({'code': 'ERR060'})
        check_pickup_time(transfer.pickup_time)
        set_default_passenger(transfer, transfer.customer)
        check_passenger(transfer, required=PASSENGER_FIELDS)
        await set_vehicle_selection(
            transfer, data.vehicle_category_id, data.vehicle_count,
            data.refund_option
        )
        return_transfer = await get_return_transfer(transfer)
        if return_transfer:
            sync_return_transfer(transfer, return_transfer)
        guest = utils.get_guest_transfer_id(user) is not None
        await psp.get_payment_link(transfer, guest, return_transfer)
        await transfer.asave()
        if return_transfer:
            await return_transfer.asave()
        return get_payment_response(
            transfer.psp_data['payment_link'],
            transfer.psp_data['payment_link_expire_time']
        )

    @sb.mutation(description='CUSTOMER, OPERATOR, ADMIN, STAFF, GUEST')
    @permission_required('CUSTOMER', 'OPERATOR', 'ADMIN', 'STAFF', 'GUEST')
    async def confirm_transfer(
        root, info: Info,
        data: inputs.ConfirmTransfer
    ) -> outputs.Transfer:
        """
        payTransfer without payment (pay in the vehicle), whether or not the
        transfer's state takes online payments: same checks and vehicle
        choice (no UNCONDITIONAL refund, ERR055), any open payment link is
        expired,
        the transfer becomes ACCEPTED with isOfflinePayment (the fare is
        collected outside the app) and operators are notified like a paid one.
        A guest session needs the code of sendConfirmCode (codeSecret, code).
        A round trip is confirmed on its outbound (ERR071 on the return).
        """
        user = info.context['user']
        expand = ['customer', 'state']
        transfer = await get_transfer(user, data.id, EDITABLE_STATUSES, expand)
        assert not transfer.return_of_id, dumps({'code': 'ERR071'})
        unconditional = data.refund_option == enums.RefundOption.UNCONDITIONAL
        assert not unconditional, dumps({'code': 'ERR055'})
        if utils.get_guest_transfer_id(user) is not None:
            await check_confirm_code(transfer, data)
        check_pickup_time(transfer.pickup_time)
        set_default_passenger(transfer, transfer.customer)
        check_passenger(transfer, required=PASSENGER_FIELDS)
        await set_vehicle_selection(
            transfer, data.vehicle_category_id, data.vehicle_count,
            data.refund_option
        )
        await psp.expire_payment_link(transfer)
        return_transfer = await get_return_transfer(transfer)
        if return_transfer:
            sync_return_transfer(transfer, return_transfer)
            await return_transfer.asave()
        await transfer.asave()
        transfers = models.Transfer.objects.filter(
            pk=transfer.pk, status=Status.PENDING
        )
        updated = await transfers.aupdate(
            status=Status.ACCEPTED, is_offline_payment=True,
            updated_at=timezone.now()
        )
        assert updated, dumps({'code': 'ERR014'})
        transfer.status = Status.ACCEPTED
        transfer.is_offline_payment = True
        return_transfer = await psp.accept_return_transfer(
            transfer, is_offline_payment=True
        )
        body = gettext_noop(
            'Transfer #%(id)s is confirmed without payment and waiting for a '
            'driver'
        )
        await psp.notify_transfer_accepted(
            transfer, body, sender_id=user.id, return_transfer=return_transfer
        )
        activate(user.language)
        return transfer

    @sb.mutation(description='OPERATOR, ADMIN, STAFF')
    @permission_required('OPERATOR', 'ADMIN', 'STAFF')
    async def assign_driver(
        root, info: Info,
        data: inputs.AssignDriver
    ) -> outputs.Transfer:
        """
        Adds a driver to an ACCEPTED transfer, at most its vehicleCount
        (ERR048). With driverId an internal driver (one of availableDrivers)
        and one of their suitable vehicles, without it an external driver
        (driverName required). The assignment's vehicleCategory is the
        transfer's. The transfer's status does not change.
        """
        user = info.context['user']
        expand = ['state']
        args = (user, data.id, ASSIGNABLE_STATUSES, expand)
        transfer = await get_transfer(*args)
        count = await transfer.drivers.acount()
        assert count < transfer.vehicle_count, dumps({'code': 'ERR048'})
        transfer_driver = models.TransferDriver(
            transfer=transfer,
            vehicle_category_id=transfer.vehicle_category_id
        )
        driver_id = data.driver_id or None
        if driver_id:
            drivers = User.objects.available_drivers(transfer)
            drivers = drivers.filter(pk=driver_id)
            assert await drivers.aexists(), dumps({'code': 'ERR015'})
            vehicles = models.Vehicle.objects.suitable_for(transfer)
            vehicles = vehicles.filter(driver_id=driver_id)
            if data.vehicle_id:
                vehicles = vehicles.filter(pk=data.vehicle_id)
            vehicle = await vehicles.select_related('driver').afirst()
            assert vehicle, dumps({'code': 'ERR027'})
            transfer_driver.driver = vehicle.driver
            transfer_driver.vehicle = vehicle
            transfer_driver.driver_name = get_driver_name(vehicle.driver)
            transfer_driver.plate = vehicle.plate
            transfer_driver.vehicle_brand = vehicle.brand
            transfer_driver.vehicle_model = vehicle.model
        else:
            assert not data.vehicle_id, dumps({'code': 'ERR030'})
        set_driver_fields(transfer_driver, data)
        if user.role == Role.OPERATOR:
            transfer.operator = user
            await transfer.asave(update_fields=['operator', 'updated_at'])
        await transfer_driver.asave()
        receiver_ids = [transfer.customer_id]
        if driver_id:
            receiver_ids.append(transfer_driver.driver_id)
            await utils.notify_users(
                [transfer_driver.driver_id],
                gettext_noop('New Transfer'),
                gettext_noop('Transfer #%(id)s was assigned to you'),
                Action.TRANSFER_ASSIGNED,
                transfer,
                sender_id=user.id
            )
        args = (user.id, Action.TRANSFER_ASSIGNED, receiver_ids)
        await utils.broadcast(*args, transfer_id=str(transfer.id))
        return transfer

    @sb.mutation(description='OPERATOR, ADMIN, STAFF')
    @permission_required('OPERATOR', 'ADMIN', 'STAFF')
    async def update_transfer_driver(
        root, info: Info,
        data: inputs.UpdateTransferDriver
    ) -> outputs.TransferDriver:
        """
        ACCEPTED or STARTED transfer. Price fields, and the name, phone,
        plate and vehicle brand/model of an external driver. To change the driver, remove the
        assignment and assign again.
        """
        user = info.context['user']
        args = (user, data.id, DRIVER_EDITABLE_STATUSES)
        transfer_driver = await get_transfer_driver(*args)
        set_driver_fields(transfer_driver, data)
        await transfer_driver.asave()
        return transfer_driver

    @sb.mutation(description='OPERATOR, ADMIN, STAFF')
    @permission_required('OPERATOR', 'ADMIN', 'STAFF')
    async def remove_transfer_driver(
        root, info: Info,
        id: sb.ID
    ) -> outputs.Transfer:
        """ACCEPTED transfer, an internal driver is notified."""
        user = info.context['user']
        args = (user, id, ASSIGNABLE_STATUSES)
        transfer_driver = await get_transfer_driver(*args)
        transfer = transfer_driver.transfer
        driver_id = transfer_driver.driver_id
        await transfer_driver.adelete()
        if driver_id:
            await notify_unassigned(user, transfer, driver_id)
        args = (user.id, Action.TRANSFER_ASSIGNED, [transfer.customer_id])
        await utils.broadcast(*args, transfer_id=str(transfer.id))
        return transfer

    @sb.mutation(description='DRIVER, ADMIN, STAFF')
    @permission_required('DRIVER', 'ADMIN', 'STAFF')
    async def update_transfer_status(
        root, info: Info,
        data: inputs.UpdateTransferStatus
    ) -> outputs.Transfer:
        """
        ACCEPTED -> STARTED -> COMPLETED or ACCEPTED -> COMPLETED (start and
        end at once), drivers only their transfers.
        """
        user = info.context['user']
        statuses = list(STATUS_TRANSITIONS)
        transfer = await get_transfer(user, data.id, statuses)
        valid = data.status in STATUS_TRANSITIONS[transfer.status]
        assert valid, dumps({'code': 'ERR014'})
        transfer.status = data.status
        completed = data.status == Status.COMPLETED
        if completed:
            transfer.completed_at = timezone.now()
        await transfer.asave()
        receiver_ids = await utils.get_receiver_ids(user.id, transfer)
        notified_ids = [
            receiver_id for receiver_id in receiver_ids
            if not (completed and receiver_id == transfer.customer_id)
        ]
        await utils.notify_users(
            notified_ids,
            gettext_noop('Transfer Status Updated'),
            gettext_noop('Transfer #%(id)s status was updated'),
            Action.TRANSFER_STATUS_UPDATED,
            transfer,
            sender_id=user.id
        )
        if completed:
            from core.schemas.rating import request_rating
            await request_rating(transfer, user.id)
        args = (user.id, Action.TRANSFER_STATUS_UPDATED, receiver_ids)
        await utils.broadcast(*args, transfer_id=str(transfer.id))
        return transfer

    @sb.mutation(description='CUSTOMER, OPERATOR, ADMIN, STAFF, GUEST')
    @permission_required('CUSTOMER', 'OPERATOR', 'ADMIN', 'STAFF', 'GUEST')
    async def cancel_transfer(
        root, info: Info,
        data: inputs.CancelTransfer
    ) -> outputs.Transfer:
        """
        Unpaid: the payment link is expired. Paid: the payment is refunded,
        a customer's cancellation keeps the CANCEL_PENALTY_RULES share.
        A reason is required: an active `reasons` item of the caller's
        category (customer PENDING: CUSTOMER_TERMINATION, customer ACCEPTED:
        CUSTOMER_CANCELLATION, others: OPERATOR_CANCELLATION) or a free text.
        A round trip is cancelled on its outbound, its return transfer is
        cancelled with it (one refund of the payment, the penalty by the
        outbound pickup time). The return alone: ERR071, except for
        OPERATOR/ADMIN/STAFF once the outbound can't be cancelled (started
        or completed), then its price is refunded without a penalty.
        """
        user = info.context['user']
        expand = ['state']
        args = (user, data.id, CANCELLABLE_STATUSES, expand)
        transfer = await get_transfer(*args)
        return_transfer = None
        if transfer.return_of_id:
            outbounds = models.Transfer.objects.filter(pk=transfer.return_of_id)
            status = await outbounds.values_list('status', flat=True).afirst()
            alone = (
                user.role in utils.DISPATCH_ROLES
                and status not in CANCELLABLE_STATUSES
            )
            assert alone, dumps({'code': 'ERR071'})
        else:
            args = (transfer, CANCELLABLE_STATUSES)
            return_transfer = await get_return_transfer(*args)
        await set_cancellation_reason(user, transfer, data)
        cancel_time = timezone.now()
        refund = None
        if transfer.status == Status.PENDING:
            await psp.expire_payment_link(transfer)
            transfer.status = Status.WITHDRAWN
            action = Action.TRANSFER_WITHDRAWN
        else:
            if transfer.return_of_id:
                refund = await psp.refund_return_transfer(transfer)
            else:
                args = (user, transfer, cancel_time, return_transfer)
                refund = await psp.refund_cancelled_transfer(*args)
            transfer.status = Status.CANCELLED
            action = Action.TRANSFER_CANCELLED
        await transfer.asave()
        receiver_ids = await utils.get_receiver_ids(user.id, transfer)
        body = gettext_noop('Transfer #%(id)s was cancelled')
        if return_transfer:
            return_transfer.status = transfer.status
            return_transfer.cancellation_reason = transfer.cancellation_reason
            text = transfer.cancellation_reason_text
            return_transfer.cancellation_reason_text = text
            await return_transfer.asave()
            args = (user.id, return_transfer)
            receiver_ids |= await utils.get_receiver_ids(*args)
            body = gettext_noop(
                'Transfer #%(id)s and its return transfer were cancelled'
            )
        await utils.notify_users(
            receiver_ids,
            gettext_noop('Transfer Cancelled'),
            body,
            action,
            transfer,
            sender_id=user.id,
            email_data=get_cancelled_email(transfer, refund, return_transfer),
            event=NotificationEventCode.TRANSFER_CANCELLED
        )
        args = (user.id, action, receiver_ids)
        await utils.broadcast(*args, transfer_id=str(transfer.id))
        if return_transfer:
            await utils.broadcast(*args, transfer_id=str(return_transfer.id))
        activate(user.language)
        return transfer

    @sb.mutation(description='CUSTOMER, OPERATOR, ADMIN, STAFF')
    @permission_required('CUSTOMER', 'OPERATOR', 'ADMIN', 'STAFF')
    async def delete_transfer(
        root, info: Info,
        id: sb.ID
    ) -> outputs.SuccessResponse:
        """
        Only EXPIRED and WITHDRAWN transfers (never paid) can be deleted
        (ERR014). Legs, messages and transactions are deleted with it.
        """
        user = info.context['user']
        transfer = await get_transfer(user, id, DELETABLE_STATUSES)
        assert not transfer.return_of_id, dumps({'code': 'ERR071'})
        await transfer.adelete()
        return outputs.SuccessResponse(success=True)

    @sb.mutation(description='CUSTOMER')
    @permission_required('CUSTOMER')
    async def tip_driver(
        root, info: Info,
        data: inputs.TipDriver
    ) -> outputs.PaymentResponse:
        """
        Tip link for a COMPLETED transfer, to one of its internal drivers
        (transferDriverId, required if it has more than one). The TIP
        transaction is created and the driver is notified when the payment
        service reports success. ERR060 if the state turned payment off.
        """
        user = info.context['user']
        expand = ['customer', 'state']
        transfer = await get_transfer(user, data.id, TIPPABLE_STATUSES, expand)
        assert payment_enabled(transfer), dumps({'code': 'ERR060'})
        amount = data.amount.quantize(ZERO)
        valid = amount > ZERO and transfer.currency
        assert valid, dumps({'code': 'ERR033'})
        driver = await get_tip_driver(transfer, data.transfer_driver_id)
        await psp.get_tip_link(transfer, amount, driver)
        await transfer.asave(update_fields=['psp_data', 'updated_at'])
        return get_payment_response(
            transfer.psp_data['tip_link'],
            transfer.psp_data['tip_link_expire_time']
        )
