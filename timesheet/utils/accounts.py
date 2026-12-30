import logging

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework.authtoken.models import Token

logger = logging.getLogger(__name__)


def _find_user(email):
    """Return the account to use for the email, or None.

    Emails are not unique, so prefer the account ERPNext verified before, then
    the one named after the email, then the oldest.
    """
    users = list(
        get_user_model().objects.filter(email__iexact=email).order_by('id'))
    if len(users) > 1:
        logger.warning(
            'Several accounts share one email, user ids: %s',
            [user.pk for user in users])
    verified_ids = set(EmailAddress.objects.filter(
        user__in=users, email__iexact=email, verified=True
    ).values_list('user_id', flat=True))
    users.sort(key=lambda user: (
        user.pk not in verified_ids,
        user.username.lower() != email.lower(),
    ))
    return users[0] if users else None


def _available_username(email, user=None):
    """Return the email, with a suffix when another account has that username."""
    others = get_user_model().objects.all()
    if user:
        others = others.exclude(pk=user.pk)
    username = email
    suffix = 1
    while others.filter(username=username).exists():
        suffix += 1
        username = f'{email}-{suffix}'
    return username


@transaction.atomic
def get_or_create_erpnext_user(email, first_name='', last_name=''):
    """Return the local user for an email that ERPNext has just authenticated.

    An existing account may have been set up by someone else who merely claimed
    the email. The first time ERPNext vouches for it, credentials that predate
    the login are revoked: changing the password also ends open sessions. Staff
    accounts are only granted by an admin, so they keep theirs.
    """
    user = _find_user(email)
    if user is None:
        user = get_user_model().objects.create_user(
            username=_available_username(email),
            email=email,
            first_name=first_name,
            last_name=last_name,
        )
    else:
        user.username = _available_username(email, user)
        user.first_name = first_name
        user.last_name = last_name
        verified = EmailAddress.objects.filter(
            user=user, email__iexact=email, verified=True).exists()
        if not verified and not (user.is_staff or user.is_superuser):
            user.set_unusable_password()
            Token.objects.filter(user=user).delete()
        user.save()

    EmailAddress.objects.filter(
        email__iexact=email).exclude(user=user).delete()
    EmailAddress.objects.filter(user=user).exclude(
        email=email.lower()).delete()
    EmailAddress.objects.update_or_create(
        user=user, email=email.lower(),
        defaults={'verified': True, 'primary': True})
    return user
