"""
Transfer rating: when a transfer becomes COMPLETED its customer is asked to
rate it (RATING_REQUEST event, rating_request email). The customer gives
1-5 stars and an optional comment once per transfer, changeable until
Transfer.rating_deadline (RATING_DAYS). LOW_RATING_STARS or fewer notify
ADMIN/STAFF and the transfer's operator (LOW_RATING event).
"""
from django.conf import settings
from django.db.models import Avg
from django.utils import timezone
from django.utils.translation import activate, gettext_noop
from json import dumps
import strawberry as sb
import strawberry_django as sbd
from strawberry import Info
from strawberry_django.pagination import OffsetPaginationInput
from typing import List, Optional
from core import enums, inputs, models, outputs, utils
from core.decorators import permission_required
from core.schemas.transfer import get_transfer


Action = enums.Action
Status = enums.TransferStatus
NotificationEventCode = enums.NotificationEventCode
MAX_COMMENT = 1000


def get_rating_email(transfer, rating=None):
    """rating_request email; with a rating, low_rating (stars + comment)."""
    email_transfer = utils.get_email_transfer(transfer)
    if rating is None:
        return {
            'action': 'rating_request',
            'subject': gettext_noop('How was your transfer?'),
            'transfer': email_transfer,
            'link': utils.get_transfer_link(transfer),
        }
    email_transfer['rating'] = rating.stars
    return {
        'action': 'low_rating',
        'subject': gettext_noop('Low Rating'),
        'transfer': email_transfer,
        'message': rating.comment,
        'link': utils.get_transfer_link(transfer),
    }


async def request_rating(transfer, sender_id=None):
    """The customer of a transfer that just became COMPLETED."""
    await utils.notify_users(
        [transfer.customer_id],
        gettext_noop('How was your transfer?'),
        gettext_noop('Rate your transfer #%(id)s, it takes a few seconds'),
        Action.RATING_REQUEST,
        transfer,
        sender_id=sender_id,
        email_data=get_rating_email(transfer),
        event=NotificationEventCode.RATING_REQUEST
    )


async def notify_low_rating(transfer, rating):
    admin_ids = await utils.get_admin_ids()
    receiver_ids = list((admin_ids | {transfer.operator_id}) - {None})
    await utils.notify_users(
        receiver_ids,
        gettext_noop('Low Rating'),
        gettext_noop('Transfer #%(id)s received a low rating'),
        Action.LOW_RATING,
        transfer,
        sender_id=rating.user_id,
        email_data=get_rating_email(transfer, rating),
        event=NotificationEventCode.LOW_RATING
    )


def is_low(stars):
    return stars <= settings.LOW_RATING_STARS


@sb.type
class Query:
    @sbd.field(description='ADMIN, STAFF, OPERATOR (ratings of own transfers)')
    @permission_required('ADMIN', 'STAFF', 'OPERATOR')
    async def transfer_ratings(
        root, info: Info,
        filters: Optional[outputs.TransferRatingFilter] = sb.UNSET,
        ordering: Optional[List[outputs.TransferRatingOrder]] = sb.UNSET,
        pagination: Optional[OffsetPaginationInput] = sb.UNSET
    ) -> outputs.TransferRatingsPaginated:
        user = info.context['user']
        activate(user.language)
        ratings = models.TransferRating.objects.filter(
            transfer__in=utils.get_transfers(user)
        )
        if filters:
            ratings = sbd.filters.apply(filters, ratings, info)
        count = await utils.get_count(info, ratings)
        average = await ratings.order_by().aaggregate(value=Avg('stars'))
        if ordering:
            args = (outputs.TransferRatingOrder, ordering, info, ratings)
            ratings = sbd.ordering.apply_ordering(*args)
        if pagination:
            ratings = sbd.pagination.apply(pagination, ratings)
        return outputs.TransferRatingsPaginated(
            ratings=ratings, count=count, average=average['value']
        )


@sb.type
class Mutation:
    @sb.mutation(description='CUSTOMER, GUEST')
    @permission_required('CUSTOMER', 'GUEST')
    async def rate_transfer(
        root, info: Info,
        data: inputs.RateTransfer
    ) -> outputs.Transfer:
        """
        Rates (or re-rates) the customer's COMPLETED transfer (ERR014) until
        its ratingDeadline (ERR069). stars 1-5, comment up to 1000 chars
        (ERR030). Falling to LOW_RATING_STARS or fewer notifies ADMIN/STAFF
        and the operator once (not again while it stays low).
        """
        user = info.context['user']
        transfer = await get_transfer(user, data.transfer_id, [Status.COMPLETED])
        assert transfer.customer_id == user.id, dumps({'code': 'ERR013'})
        comment = (data.comment or '').strip()
        valid = 1 <= data.stars <= 5 and len(comment) <= MAX_COMMENT
        assert valid, dumps({'code': 'ERR030'})
        in_period = timezone.now() <= transfer.rating_deadline
        assert in_period, dumps({'code': 'ERR069'})
        rating = await models.TransferRating.objects.filter(
            transfer=transfer
        ).afirst()
        was_low = bool(rating) and is_low(rating.stars)
        if rating is None:
            rating = models.TransferRating(transfer=transfer, user=user)
        rating.stars = data.stars
        if data.comment is not sb.UNSET:
            rating.comment = comment
        await rating.asave()
        if is_low(rating.stars) and not was_low:
            await notify_low_rating(transfer, rating)
        activate(user.language)
        return transfer
