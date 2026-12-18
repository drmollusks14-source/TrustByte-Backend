import requests
from django.conf import settings
import json
import hmac
import hashlib
import logging
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, ROUND_UP
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

MONEY_QUANTUM = Decimal('0.01')
DEFAULT_PAYSTACK_TRANSACTION_FEE_RATE = Decimal('0.0195')


class PaystackAPIError(RuntimeError):
    """Raised when Paystack cannot return a usable API response."""


def get_paystack_transaction_fee_rate():
    """Return the configured Paystack fee as a decimal fraction."""
    raw_rate = getattr(
        settings,
        'PAYSTACK_TRANSACTION_FEE_RATE',
        DEFAULT_PAYSTACK_TRANSACTION_FEE_RATE,
    )
    raw_text = str(raw_rate).strip()
    explicitly_percent = raw_text.endswith('%')
    if explicitly_percent:
        raw_text = raw_text[:-1].strip()

    try:
        rate = Decimal(raw_text)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(
            'PAYSTACK_TRANSACTION_FEE_RATE must be a decimal fraction or percentage.'
        ) from exc

    if explicitly_percent or rate >= 1:
        logger.warning(
            'paystack.fee_rate_percent_normalized configured_value=%s',
            raw_rate,
        )
        rate = rate / Decimal('100')

    if rate < 0 or rate >= 1:
        raise ValueError(
            'PAYSTACK_TRANSACTION_FEE_RATE must resolve to at least 0 and below 1.'
        )
    return rate


def calculate_paystack_charge(base_amount):
    """
    Gross up a business amount so the Paystack deduction is customer-funded.

    Paystack applies its percentage to the full amount charged, including the
    surcharge. Dividing by (1 - rate), then rounding upward to the next pesewa,
    prevents the business from absorbing the remaining fraction of the fee.
    """
    try:
        base = Decimal(str(base_amount)).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError('Payment amount must be a valid decimal value.') from exc
    if base < 0:
        raise ValueError('Payment amount cannot be negative.')

    rate = get_paystack_transaction_fee_rate()
    if base == 0 or rate == 0:
        total = base
    else:
        total = (base / (Decimal('1') - rate)).quantize(
            MONEY_QUANTUM,
            rounding=ROUND_UP,
        )

    return {
        'base_amount': base,
        'transaction_fee': total - base,
        'total_amount': total,
        'fee_rate': rate,
    }


def paystack_fee_metadata(breakdown):
    """JSON-safe metadata stored with a Paystack-backed transaction."""
    return {
        'paystack_base_amount': str(breakdown['base_amount']),
        'paystack_transaction_fee': str(breakdown['transaction_fee']),
        'paystack_total_amount': str(breakdown['total_amount']),
        'paystack_fee_rate': str(breakdown['fee_rate']),
    }


def paystack_breakdown_payload(breakdown):
    """Stable API payload used by the frontend to display the fee breakdown."""
    return {
        'base_amount': str(breakdown['base_amount']),
        'transaction_fee': str(breakdown['transaction_fee']),
        'total_amount': str(breakdown['total_amount']),
        'fee_label': 'Paystack transaction fee',
    }


def paystack_breakdown_from_transaction(transaction, fallback_amount=None):
    """Read a stored breakdown while remaining compatible with old payments."""
    metadata = (getattr(transaction, 'metadata', None) or {}) if transaction else {}
    base_raw = metadata.get('paystack_base_amount', fallback_amount)
    total_raw = metadata.get(
        'paystack_total_amount',
        getattr(transaction, 'amount', None) if transaction else fallback_amount,
    )
    fee_raw = metadata.get('paystack_transaction_fee')

    try:
        base = Decimal(str(base_raw)).quantize(MONEY_QUANTUM)
        total = Decimal(str(total_raw)).quantize(MONEY_QUANTUM)
        fee = (
            Decimal(str(fee_raw)).quantize(MONEY_QUANTUM)
            if fee_raw is not None
            else max(total - base, Decimal('0.00'))
        )
    except (InvalidOperation, TypeError, ValueError):
        base = Decimal(str(fallback_amount or '0')).quantize(MONEY_QUANTUM)
        total = base
        fee = Decimal('0.00')

    return {
        'base_amount': base,
        'transaction_fee': fee,
        'total_amount': total,
        'fee_rate': get_paystack_transaction_fee_rate(),
    }


def expected_paystack_amount(transaction, fallback_amount=None):
    return paystack_breakdown_from_transaction(
        transaction,
        fallback_amount,
    )['total_amount']


def paystack_payment_matches_amount(verify_response, expected_amount):
    """Validate the currency and exact amount reported by Paystack."""
    payment_data = verify_response.get('data', {}) or {}
    amount_minor = payment_data.get('amount')
    currency = payment_data.get('currency')

    if currency and str(currency).upper() != 'GHS':
        return False, 'Payment currency does not match the order currency.'
    if amount_minor is None:
        return True, None

    try:
        paid_amount = (Decimal(str(amount_minor)) / Decimal('100')).quantize(MONEY_QUANTUM)
        expected = Decimal(str(expected_amount)).quantize(MONEY_QUANTUM)
    except (InvalidOperation, TypeError, ValueError):
        return False, 'Payment amount returned by Paystack is invalid.'

    if paid_amount != expected:
        return False, 'Payment amount does not match the expected Paystack total.'
    return True, None


class PaystackAPI:
    def __init__(self):
        self.secret_key = settings.PAYSTACK_SECRET_KEY
        self.public_key = settings.PAYSTACK_PUBLIC_KEY
        self.base_url = "https://api.paystack.co"
        self.timeout = max(
            1.0,
            float(getattr(settings, 'PAYSTACK_HTTP_TIMEOUT', 20)),
        )
    
    def _get_headers(self):
        return {
            "Authorization": f"Bearer {self.secret_key}",
            "Content-Type": "application/json"
        }
    
    def initialize_transaction(self, email, amount, reference=None, callback_url=None):
        """Initialize a payment transaction"""
        url = f"{self.base_url}/transaction/initialize"

        try:
            amount_decimal = Decimal(str(amount)).quantize(
                MONEY_QUANTUM,
                rounding=ROUND_HALF_UP,
            )
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError('Payment amount must be a valid decimal value.') from exc
        
        data = {
            "email": email,
            "amount": int(amount_decimal * 100),
            "currency": "GHS",
            "callback_url": callback_url or settings.PAYSTACK_CALLBACK_URL
        }
        
        if reference:
            data["reference"] = reference

        callback_host = urlparse(data['callback_url']).netloc
        started_at = time.monotonic()
        logger.info(
            'paystack.initialize.start reference=%s amount_minor=%s '
            'callback_host=%s',
            reference,
            data['amount'],
            callback_host,
        )

        try:
            response = requests.post(
                url,
                headers=self._get_headers(),
                json=data,
                timeout=self.timeout,
            )
        except requests.exceptions.RequestException as exc:
            logger.exception(
                'paystack.initialize.request_error reference=%s elapsed_ms=%s',
                reference,
                round((time.monotonic() - started_at) * 1000),
            )
            raise PaystackAPIError('Could not reach Paystack.') from exc

        try:
            payload = response.json()
        except ValueError as exc:
            logger.error(
                'paystack.initialize.invalid_json reference=%s http_status=%s '
                'content_type=%s elapsed_ms=%s',
                reference,
                response.status_code,
                response.headers.get('Content-Type'),
                round((time.monotonic() - started_at) * 1000),
            )
            raise PaystackAPIError('Paystack returned an invalid response.') from exc

        if not isinstance(payload, dict):
            logger.error(
                'paystack.initialize.invalid_payload reference=%s http_status=%s '
                'payload_type=%s',
                reference,
                response.status_code,
                type(payload).__name__,
            )
            raise PaystackAPIError('Paystack returned an invalid response.')

        logger.info(
            'paystack.initialize.complete reference=%s http_status=%s '
            'paystack_status=%s message=%s elapsed_ms=%s',
            reference,
            response.status_code,
            payload.get('status'),
            payload.get('message'),
            round((time.monotonic() - started_at) * 1000),
        )
        return payload
    

    def verify_webhook(self, payload, signature):
        """
        Verify Paystack webhook signature
        """
        if not signature or not payload:
            return False
            
        try:
            computed_signature = hmac.new(
                self.secret_key.encode('utf-8'),
                payload,
                hashlib.sha512
            ).hexdigest()
            
            return hmac.compare_digest(computed_signature, signature)
            
        except Exception as e:
            logger.error(f"Error verifying webhook: {e}")
            return False
    
    def verify_transaction(self, reference):
        """
        Verifies a transaction using the Paystack API
        """
        url = f"{self.base_url}/transaction/verify/{reference}"
        started_at = time.monotonic()
        logger.info('paystack.verify.start reference=%s', reference)

        try:
            response = requests.get(
                url,
                headers=self._get_headers(),
                timeout=self.timeout,
            )
            response.raise_for_status()

            data = response.json()
            if not isinstance(data, dict):
                raise PaystackAPIError('Paystack returned an invalid response.')
            logger.info(
                'paystack.verify.complete reference=%s http_status=%s '
                'paystack_status=%s payment_status=%s elapsed_ms=%s',
                reference,
                response.status_code,
                data.get('status'),
                (data.get('data') or {}).get('status')
                if isinstance(data.get('data'), dict)
                else None,
                round((time.monotonic() - started_at) * 1000),
            )
            return data

        except PaystackAPIError as err:
            logger.exception('paystack.verify.invalid_payload reference=%s', reference)
            return {'status': False, 'message': str(err)}
        except requests.exceptions.RequestException as err:
            logger.exception(
                'paystack.verify.request_error reference=%s elapsed_ms=%s',
                reference,
                round((time.monotonic() - started_at) * 1000),
            )
            return {'status': False, 'message': str(err)}
        except (json.JSONDecodeError, ValueError) as err:
            logger.exception('paystack.verify.invalid_json reference=%s', reference)
            return {'status': False, 'message': 'Invalid response from Paystack'}

    
    def create_transfer_recipient(self, recipient_type, name, **kwargs):
        url = f"{self.base_url}/transferrecipient"
        
        data = {
            "type": recipient_type,
            "name": name,
            "currency": kwargs.get('currency', 'GHS')
        }
        
        # Add type-specific details
        if recipient_type == "nuban":
            data["account_number"] = kwargs['account_number']
            data["bank_code"] = kwargs['bank_code']
        elif recipient_type == "mobile_money":
            data["details"] = {
                "phone": kwargs['phone'],
                "provider": kwargs['provider']
            }
        else:
            raise ValueError(f"Unsupported recipient type: {recipient_type}")
            
        response = requests.post(url, headers=self._get_headers(), json=data)
        return response.json()
      
    def initiate_transfer(self, amount, recipient_code, reason):
        """Initiate transfer to recipient"""
        url = f"{self.base_url}/transfer"
        data = {
            "source": "balance",
            "amount": int(amount * 100),
            "recipient": recipient_code,
            "reason": reason
        }
        response = requests.post(url, headers=self._get_headers(), json=data)
        return response.json()
    
    def list_banks(self, country="ghana", currency="GHS"):
        """Get list of supported banks"""
        url = f"{self.base_url}/bank"
        params = {
            "country": country,
            "currency": currency
        }
        response = requests.get(url, headers=self._get_headers(), params=params)
        return response.json()
    
    def check_wallet_balance(self, user, amount):
        """Check if user has sufficient wallet balance"""
        if not hasattr(user, 'wallet'):
            return False
        return user.wallet.balance >= Decimal(str(amount))


    def deduct_wallet_balance(self, user, amount):
        """Deduct amount from user's wallet"""
        wallet = user.wallet
        if wallet.balance < Decimal(str(amount)):
            raise ValueError("Insufficient balance")
        wallet.balance -= Decimal(str(amount))
        wallet.save()
        return wallet.balance


    def refund_wallet_balance(self, user, amount):
        """Refund amount back to user's wallet"""
        wallet = user.wallet
        wallet.balance += Decimal(str(amount))
        wallet.save()
        return wallet.balance


    def generate_transfer_reference(self, user_id):
        """Generate unique reference for transfer"""
        import time
        import random
        import string
        timestamp = int(time.time() * 1000)
        random_str = ''.join(random.choices(string.ascii_lowercase + string.digits, k=6))
        return f"WDL_{user_id}_{timestamp}_{random_str}"




    def create_paystack_recipient(self, user, data):
        """Create transfer recipient on Paystack"""
        provider_type = data.get('provider_type')
        account_holder_name = data.get('account_holder_name')
        
        if provider_type == 'bank':
            payload = {
                "type": "nuban",
                "name": account_holder_name,
                "account_number": data['account_number'],
                "bank_code": data['bank_code'],
                "currency": "GHS"
            }
        else:
            # Mobile money - correct structure per Paystack docs
            # Map network to Paystack bank_code values
            bank_code_mapping = {
                'mtn': 'MTN',
                'telecel': 'VOD',
                'airteltigo': 'ATL'
            }
            bank_code = bank_code_mapping.get(data.get('mobile_money_network'), 'MTN')
            
            payload = {
                "type": "mobile_money",
                "name": account_holder_name,
                "account_number": data['mobile_money_number'],
                "bank_code": bank_code,
                "currency": "GHS"
            }
        
        url = f"{self.base_url}/transferrecipient"
        response = requests.post(url, json=payload, headers=self._get_headers())
        result = response.json()
        
        logger.info(
            'paystack.recipient.complete provider_type=%s status=%s message=%s',
            provider_type,
            result.get('status'),
            result.get('message'),
        )
        
        if not result.get('status'):
            error_msg = result.get('message', 'Unknown error')
            raise Exception(f"Paystack error: {error_msg}")
        
        return result['data']['recipient_code']




    def initiate_paystack_transfer(self, recipient_code, amount, reference, reason=None):
        """Initiate transfer to recipient"""
        amount_in_pesewas = int(Decimal(str(amount)) * 100)
        
        payload = {
            "source": "balance",
            "amount": amount_in_pesewas,
            "recipient": recipient_code,
            "reference": reference,
            "reason": reason or "Wallet withdrawal"
        }
        
        url = f"{self.base_url}/transfer"
        headers = {
            "Authorization": f"Bearer {self.secret_key}",
            "Content-Type": "application/json"
        }
        
        response = requests.post(url, json=payload, headers=headers)
        result = response.json()
        
        if not result.get('status'):
            raise Exception(f"Transfer failed: {result.get('message', 'Unknown error')}")
        
        return result['data']
    


# Helper functions
def get_paystack_client():
    return PaystackAPI()

def is_payment_successful(verify_response):
    """Check if payment was successful with proper error handling"""
    try:
        return (verify_response.get('status') is True and 
                verify_response.get('data', {}).get('status') == 'success')
    except (KeyError, AttributeError, TypeError):
        return False
