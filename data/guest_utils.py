import re

from django.conf import settings


def normalize_guest_phone(value):
    """Return Ghana phone numbers in the local 0XXXXXXXXX format."""
    digits = re.sub(r'\D', '', str(value or ''))
    if digits.startswith('00233'):
        digits = digits[2:]
    if digits.startswith('233') and len(digits) == 12:
        digits = f'0{digits[3:]}'
    elif len(digits) == 9:
        digits = f'0{digits}'
    return digits


def guest_paystack_email(order_id):
    """Build Paystack's required email without collecting customer email."""
    compact_id = str(order_id).replace('-', '')
    domain = getattr(settings, 'MAIN_DOMAIN', 'trustbyte.com')
    return f'guest-{compact_id}@{domain}'
