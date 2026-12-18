from datetime import datetime, timedelta, timezone as datetime_timezone
from unittest.mock import patch

from django.core.cache import cache
from django.urls import reverse
from rest_framework.test import APITestCase

from account.models import AgentProfile, Transaction, User

from .models import DataPackage, Order


class DeliveryStatsTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.now = datetime(2026, 12, 2, 14, tzinfo=datetime_timezone.utc)
        clock = patch('data.delivery_stats.timezone.now', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.packages = {
            network: DataPackage.objects.create(
                network=label, size_gb='1.00', base_price_customer='5.00', base_price_agent='4.00',
            )
            for network, label in [('mtn', 'MTN'), ('mtn_express', 'MTN Express'), ('telecel', 'Telecel')]
        }
        self.url = reverse('delivery_stats')

    def _record_order(self, network='mtn', *, seconds=60, age=1, **overrides):
        delivered = self.now - timedelta(minutes=age)
        fields = {
            'package': self.packages[network],
            'customer_price': '5.00',
            'recipient_phone': '0540000000',
            'payment_status': Transaction.Status.COMPLETED,
            'status': Order.Status.COMPLETED,
            'delivered_at': delivered,
            **overrides,
        }
        order = Order.objects.create(**fields)
        Order.objects.filter(pk=order.pk).update(created_at=delivered - timedelta(seconds=seconds))
        return order

    def _create_store(self, name, phone_number, parent=None):
        user = User.objects.create_user(
            username=name, phone_number=phone_number, email=f'{name}@example.com',
            role=User.Role.SUB_AGENT if parent else User.Role.AGENT,
        )
        profile = AgentProfile.objects.create(user=user, store_url=name, shop_name=name, parent_agent=parent)
        return user, profile

    def test_uses_local_completed_orders_without_a_provider_feed(self):
        order = self._record_order(seconds=60, age=5)
        self._record_order('mtn_express', seconds=120)
        self._record_order('telecel', seconds=1500)

        with patch('requests.get') as provider_get:
            response = self.client.get(self.url)
        provider_get.assert_not_called()
        self.assertEqual(response.status_code, 200)
        data = response.data['data']
        self.assertIsNone(data['overall']['average_seconds'])
        self.assertEqual(
            [(item['network'], item['average_seconds']) for item in data['networks']],
            [('mtn', 60), ('mtn_express', 120), ('telecel', 1500)],
        )
        self.assertEqual(data['networks'][0]['latest_delivery'], {
            'network': 'mtn',
            'placed_at': self.now - timedelta(minutes=6),
            'delivered_at': self.now - timedelta(minutes=5),
            'duration_seconds': 60,
        })
        self.assertIn('private', response['Cache-Control'])
        self.assertIn('X-Subdomain', response['Vary'])
        self.assertNotIn(str(order.id).encode(), response.content)
        self.assertNotIn(b'0540000000', response.content)

    def test_averages_the_last_five_by_completion_per_network(self):
        self._record_order(seconds=30, age=6)
        for age in range(1, 6):
            self._record_order(seconds=600, age=age)
        self._record_order('mtn_express', seconds=300, age=2)
        self._record_order('mtn_express', seconds=900, age=1)

        mtn, express = self.client.get(self.url).data['data']['networks']
        self.assertEqual((mtn['sample_size'], mtn['average_seconds'], mtn['speed']), (5, 600, 'fast'))
        self.assertEqual((express['sample_size'], express['average_seconds']), (2, 600))
        self.assertEqual(express['latest_delivery']['duration_seconds'], 900)

    def test_omits_slow_samples_without_hiding_a_recent_fast_delivery(self):
        self._record_order(seconds=1800.000001)
        self._record_order('mtn_express', seconds=1800, age=2)
        self._record_order('mtn_express', seconds=3600, age=1)

        networks = self.client.get(self.url).data['data']['networks']
        self.assertEqual([item['network'] for item in networks], ['mtn_express'])
        self.assertEqual(networks[0]['average_seconds'], 1800)
        self.assertEqual(networks[0]['sample_size'], 1)
        self.assertEqual(networks[0]['latest_delivery']['delivered_at'], self.now - timedelta(minutes=2))

    def test_excludes_incomplete_unpaid_refunded_and_invalid_deliveries(self):
        self._record_order(status=Order.Status.PROCESSING)
        self._record_order(status=Order.Status.DELIVERED)
        self._record_order(payment_status=Transaction.Status.PENDING)
        self._record_order(refunded_at=self.now)
        self._record_order(delivered_at=None)
        self._record_order(seconds=-60)
        self._record_order(age=-1)
        self._record_order(age=24 * 60 + 1)

        self.assertEqual(self.client.get(self.url).data['data']['networks'], [])

    def test_summaries_and_caches_are_isolated_by_storefront(self):
        agent, profile = self._create_store('stats-agent', '0243000101')
        sub_agent, _profile = self._create_store('stats-sub-agent', '0243000102', profile)
        self._record_order(seconds=60)
        self._record_order(seconds=120, agent=agent)
        self._record_order(seconds=180, agent=agent, sub_agent=sub_agent)

        for storefront, expected in [('stats-agent', 120), ('stats-sub-agent', 180)]:
            response = self.client.get(self.url, HTTP_X_SUBDOMAIN=storefront)
            self.assertEqual(response.data['data']['networks'][0]['average_seconds'], expected)

        self.client.force_authenticate(user=agent)
        response = self.client.get(self.url)
        self.assertEqual(response.data['data']['networks'][0]['average_seconds'], 60)
