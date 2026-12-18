from decimal import Decimal
from unittest.mock import Mock, patch

import requests
from rest_framework import status
from rest_framework.test import APITestCase

from account.models import Transaction, User
from data.models import (
    DataServiceProvider,
    UtilityOrder,
    UtilityProviderConfig,
)
from data.utility_services import process_utility_payment


class UtilityServiceTests(APITestCase):
    def setUp(self):
        self.provider = DataServiceProvider.objects.create(
            name='DataPlug utilities test',
            api_url='https://api.dataplug.store/functions/v1/purchase',
            api_key='test-api-key',
            network_mappings={},
            settings={'timeout': 8},
        )
        self.config = UtilityProviderConfig.objects.create(
            service_type=UtilityProviderConfig.ServiceType.DSTV,
            provider=self.provider,
            endpoint_url='https://api.dataplug.store/functions/v1/partner-services',
        )
        UtilityProviderConfig.objects.create(
            service_type=UtilityProviderConfig.ServiceType.ECG,
            provider=self.provider,
            endpoint_url='https://api.dataplug.store/functions/v1/partner-services',
        )
        self.guest_token = 'guest-utility-token-that-is-long-enough-12345'

    @staticmethod
    def provider_response(payload, status_code=200):
        response = Mock(status_code=status_code, ok=200 <= status_code < 300)
        response.json.return_value = payload
        return response

    def paid_ecg_order(self):
        user = User.objects.create_user(
            username=f'utility-customer-{User.objects.count()}',
            email='utility@example.com',
            phone_number='0241234567',
            password='pass',
            role=User.Role.CUSTOMER,
        )
        payment = Transaction.objects.create(
            user=user,
            amount=Decimal('101.99'),
            transaction_type=Transaction.TransactionType.PURCHASE,
            source=Transaction.Source.UTILITIES,
            status=Transaction.Status.COMPLETED,
        )
        return UtilityOrder.objects.create(
            customer=user,
            service_type=UtilityProviderConfig.ServiceType.ECG,
            recipient='01234567890',
            phone_number='0241234567',
            customer_name='AMA MENSAH',
            amount=Decimal('100.00'),
            transaction=payment,
            payment_status=Transaction.Status.COMPLETED,
        )

    @patch('data.utility_services.requests.post')
    def test_lookup_sends_only_the_documented_provider_fields(self, post):
        post.return_value = self.provider_response({
            'success': True,
            'service_type': 'dstv',
            'recipient': '7012345678',
            'customer_name': 'KOFI MENSAH',
            'detail': None,
        })

        response = self.client.post('/data/utilities/lookup/', {
            'service_type': 'dstv',
            'recipient': '7012 345 678',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['data']['customer_name'], 'KOFI MENSAH')
        _, kwargs = post.call_args
        self.assertEqual(kwargs['json'], {
            'action': 'lookup',
            'service_type': 'dstv',
            'recipient': '7012345678',
        })
        self.assertEqual(kwargs['headers']['x-api-key'], 'test-api-key')
        self.assertNotIn('idempotency-key', kwargs['headers'])

    @patch('data.utility_services.requests.post')
    @patch('data.utility_views.PaystackAPI.initialize_transaction')
    def test_guest_can_create_order_and_initialize_fee_aware_payment(self, initialize, post):
        post.return_value = self.provider_response({
            'success': True,
            'service_type': 'dstv',
            'recipient': '7012345678',
            'customer_name': 'KOFI MENSAH',
            'detail': None,
        })
        initialize.return_value = {
            'status': True,
            'data': {
                'authorization_url': 'https://paystack.test/utility',
                'access_code': 'utility-access',
            },
        }

        created = self.client.post(
            '/data/utility-orders/',
            {
                'service_type': 'dstv',
                'recipient': '7012345678',
                'amount': '100.00',
                'guest_name': 'Guest Buyer',
            },
            format='json',
            HTTP_X_GUEST_TOKEN=self.guest_token,
            HTTP_HOST='trustbyte.com',
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        order_id = created.data['data']['order']['id']

        payment = self.client.post(
            f'/data/utility-orders/{order_id}/pay/',
            format='json',
            HTTP_X_GUEST_TOKEN=self.guest_token,
            HTTP_HOST='trustbyte.com',
        )
        self.assertEqual(payment.status_code, status.HTTP_200_OK)
        self.assertEqual(payment.data['data']['authorization_url'], 'https://paystack.test/utility')

        order = UtilityOrder.objects.select_related('transaction').get(id=order_id)
        self.assertEqual(order.transaction.source, Transaction.Source.UTILITIES)
        self.assertEqual(order.transaction.metadata['payment_type'], 'UTILITY_PAYMENT')
        self.assertEqual(order.transaction.metadata['utility_order_id'], str(order.id))
        self.assertGreater(order.transaction.amount, order.amount)
        initialize.assert_called_once()
        self.assertIn('utility_order=', initialize.call_args.kwargs['callback_url'])

    @patch('data.utility_services.requests.post')
    def test_paid_order_uses_stable_idempotency_key_and_cannot_fulfil_twice(self, post):
        order = self.paid_ecg_order()
        post.return_value = self.provider_response({
            'success': True,
            'purchase': {
                'id': 'provider-purchase-id',
                'service_type': 'ecg',
                'recipient': '01234567890',
                'amount': 100,
                'status': 'completed',
                'provider_reference': 'KB778899',
                'commission_rate': 0.006,
                'commission_amount': 0.6,
                'created_at': '2026-11-25T12:00:00Z',
            },
            'wallet_balance': 200.6,
        })

        success, error, _ = process_utility_payment(order.id)
        repeated_success, repeated_error, _ = process_utility_payment(order.id)

        self.assertTrue(success)
        self.assertIsNone(error)
        self.assertTrue(repeated_success)
        self.assertIsNone(repeated_error)
        self.assertEqual(post.call_count, 1)
        _, kwargs = post.call_args
        self.assertEqual(kwargs['headers']['idempotency-key'], f'utility-{order.id}')
        self.assertEqual(kwargs['json'], {
            'action': 'purchase',
            'service_type': 'ecg',
            'recipient': '01234567890',
            'amount': 100.0,
            'phone_number': '0241234567',
        })
        order.refresh_from_db()
        self.assertEqual(order.status, UtilityOrder.Status.COMPLETED)
        self.assertEqual(order.provider_reference, 'KB778899')
        self.assertEqual(order.commission_amount, Decimal('0.60'))
        self.assertNotIn('wallet_balance', order.provider_response)

    @patch('data.utility_services.requests.post', side_effect=requests.Timeout)
    def test_provider_timeout_keeps_paid_order_retryable(self, post):
        order = self.paid_ecg_order()

        success, error, _ = process_utility_payment(order.id)

        self.assertFalse(success)
        self.assertIn('did not respond', error)
        order.refresh_from_db()
        self.assertEqual(order.status, UtilityOrder.Status.PROCESSING)
        self.assertEqual(order.payment_status, Transaction.Status.COMPLETED)
        self.assertEqual(order.provider_attempt_count, 1)

    @patch('data.utility_services.requests.post')
    def test_definitive_provider_failure_marks_paid_order_for_refund(self, post):
        order = self.paid_ecg_order()
        post.return_value = self.provider_response(
            {'success': False, 'error': 'Provider failed and wallet refunded.'},
            status_code=502,
        )

        success, error, _ = process_utility_payment(order.id)

        self.assertFalse(success)
        self.assertIn('refund is required', error.lower())
        order.refresh_from_db()
        self.assertEqual(order.status, UtilityOrder.Status.REFUND_REQUIRED)
        self.assertEqual(order.payment_status, Transaction.Status.COMPLETED)
        self.assertNotIn('wallet', order.failure_reason.lower())

    @patch('data.utility_services.requests.post')
    def test_each_service_can_route_to_a_different_provider(self, post):
        alternate = DataServiceProvider.objects.create(
            name='Alternate TV provider',
            api_url='https://alternate.test/data',
            api_key='alternate-key',
            network_mappings={},
        )
        UtilityProviderConfig.objects.filter(service_type='dstv').update(
            provider=alternate,
            endpoint_url='https://alternate.test/bills',
            provider_service_type='television',
        )
        post.return_value = self.provider_response({
            'success': True,
            'customer_name': 'ROUTED CUSTOMER',
        })

        response = self.client.post('/data/utilities/lookup/', {
            'service_type': 'dstv',
            'recipient': '7012345678',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        _, kwargs = post.call_args
        self.assertEqual(kwargs['json']['service_type'], 'television')
        self.assertEqual(kwargs['headers']['x-api-key'], 'alternate-key')
        self.assertEqual(post.call_args.args[0], 'https://alternate.test/bills')
