from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import Mock, patch

import requests
from django.core.management import call_command
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from account.models import Transaction, User, Wallet

from .delivery_stats import get_delivery_stats
from .management.commands import sync_data_order_statuses as status_sync
from .models import DataPackage, DataServiceProvider, NetworkProviderConfig, Order
from .provider_status import (
    DATAPLUG_PURCHASE_URL, DATAPLUG_TRACK_URL, reported_order_status, saved_provider_state, saved_provider_status,
)
from .serializers import OrderSerializer
from .services import process_successful_payment, retry_failed_order, track_order_status


class DataPlugFulfillmentTests(TestCase):
    def setUp(self):
        self.provider = DataServiceProvider.objects.create(
            name='DataPlug', api_url=DATAPLUG_PURCHASE_URL, api_key='test-key',
        )
        NetworkProviderConfig.objects.create(network='mtn_express', provider=self.provider)
        self.package = DataPackage.objects.create(
            network='MTN Express', size_gb='1.00', base_price_customer='5.00', base_price_agent='4.00',
        )
        self.agent = User.objects.create_user(
            username='delivery-agent', phone_number='0243000100', role=User.Role.AGENT,
        )
        self.payment = Transaction.objects.create(
            amount='5.00', transaction_type=Transaction.TransactionType.PURCHASE,
            source=Transaction.Source.DATASELLING, status=Transaction.Status.COMPLETED,
        )
        self.order = Order.objects.create(
            package=self.package, recipient_phone='0243000101', customer_price='5.00', agent=self.agent,
            agent_profit='1.00', transaction=self.payment,
        )
        self.placed_at = timezone.now() - timedelta(minutes=3)
        Order.objects.filter(pk=self.order.pk).update(created_at=self.placed_at)

    @staticmethod
    def reply(status='processing', *, reference='dataplug-order-id', http_status=200, **data):
        return Mock(status_code=http_status, **{'json.return_value': {
            'success': True, 'status': 'success', 'wallet_balance': 120,
            'data': {'order_id': reference, 'status': status, 'payment_status': 'paid', **data},
        }})

    def accept_order(self):
        with patch('data.services.requests.post', return_value=self.reply()):
            self.assertEqual(process_successful_payment(self.order), (True, None))

    def assert_payment_paid(self):
        self.order.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.order.payment_status, Transaction.Status.COMPLETED)
        self.assertEqual(self.payment.status, Transaction.Status.COMPLETED)

    def mark_submitted(self, *, placed_at=None, **fields):
        Order.objects.filter(pk=self.order.pk).update(
            **{
                'provider': self.provider,
                'payment_status': Transaction.Status.COMPLETED,
                'status': Order.Status.PROCESSING,
                'provider_response': {'data': {'order_id': 'dataplug-order-id', 'status': 'processing'}},
                'created_at': placed_at or self.placed_at,
                **fields,
            },
        )
        self.order.refresh_from_db()

    def create_sub_agent(self):
        return User.objects.create_user(
            username='delivery-sub-agent', email='delivery-sub-agent@example.com',
            phone_number='0243000103', role=User.Role.SUB_AGENT,
        )

    def run_sync(self, *args):
        call_command('sync_data_order_statuses', *args, stdout=StringIO())

    @patch('data.services.requests.post')
    def test_purchase_acceptance_does_not_deliver_or_credit_and_is_not_repeated(self, post):
        post.return_value = self.reply()
        self.assertEqual(process_successful_payment(self.order), (True, None))
        self.assertEqual(process_successful_payment(self.order), (True, None))

        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs['json']['network'], 'mtn_express')
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.PROCESSING)
        self.assertIsNone(self.order.delivered_at)
        self.assertEqual(self.order.provider_response['data']['order_id'], 'dataplug-order-id')
        self.assertNotIn('wallet_balance', self.order.provider_response)
        self.assertFalse(Transaction.objects.filter(transaction_type=Transaction.TransactionType.COMMISSION).exists())

    @patch('data.services.requests.get')
    def test_follows_canonical_status_and_only_credits_confirmed_delivery(self, fetch):
        self.accept_order()
        for provider_status, expected in [('waiting', Order.Status.WAITING), ('unverified', Order.Status.UNVERIFIED)]:
            fetch.return_value = self.reply(provider_status, order_status='delivered', payment_status='refunded')
            self.assertTrue(track_order_status(self.order)[0])
            self.assert_payment_paid()
            self.assertEqual(self.order.status, expected)
            self.assertIsNone(self.order.delivered_at)
        self.assertFalse(Transaction.objects.filter(transaction_type=Transaction.TransactionType.COMMISSION).exists())

        delivered_at = self.placed_at + timedelta(minutes=2)
        fetch.return_value = self.reply('delivered', updated_at=delivered_at.isoformat())
        self.assertTrue(track_order_status(self.order)[0])
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.COMPLETED)
        self.assertEqual(self.order.delivered_at, delivered_at)
        self.assertEqual(saved_provider_status(self.order), 'delivered')
        self.assertTrue(track_order_status(self.order)[0])
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(fetch.call_args.args, (DATAPLUG_TRACK_URL,))
        self.assertEqual(fetch.call_args.kwargs['params'], {'reference': 'dataplug-order-id'})
        self.assertEqual(Wallet.objects.get(user=self.agent).balance, Decimal('1.00'))
        self.assertEqual(Transaction.objects.filter(transaction_type=Transaction.TransactionType.COMMISSION).count(), 1)

    @patch('data.services.requests.get')
    def test_provider_refund_does_not_refund_the_customer_payment(self, fetch):
        self.accept_order()
        fetch.return_value = self.reply('refunded', payment_status='refunded')
        self.assertTrue(track_order_status(self.order)[0])
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.REFUNDED)
        self.assertIsNone(self.order.refunded_at)
        self.assertIsNone(self.order.delivered_at)
        self.assertFalse(Transaction.objects.filter(transaction_type=Transaction.TransactionType.REFUND).exists())

    @patch('data.services.requests.get')
    def test_bad_order_reference_and_unknown_status_leave_saved_order_unchanged(self, fetch):
        self.accept_order()
        for response in [self.reply('delivered', reference='someone-else'), self.reply('undelivered'), self.reply(None)]:
            fetch.return_value = response
            self.assertFalse(track_order_status(self.order)[0])
            self.assert_payment_paid()
            self.assertEqual(self.order.status, Order.Status.PROCESSING)
            self.assertIsNone(self.order.delivered_at)

    @patch('data.services.requests.post')
    def test_provider_rejection_leaves_payment_paid_and_retry_does_not_mark_delivered(self, post):
        post.return_value = self.reply(http_status=402)
        self.assertFalse(process_successful_payment(self.order)[0])
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.FAILED)

        post.return_value = self.reply()
        self.assertEqual(retry_failed_order(self.order), (True, None))
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.PROCESSING)
        self.assertIsNone(self.order.delivered_at)
        self.assertEqual(self.order.retry_count, 1)

    @patch('data.services.requests.post', side_effect=requests.Timeout)
    def test_uncertain_submission_does_not_retry_or_mark_a_paid_order_failed(self, post):
        self.assertFalse(process_successful_payment(self.order)[0])
        process_successful_payment(self.order)
        self.assertFalse(retry_failed_order(self.order)[0])
        post.assert_called_once()
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.PROCESSING)

    @patch('data.services.requests.get')
    def test_legacy_completion_requires_confirmation_and_does_not_duplicate_commission(self, fetch):
        Order.objects.filter(pk=self.order.pk).update(
            status=Order.Status.COMPLETED, payment_status=Transaction.Status.COMPLETED,
            provider=self.provider, delivered_at=self.placed_at + timedelta(seconds=1),
            provider_response={'data': {'order_id': 'dataplug-order-id', 'status': 'processing'}},
        )
        Transaction.objects.create(
            user=self.agent, amount='1.00', transaction_type=Transaction.TransactionType.COMMISSION,
            source=Transaction.Source.DATASELLING, status=Transaction.Status.COMPLETED,
            metadata={'order_id': str(self.order.pk)},
        )
        self.order.refresh_from_db()
        orders = Order.objects.filter(pk=self.order.pk)
        self.assertEqual(get_delivery_stats(orders, 'legacy-before')['networks'], [])

        delivered_at = self.placed_at + timedelta(seconds=120)
        fetch.return_value = self.reply('delivered', updated_at=delivered_at.isoformat())
        self.assertTrue(track_order_status(self.order)[0])
        self.assert_payment_paid()
        self.assertEqual(self.order.delivered_at, delivered_at)
        self.assertEqual(get_delivery_stats(orders, 'legacy-after')['networks'][0]['average_seconds'], 120)
        self.assertEqual(Transaction.objects.filter(transaction_type=Transaction.TransactionType.COMMISSION).count(), 1)

    @patch('data.services.requests.post')
    @patch('data.services.requests.get')
    def test_sync_rechecks_legacy_orders_even_without_a_purchase_status(self, fetch, post):
        Order.objects.filter(pk=self.order.pk).update(
            status=Order.Status.COMPLETED, payment_status=Transaction.Status.COMPLETED,
            provider=self.provider, delivered_at=self.placed_at + timedelta(seconds=1),
            provider_response={'success': True, 'data': {'order_id': 'dataplug-order-id'}},
        )
        self.order.refresh_from_db()
        self.assertEqual(reported_order_status(self.order), Order.Status.UNVERIFIED)
        orders = Order.objects.filter(pk=self.order.pk)
        self.assertEqual(get_delivery_stats(orders, 'legacy-no-status')['networks'], [])

        blocked = Order.objects.create(
            package=self.package, recipient_phone='0243000102', customer_price='5.00',
            status=Order.Status.PROCESSING, payment_status=Transaction.Status.COMPLETED,
            provider=self.provider, provider_response={'data': {'order_id': 'unavailable-id'}},
        )
        delivered_at = self.placed_at + timedelta(minutes=2)
        fetch.side_effect = [self.reply(http_status=404), self.reply('delivered', updated_at=delivered_at.isoformat())]
        for _ in range(2):
            call_command('sync_data_order_statuses', '--limit', '1', stdout=StringIO())

        self.assertEqual([call.kwargs['params']['reference'] for call in fetch.call_args_list], ['unavailable-id', 'dataplug-order-id'])
        post.assert_not_called()
        blocked.refresh_from_db()
        self.assertEqual(blocked.status, Order.Status.PROCESSING)
        self.assert_payment_paid()
        self.assertEqual(self.order.delivered_at, delivered_at)
        self.assertEqual(get_delivery_stats(orders, 'legacy-synced')['networks'][0]['average_seconds'], 120)

    @patch('data.services.requests.post')
    @patch('data.services.requests.get')
    def test_sync_reserves_capacity_for_old_orders_and_only_credits_missing_sellers(self, fetch, post):
        sub_agent = self.create_sub_agent()
        placed_at = timezone.now() - timedelta(days=7)
        self.mark_submitted(placed_at=placed_at, sub_agent=sub_agent, sub_agent_profit='0.50')
        Wallet.objects.update_or_create(user=self.agent, defaults={'balance': Decimal('1.00')})
        Transaction.objects.create(
            user=self.agent, amount='1.00', transaction_type=Transaction.TransactionType.COMMISSION,
            source=Transaction.Source.DATASELLING, status=Transaction.Status.COMPLETED,
            metadata={'order_id': str(self.order.pk)},
        )
        recent_time = timezone.now() - timedelta(minutes=2)
        for seconds, reference in enumerate(('recent-first', 'recent-second')):
            recent_order = Order.objects.create(
                package=self.package, customer_price='5.00', status=Order.Status.PROCESSING,
                payment_status=Transaction.Status.COMPLETED, provider=self.provider,
                provider_response={'data': {'order_id': reference}},
            )
            Order.objects.filter(pk=recent_order.pk).update(created_at=recent_time + timedelta(seconds=seconds))
        delivered_at = placed_at + timedelta(minutes=1)

        def track(_url, *, params, **_kwargs):
            reference = params['reference']
            if reference == 'dataplug-order-id':
                return self.reply('delivered', updated_at=delivered_at.isoformat(), payment_status='refunded')
            return self.reply('waiting', reference=reference)

        fetch.side_effect = track
        self.run_sync('--limit', '2')

        self.assertCountEqual([entry.kwargs['params']['reference'] for entry in fetch.call_args_list], [
            'recent-second', 'dataplug-order-id',
        ])
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.COMPLETED)
        self.assertEqual(self.order.delivered_at, delivered_at)
        self.assertEqual(Wallet.objects.get(user=self.agent).balance, Decimal('1.00'))
        self.assertEqual(Wallet.objects.get(user=sub_agent).balance, Decimal('0.50'))
        self.assertEqual(Transaction.objects.filter(transaction_type=Transaction.TransactionType.COMMISSION).count(), 2)
        self.run_sync('--limit', '2')
        self.assertEqual(fetch.call_args.kwargs['params']['reference'], 'recent-first')
        self.assertEqual(Transaction.objects.filter(transaction_type=Transaction.TransactionType.COMMISSION).count(), 2)
        post.assert_not_called()

    @patch('data.services.requests.get')
    def test_sync_repairs_local_processing_despite_a_saved_final_status(self, fetch):
        delivered_at = self.placed_at + timedelta(minutes=2)
        self.mark_submitted(delivery_details={'provider_state': {
            'status': 'delivered', 'updated_at': (delivered_at + timedelta(seconds=30)).isoformat(),
        }})
        self.assertEqual(self.order.status, Order.Status.PROCESSING)
        fetch.return_value = self.reply('delivered', updated_at=delivered_at.isoformat())

        self.run_sync()

        fetch.assert_called_once()
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.COMPLETED)
        self.assertEqual(self.order.delivered_at, delivered_at)
        orders = Order.objects.filter(pk=self.order.pk)
        self.assertEqual(get_delivery_stats(orders, 'repaired-final')['networks'][0]['average_seconds'], 120)

    @patch('data.services.requests.get')
    def test_sync_retries_wallet_writes_without_rechecking_delivery(self, fetch):
        sub_agent = self.create_sub_agent()
        self.mark_submitted(sub_agent=sub_agent, sub_agent_profit='0.50')
        delivered_at = self.placed_at + timedelta(minutes=2)
        fetch.return_value = self.reply('delivered', updated_at=delivered_at.isoformat())
        deposit = Wallet.deposit

        def fail_sub_agent(wallet, amount):
            if wallet.user_id == sub_agent.pk:
                raise IntegrityError('Test wallet write failed')
            return deposit(wallet, amount)

        with patch.object(Wallet, 'deposit', autospec=True, side_effect=fail_sub_agent), self.assertLogs('data.services', 'ERROR'):
            self.run_sync()

        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.COMPLETED)
        self.assertEqual(self.order.delivered_at, delivered_at)
        self.assertNotIn('commissions_settled_at', saved_provider_state(self.order))
        self.assertFalse(Transaction.objects.filter(transaction_type=Transaction.TransactionType.COMMISSION).exists())
        self.assertFalse(Wallet.objects.filter(user__in=[self.agent, sub_agent], balance__gt=0).exists())

        with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(minutes=1)):
            self.run_sync()
            self.run_sync()

        fetch.assert_called_once()
        self.order.refresh_from_db()
        self.assertIn('commissions_settled_at', saved_provider_state(self.order))
        self.assertEqual(Wallet.objects.get(user=self.agent).balance, Decimal('1.00'))
        self.assertEqual(Wallet.objects.get(user=sub_agent).balance, Decimal('0.50'))
        self.assertEqual(Transaction.objects.filter(transaction_type=Transaction.TransactionType.COMMISSION).count(), 2)

    @patch('data.services.requests.get')
    def test_watch_checks_again_without_user_requests(self, fetch):
        self.mark_submitted()
        now = timezone.now()
        delivered_at = self.placed_at + timedelta(minutes=1)
        fetch.side_effect = [self.reply('waiting'), self.reply('delivered', updated_at=delivered_at.isoformat())]

        with patch('django.utils.timezone.now', return_value=now) as clock:
            def advance(seconds):
                if fetch.call_count == 2:
                    raise KeyboardInterrupt
                clock.return_value = now + timedelta(seconds=seconds)

            with patch.object(status_sync, 'sleep', side_effect=advance), patch.object(status_sync, 'close_old_connections'):
                with self.assertRaises(KeyboardInterrupt):
                    self.run_sync('--watch')

        self.assertEqual(fetch.call_count, 2)
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.COMPLETED)
        self.assertEqual(self.order.delivered_at, delivered_at)

    @patch('data.services.requests.get')
    def test_informational_provider_reference_cannot_confirm_order(self, fetch):
        self.mark_submitted(provider_response={'data': {'provider_reference': 'informational-only'}})
        self.run_sync()
        fetch.assert_not_called()
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.PROCESSING)
        self.assertFalse(Transaction.objects.filter(transaction_type=Transaction.TransactionType.COMMISSION).exists())

    @patch('data.services.requests.get')
    def test_completed_order_timing_repair_excludes_time_waiting_for_payment(self, fetch):
        delivered_at = self.placed_at + timedelta(minutes=1)
        self.mark_submitted(
            placed_at=self.placed_at - timedelta(minutes=45),
            status=Order.Status.COMPLETED,
            delivered_at=delivered_at,
            delivery_details={'provider_state': {
                'status': 'delivered',
                'confirmed_reference': 'dataplug-order-id',
                'commissions_settled_at': delivered_at.isoformat(),
                'updated_at': delivered_at.isoformat(),
            }},
        )
        fetch.return_value = self.reply(
            'delivered', created_at=self.placed_at.isoformat(), updated_at=delivered_at.isoformat(),
        )

        self.run_sync()
        self.run_sync()

        fetch.assert_called_once()
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.COMPLETED)
        stats = get_delivery_stats(Order.objects.filter(pk=self.order.pk), 'repaired-delivery-timing')
        express = stats['networks'][0]
        self.assertEqual((express['network'], express['average_seconds']), ('mtn_express', 60))
        self.assertEqual(express['latest_delivery']['placed_at'], self.placed_at)
        self.assertEqual(express['latest_delivery']['delivered_at'], delivered_at)
        self.assertFalse(Transaction.objects.filter(transaction_type=Transaction.TransactionType.COMMISSION).exists())

    @patch('data.services.requests.get')
    def test_missing_delivery_time_does_not_create_a_timing_sample(self, fetch):
        self.mark_submitted()
        fetch.return_value = self.reply('delivered')
        self.run_sync()
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.COMPLETED)
        self.assertIsNone(self.order.delivered_at)
        self.assertEqual(Wallet.objects.get(user=self.agent).balance, Decimal('1.00'))
        orders = Order.objects.filter(pk=self.order.pk)
        self.assertEqual(get_delivery_stats(orders, 'unknown-delivery-time')['networks'], [])

    def test_order_edits_cannot_forge_provider_confirmation_or_profit(self):
        self.mark_submitted()
        serializer = OrderSerializer(self.order, data={
            'status': Order.Status.COMPLETED,
            'agent_profit': '500.00',
            'payment_status': Transaction.Status.FAILED,
            'delivery_details': {'provider_state': {'status': 'delivered', 'confirmed_reference': 'dataplug-order-id'}},
            'metadata': {'note': 'Customer contacted support'},
        }, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.PROCESSING)
        self.assertEqual(self.order.agent_profit, Decimal('1.00'))
        self.assertEqual(self.order.delivery_details, {})
        self.assertEqual(self.order.metadata, {'note': 'Customer contacted support'})

    @patch('data.views.PaystackAPI')
    def test_failed_paystack_verification_cannot_reverse_a_paid_order(self, paystack):
        self.accept_order()
        self.payment.metadata = {'order_id': str(self.order.pk), 'paystack_reference': 'DATA-test'}
        self.payment.save(update_fields=['metadata'])
        paystack.return_value.verify_webhook.return_value = True
        paystack.return_value.verify_transaction.return_value = {'status': True, 'data': {'status': 'failed'}}

        response = self.client.post(
            reverse('paystack_webhook'), {'event': 'charge.success', 'data': {'reference': 'DATA-test'}},
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        paystack.return_value.verify_transaction.assert_called_once_with('DATA-test')
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.PROCESSING)

    @patch('data.services.requests.post')
    @patch('data.views.PaystackAPI')
    def test_verified_paystack_webhook_submits_once_without_marking_delivery_complete(self, paystack, post):
        self.payment.status = Transaction.Status.PENDING
        self.payment.metadata = {'order_id': str(self.order.pk), 'paystack_reference': 'DATA-test'}
        self.payment.save(update_fields=['status', 'metadata'])
        paystack.return_value.verify_webhook.return_value = True
        paystack.return_value.verify_transaction.return_value = {
            'status': True, 'data': {'status': 'success', 'amount': 500, 'currency': 'GHS'},
        }
        post.return_value = self.reply()
        event = {'event': 'charge.success', 'data': {'reference': 'DATA-test'}}

        for _ in range(2):
            response = self.client.post(reverse('paystack_webhook'), event, content_type='application/json')
            self.assertEqual(response.json()['message'], 'Payment processed successfully')
        post.assert_called_once()
        self.assert_payment_paid()
        self.assertEqual(self.order.status, Order.Status.PROCESSING)
        self.assertIsNone(self.order.delivered_at)

    @patch('data.services.requests.post')
    @patch('data.views.PaystackAPI')
    def test_paystack_failure_is_only_a_payment_failure(self, paystack, post):
        self.payment.status = Transaction.Status.PENDING
        self.payment.metadata = {'order_id': str(self.order.pk), 'paystack_reference': 'DATA-test'}
        self.payment.save(update_fields=['status', 'metadata'])
        paystack.return_value.verify_webhook.return_value = True
        paystack.return_value.verify_transaction.side_effect = [
            {'status': False, 'message': 'Temporarily unavailable'},
            {'status': True, 'data': {'status': 'failed'}},
        ]
        event = {'event': 'charge.success', 'data': {'reference': 'DATA-test'}}
        for expected_payment in (Transaction.Status.PENDING, Transaction.Status.FAILED):
            response = self.client.post(reverse('paystack_webhook'), event, content_type='application/json')
            self.assertEqual(response.status_code, 200)
            self.order.refresh_from_db()
            self.payment.refresh_from_db()
            self.assertEqual(self.order.payment_status, expected_payment)
            self.assertEqual(self.payment.status, expected_payment)
            self.assertEqual(self.order.status, Order.Status.PENDING)
        post.assert_not_called()
