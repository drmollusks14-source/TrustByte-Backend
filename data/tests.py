from decimal import Decimal
from datetime import timedelta
from unittest.mock import Mock, patch

from django.db import DatabaseError
from django.db.backends.postgresql.base import DatabaseWrapper
from django.test import TestCase
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIRequestFactory, APITestCase

from account.models import AgentProfile, Transaction, User
from data.models import DataPackage, DataServiceProvider, Order, PackagePricing
from data.provider_status import DATAPLUG_PURCHASE_URL, DATAPLUG_TRACK_URL
from data.views import (
    _lock_guest_orders,
    package_detail_view,
    package_list_create_view,
)


class DataOrderReportingTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='report-admin',
            email='report-admin@example.com',
            phone_number='0241000001',
            password='pass',
            role=User.Role.ADMIN,
        )
        self.agent = User.objects.create_user(
            username='report-agent',
            email='report-agent@example.com',
            phone_number='0241000002',
            password='pass',
            role=User.Role.AGENT,
        )
        self.agent_profile = AgentProfile.objects.create(
            user=self.agent,
            shop_name='Report Agent',
            store_url='report-agent',
        )
        self.sub_agent = User.objects.create_user(
            username='report-sub-agent',
            email='report-sub-agent@example.com',
            phone_number='0241000003',
            password='pass',
            role=User.Role.SUB_AGENT,
        )
        AgentProfile.objects.create(
            user=self.sub_agent,
            shop_name='Report Sub Agent',
            store_url='report-sub-agent',
            parent_agent=self.agent_profile,
        )
        self.other_agent = User.objects.create_user(
            username='other-report-agent',
            email='other-report-agent@example.com',
            phone_number='0241000004',
            password='pass',
            role=User.Role.AGENT,
        )
        AgentProfile.objects.create(
            user=self.other_agent,
            shop_name='Other Report Agent',
            store_url='other-report-agent',
        )
        self.customer = User.objects.create_user(
            username='report-customer',
            email='report-customer@example.com',
            phone_number='0241000005',
            password='pass',
            role=User.Role.CUSTOMER,
        )
        self.mtn = DataPackage.objects.create(
            network='MTN',
            size_gb=Decimal('1.00'),
            base_price_customer=Decimal('60.00'),
            base_price_agent=Decimal('50.00'),
            created_by=self.admin,
        )
        self.telecel = DataPackage.objects.create(
            network='Telecel',
            size_gb=Decimal('2.00'),
            base_price_customer=Decimal('70.00'),
            base_price_agent=Decimal('50.00'),
            created_by=self.admin,
        )
        Order.objects.create(
            customer=self.customer,
            package=self.mtn,
            agent=self.agent,
            customer_price=Decimal('60.00'),
            agent_base_price=Decimal('50.00'),
            agent_profit=Decimal('10.00'),
            status=Order.Status.COMPLETED,
        )
        Order.objects.create(
            customer=self.customer,
            package=self.telecel,
            agent=self.agent,
            sub_agent=self.sub_agent,
            customer_price=Decimal('70.00'),
            agent_base_price=Decimal('50.00'),
            sub_agent_base_price=Decimal('55.00'),
            agent_profit=Decimal('5.00'),
            sub_agent_profit=Decimal('15.00'),
            status=Order.Status.COMPLETED,
        )
        Order.objects.create(
            customer=self.customer,
            package=self.mtn,
            agent=self.agent,
            sub_agent=self.sub_agent,
            customer_price=Decimal('65.00'),
            agent_base_price=Decimal('50.00'),
            sub_agent_base_price=Decimal('55.00'),
            agent_profit=Decimal('5.00'),
            sub_agent_profit=Decimal('10.00'),
            status=Order.Status.PENDING,
        )
        Order.objects.create(
            customer=self.customer,
            package=self.mtn,
            agent=self.other_agent,
            customer_price=Decimal('80.00'),
            agent_base_price=Decimal('50.00'),
            agent_profit=Decimal('30.00'),
            status=Order.Status.COMPLETED,
        )

    def summary(self, user, query=''):
        self.client.force_authenticate(user=user)
        suffix = f'?{query}' if query else ''
        return self.client.get(f'/data/orders/summary/{suffix}')

    def test_admin_summary_reports_revenue_but_not_a_fabricated_profit(self):
        response = self.summary(self.admin)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['data']['total_orders'], 4)
        self.assertEqual(response.data['data']['total_revenue'], '210')
        self.assertFalse(response.data['data']['profit_available'])
        self.assertIsNone(response.data['data']['total_profit'])

    def test_agent_and_sub_agent_profit_use_their_own_completed_order_margins(self):
        agent_response = self.summary(self.agent)
        sub_agent_response = self.summary(self.sub_agent)

        self.assertEqual(agent_response.data['data']['total_orders'], 3)
        self.assertEqual(agent_response.data['data']['total_revenue'], '130')
        self.assertEqual(agent_response.data['data']['total_profit'], '15')
        self.assertEqual(agent_response.data['data']['pending_orders'], 1)
        self.assertEqual(agent_response.data['data']['completed_orders'], 2)

        self.assertEqual(sub_agent_response.data['data']['total_orders'], 2)
        self.assertEqual(sub_agent_response.data['data']['total_revenue'], '70')
        self.assertEqual(sub_agent_response.data['data']['total_profit'], '15')
        self.assertTrue(sub_agent_response.data['data']['profit_available'])

    def test_list_and_summary_share_network_status_and_sub_agent_filters(self):
        self.client.force_authenticate(user=self.agent)
        list_response = self.client.get('/data/orders/?network=MTN&page_size=10')
        completed_list_response = self.client.get(
            '/data/orders/?status=COMPLETED&page_size=10'
        )
        summary_response = self.summary(self.agent, 'network=MTN')
        pending_response = self.summary(self.agent, 'status=PENDING')
        sub_agent_response = self.summary(
            self.agent,
            f'sub_agent={self.sub_agent.id}',
        )

        self.assertEqual(list_response.data['count'], 2)
        self.assertEqual(completed_list_response.data['count'], 2)
        self.assertEqual(
            completed_list_response.data['status_breakdown']['COMPLETED']['count'],
            2,
        )
        self.assertEqual(
            completed_list_response.data['status_breakdown']['PENDING']['count'],
            1,
        )
        self.assertEqual(completed_list_response.data['weekly']['total_orders'], 3)
        self.assertEqual(summary_response.data['data']['total_orders'], 2)
        self.assertEqual(summary_response.data['data']['total_revenue'], '60')
        self.assertEqual(summary_response.data['data']['total_profit'], '10')
        self.assertEqual(pending_response.data['data']['total_orders'], 1)
        self.assertEqual(pending_response.data['data']['total_revenue'], '0')
        self.assertEqual(pending_response.data['data']['total_profit'], '0')
        self.assertEqual(sub_agent_response.data['data']['total_orders'], 2)
        self.assertEqual(sub_agent_response.data['data']['total_profit'], '5')

    def test_compact_order_list_can_skip_duplicate_dashboard_aggregates(self):
        self.client.force_authenticate(user=self.agent)

        response = self.client.get(
            '/data/orders/?page_size=2&include_overview=false'
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data['data']), 2)
        self.assertNotIn('weekly', response.data)
        self.assertNotIn('status_breakdown', response.data)


class RecentOrderTrackingTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_user(
            username='tracking-admin',
            email='tracking-admin@example.com',
            phone_number='0243000001',
            password='pass',
            role=User.Role.ADMIN,
        )
        self.agent = User.objects.create_user(
            username='tracking-agent',
            email='tracking-agent@example.com',
            phone_number='0243000002',
            password='pass',
            role=User.Role.AGENT,
        )
        self.agent_profile = AgentProfile.objects.create(
            user=self.agent,
            shop_name='Tracking Agent',
            store_url='tracking-agent',
        )
        self.sub_agent = User.objects.create_user(
            username='tracking-sub-agent',
            email='tracking-sub-agent@example.com',
            phone_number='0243000004',
            password='pass',
            role=User.Role.SUB_AGENT,
        )
        AgentProfile.objects.create(
            user=self.sub_agent,
            shop_name='Tracking Sub Agent',
            store_url='tracking-sub-agent',
            parent_agent=self.agent_profile,
        )
        self.customer = User.objects.create_user(
            username='tracking-customer',
            email='tracking-customer@example.com',
            phone_number='0243000003',
            password='pass',
            role=User.Role.CUSTOMER,
        )
        self.package = DataPackage.objects.create(
            network='MTN',
            size_gb=Decimal('2.00'),
            base_price_customer=Decimal('12.00'),
            base_price_agent=Decimal('10.00'),
            created_by=self.admin,
        )

    def create_order(self, **overrides):
        values = {
            'customer': self.customer,
            'package': self.package,
            'recipient_name': 'Recipient',
            'recipient_phone': '0244123456',
            'customer_price': Decimal('12.00'),
            'payment_status': Transaction.Status.COMPLETED,
            'status': Order.Status.PROCESSING,
        }
        values.update(overrides)
        return Order.objects.create(**values)

    def track(self, phone='0244123456', **headers):
        return self.client.post(
            '/data/orders/track-recent/',
            {'recipient_phone': phone},
            format='json',
            **headers,
        )

    @patch('data.services.requests.get')
    def test_refreshes_every_trackable_order_including_legacy_false_completion(self, fetch):
        provider = DataServiceProvider.objects.create(
            name='Tracking DataPlug', api_url=DATAPLUG_PURCHASE_URL, api_key='test-key',
        )
        older_order = self.create_order(
            provider=provider, status=Order.Status.COMPLETED, delivered_at=timezone.now(),
            provider_response={'data': {'order_id': 'provider-older', 'status': 'processing'}},
        )
        order = self.create_order(
            provider=provider, provider_response={'data': {'order_id': 'provider-newer', 'status': 'processing'}},
        )
        Order.objects.filter(pk=older_order.pk).update(created_at=order.created_at - timedelta(minutes=5))

        def provider_response(url, *, params, **kwargs):
            self.assertEqual(url, DATAPLUG_TRACK_URL)
            reference = params['reference']
            return Mock(status_code=200, **{'json.return_value': {'success': True, 'data': {
                'order_id': reference,
                'status': 'delivered' if reference == 'provider-newer' else 'waiting',
                'payment_status': 'paid',
                'updated_at': timezone.now().isoformat(),
            }}})

        fetch.side_effect = provider_response

        response = self.track(phone='+233244123456')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['data']['status'], Order.Status.COMPLETED)
        self.assertEqual(response.data['data']['status_display'], 'Delivered')
        self.assertEqual(response.data['tracking']['source'], 'provider')
        self.assertTrue(response.data['tracking']['provider_called'])
        self.assertTrue(response.data['tracking']['status_changed'])
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(response.data['orders'][1]['data']['reference'], str(older_order.id)[:8].upper())
        self.assertEqual(response.data['orders'][1]['data']['status'], Order.Status.WAITING)
        self.assertEqual(response.data['orders'][1]['data']['payment_status_display'], 'Paid')
        self.assertEqual(response.data['orders'][1]['tracking']['source'], 'provider')
        self.assertIsNone(response.data['orders'][1]['data']['delivered_at'])
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.COMPLETED)

    @patch('data.views.track_order_status')
    def test_terminal_order_uses_database_without_provider_call(self, track_status):
        order = self.create_order(status=Order.Status.COMPLETED)

        response = self.track()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['data']['reference'], str(order.id)[:8].upper())
        self.assertEqual(response.data['tracking']['source'], 'database')
        self.assertFalse(response.data['tracking']['provider_called'])
        self.assertNotIn('customer_price', response.data['data'])
        self.assertNotIn('provider_reference', response.data['data'])
        track_status.assert_not_called()

    @patch('data.views.track_order_status')
    def test_unpaid_order_uses_saved_status_without_provider_call(self, track_status):
        self.create_order(
            payment_status=Transaction.Status.PENDING,
            status=Order.Status.PENDING,
        )

        response = self.track()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['data']['status'], Order.Status.PENDING)
        self.assertEqual(response.data['tracking']['source'], 'database')
        self.assertEqual(
            response.data['tracking']['reason'],
            'PAYMENT_NOT_COMPLETED',
        )
        track_status.assert_not_called()

    @patch('data.views.refresh_order_statuses')
    def test_provider_failure_falls_back_to_saved_database_status(self, refresh_statuses):
        provider = DataServiceProvider.objects.create(
            name='Unavailable DataPlug', api_url=DATAPLUG_PURCHASE_URL, api_key='test-key',
        )
        order = self.create_order(
            status=Order.Status.COMPLETED, provider=provider,
            provider_response={'data': {'order_id': 'provider-order', 'status': 'processing'}},
        )
        refresh_statuses.return_value = {order.pk: (False, None, None, 'Provider temporarily unavailable')}

        response = self.track()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['data']['status'], Order.Status.PROCESSING)
        self.assertEqual(response.data['tracking']['source'], 'database')
        self.assertTrue(response.data['tracking']['live_refresh_failed'])
        self.assertNotIn('Provider temporarily unavailable', str(response.data))

    def test_returns_only_five_newest_matching_orders_without_an_age_cutoff(self):
        newest = timezone.now() - timedelta(days=1)
        orders = []
        for age in reversed(range(7)):
            order = self.create_order(status=Order.Status.COMPLETED)
            Order.objects.filter(pk=order.pk).update(created_at=newest - timedelta(days=age))
            orders.append(order)
        self.create_order(recipient_phone='0550001234', status=Order.Status.COMPLETED)

        response = self.track()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        entries = response.data['orders']
        self.assertEqual(
            [entry['data']['reference'] for entry in entries],
            [str(order.id)[:8].upper() for order in list(reversed(orders))[:5]],
        )
        self.assertEqual(entries[0]['data'], response.data['data'])
        self.assertEqual(entries[0]['data']['created_at'], newest)
        self.assertTrue(all(entry['data']['recipient_phone'] == '024****456' for entry in entries))
        self.assertTrue(all(entry['data']['status'] == Order.Status.COMPLETED for entry in entries))
        self.assertIn('no-store', response['Cache-Control'])

    def test_missing_orders_return_not_found(self):
        self.assertEqual(self.track().status_code, status.HTTP_404_NOT_FOUND)

    def test_refunded_order_is_not_reported_as_delivered(self):
        self.create_order(status=Order.Status.COMPLETED, refunded_at=timezone.now())

        response = self.track()

        self.assertEqual(response.data['orders'][0]['data']['status'], 'REFUNDED')
        self.assertFalse(response.data['orders'][0]['tracking']['provider_called'])

    def test_tracking_is_scoped_to_the_current_storefront(self):
        main_order = self.create_order(status=Order.Status.COMPLETED)
        agent_order = self.create_order(
            agent=self.agent,
            status=Order.Status.FAILED,
        )
        sub_agent_order = self.create_order(
            agent=self.agent,
            sub_agent=self.sub_agent,
            status=Order.Status.DELIVERED,
        )

        main_response = self.track()
        agent_response = self.track(HTTP_X_SUBDOMAIN='tracking-agent')
        sub_agent_response = self.track(
            HTTP_X_SUBDOMAIN='tracking-sub-agent'
        )
        for response in (main_response, agent_response, sub_agent_response):
            self.assertEqual(len(response.data['orders']), 1)

        self.assertEqual(
            main_response.data['data']['reference'],
            str(main_order.id)[:8].upper(),
        )
        self.assertEqual(
            agent_response.data['data']['reference'],
            str(agent_order.id)[:8].upper(),
        )
        self.assertEqual(agent_response.data['data']['status'], Order.Status.FAILED)
        self.assertEqual(
            sub_agent_response.data['data']['reference'],
            str(sub_agent_order.id)[:8].upper(),
        )
        self.assertEqual(
            sub_agent_response.data['data']['status'],
            Order.Status.DELIVERED,
        )

    def test_invalid_phone_number_is_rejected(self):
        response = self.track(phone='1234')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('recipient_phone', response.data['errors'])

    def test_agent_cannot_use_order_list_tracker_for_a_main_site_order(self):
        main_order = self.create_order(status=Order.Status.COMPLETED)
        self.client.force_authenticate(user=self.agent)

        response = self.client.get(f'/data/orders/{main_order.id}/track/')

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_agent_can_still_track_an_order_owned_by_their_store(self):
        agent_order = self.create_order(
            agent=self.agent,
            status=Order.Status.COMPLETED,
        )
        self.client.force_authenticate(user=self.agent)

        response = self.client.get(f'/data/orders/{agent_order.id}/track/')

        self.assertEqual(response.status_code, status.HTTP_200_OK)


class DataPackageCatalogPricingTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='data-admin',
            email='data-admin@example.com',
            phone_number='0240000001',
            password='pass',
            role=User.Role.ADMIN,
        )
        self.agent = User.objects.create_user(
            username='data-agent',
            email='data-agent@example.com',
            phone_number='0240000002',
            password='pass',
            role=User.Role.AGENT,
        )
        self.agent_profile = AgentProfile.objects.create(
            user=self.agent,
            shop_name='Data Agent Store',
            store_url='data-agent-store',
        )
        self.sub_agent = User.objects.create_user(
            username='data-sub-agent',
            email='data-sub-agent@example.com',
            phone_number='0240000003',
            password='pass',
            role=User.Role.SUB_AGENT,
        )
        self.sub_agent_profile = AgentProfile.objects.create(
            user=self.sub_agent,
            shop_name='Data Sub Agent Store',
            store_url='data-sub-agent-store',
            parent_agent=self.agent_profile,
        )
        self.unrelated_agent = User.objects.create_user(
            username='unrelated-data-agent',
            email='unrelated-data-agent@example.com',
            phone_number='0240000004',
            password='pass',
            role=User.Role.AGENT,
        )
        AgentProfile.objects.create(
            user=self.unrelated_agent,
            shop_name='Unrelated Data Store',
            store_url='unrelated-data-store',
        )

        self.packages = [
            DataPackage.objects.create(
                network='MTN',
                size_gb=Decimal(index + 1),
                base_price_customer=Decimal('60.00'),
                base_price_agent=Decimal('50.00'),
                created_by=self.admin,
            )
            for index in range(3)
        ]

        fully_overridden = self.packages[0]
        PackagePricing.objects.create(
            package=fully_overridden,
            user=self.agent,
            set_by=self.admin,
            price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM,
            price=Decimal('40.00'),
        )
        PackagePricing.objects.create(
            package=fully_overridden,
            user=self.agent,
            set_by=self.agent,
            price_type=PackagePricing.PriceType.AGENT_SUB_BASE_PRICE,
            price=Decimal('45.00'),
        )
        PackagePricing.objects.create(
            package=fully_overridden,
            user=self.sub_agent,
            set_by=self.agent,
            price_type=PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE,
            price=Decimal('47.00'),
        )
        PackagePricing.objects.create(
            package=fully_overridden,
            user=self.sub_agent,
            set_by=self.sub_agent,
            price_type=PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE,
            price=Decimal('55.00'),
        )

        parent_admin_only = self.packages[1]
        PackagePricing.objects.create(
            package=parent_admin_only,
            user=self.agent,
            set_by=self.admin,
            price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM,
            price=Decimal('41.00'),
        )
        PackagePricing.objects.create(
            package=parent_admin_only,
            user=self.unrelated_agent,
            set_by=self.admin,
            price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM,
            price=Decimal('5.00'),
        )

    def storefront_request(self):
        request = APIRequestFactory().get('/data/packages/')
        request.context_user = self.sub_agent
        request.context_type = User.Role.SUB_AGENT
        request.context_profile = self.sub_agent_profile
        request.context_subdomain = self.sub_agent_profile.store_url
        return request

    def test_sub_agent_catalog_batches_parent_and_own_pricing(self):
        with self.assertNumQueries(2):
            response = package_list_create_view(self.storefront_request())

        self.assertEqual(response.status_code, 200)
        rows = {str(row['id']): row for row in response.data['data']}

        fully_overridden = rows[str(self.packages[0].id)]
        self.assertEqual(fully_overridden['effective_price'], Decimal('55.00'))
        self.assertEqual(fully_overridden['price_source'], 'sub_agent_custom')

        parent_admin_only = rows[str(self.packages[1].id)]
        self.assertEqual(parent_admin_only['effective_price'], Decimal('41.00'))
        self.assertEqual(parent_admin_only['price_source'], 'admin_custom')

        global_base = rows[str(self.packages[2].id)]
        self.assertEqual(global_base['effective_price'], Decimal('50.00'))
        self.assertEqual(global_base['price_source'], 'base')

    def test_main_site_catalog_uses_customer_base_in_one_query(self):
        request = APIRequestFactory().get('/data/packages/')
        request.context_user = None
        request.context_type = None
        request.context_subdomain = None

        with self.assertNumQueries(1):
            response = package_list_create_view(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['count'], 3)
        self.assertEqual(
            {row['base_price_customer'] for row in response.data['data']},
            {'60.00'},
        )

    def test_anonymous_user_can_open_package_detail(self):
        request = APIRequestFactory().get(
            f'/data/packages/{self.packages[0].id}/',
        )
        request.context_user = None
        request.context_type = None
        request.context_profile = None

        with self.assertNumQueries(1):
            response = package_detail_view(request, self.packages[0].id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['id'], self.packages[0].id)

    def test_anonymous_package_detail_route_returns_success(self):
        response = self.client.get(
            f'/data/packages/{self.packages[0].id}/',
            HTTP_HOST='trustbyte.store',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data']['id'], str(self.packages[0].id))

    def test_sub_agent_package_detail_uses_scoped_hierarchy(self):
        request = APIRequestFactory().get(
            f'/data/packages/{self.packages[0].id}/',
        )
        request.context_user = self.sub_agent
        request.context_type = User.Role.SUB_AGENT
        request.context_profile = self.sub_agent_profile
        request.context_subdomain = self.sub_agent_profile.store_url

        with self.assertNumQueries(2):
            response = package_detail_view(request, self.packages[0].id)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['effective_price'], Decimal('55.00'))
        self.assertEqual(response.data['data']['price_source'], 'sub_agent_custom')

    def test_anonymous_user_cannot_update_package_detail(self):
        request = APIRequestFactory().patch(
            f'/data/packages/{self.packages[0].id}/',
            {'network': 'Changed'},
            format='json',
        )

        response = package_detail_view(request, self.packages[0].id)

        self.assertEqual(response.status_code, 401)


class PackagePricingMutationTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_user(
            username='pricing-admin',
            email='pricing-admin@example.com',
            phone_number='0230000001',
            password='pass',
            role=User.Role.ADMIN,
        )
        self.agent = User.objects.create_user(
            username='pricing-agent',
            email='pricing-agent@example.com',
            phone_number='0230000002',
            password='pass',
            role=User.Role.AGENT,
        )
        self.agent_profile = AgentProfile.objects.create(
            user=self.agent,
            shop_name='Pricing Agent Store',
            store_url='pricing-agent-store',
        )
        self.sub_agent = User.objects.create_user(
            username='pricing-sub-agent',
            email='pricing-sub-agent@example.com',
            phone_number='0230000003',
            password='pass',
            role=User.Role.SUB_AGENT,
        )
        self.sub_agent_profile = AgentProfile.objects.create(
            user=self.sub_agent,
            shop_name='Pricing Sub Agent Store',
            store_url='pricing-sub-agent-store',
            parent_agent=self.agent_profile,
        )
        self.other_agent = User.objects.create_user(
            username='other-pricing-agent',
            email='other-pricing-agent@example.com',
            phone_number='0230000004',
            password='pass',
            role=User.Role.AGENT,
        )
        AgentProfile.objects.create(
            user=self.other_agent,
            shop_name='Other Pricing Store',
            store_url='other-pricing-store',
        )
        self.package = DataPackage.objects.create(
            network='Telecel',
            size_gb=Decimal('4.00'),
            base_price_customer=Decimal('65.00'),
            base_price_agent=Decimal('50.00'),
            created_by=self.admin,
        )

    def test_create_returns_authoritative_state_and_disables_caching(self):
        self.client.force_authenticate(self.agent)
        response = self.client.post(
            '/data/pricing/create/',
            {
                'package': str(self.package.id),
                'user': str(self.agent.id),
                'price_type': PackagePricing.PriceType.AGENT_CUSTOMER_PRICE,
                'price': '63.00',
                'notes': 'Agent selling price',
            },
            format='json',
            HTTP_HOST='pricing-agent-store.trustbyte.store',
        )

        self.assertEqual(response.status_code, 201)
        saved = PackagePricing.objects.get(
            package=self.package,
            user=self.agent,
            price_type=PackagePricing.PriceType.AGENT_CUSTOMER_PRICE,
        )
        self.assertEqual(saved.price, Decimal('63.00'))
        self.assertEqual(response.data['data']['id'], str(saved.id))
        state = response.data['data']['effective_pricing']
        self.assertEqual(state['effective_price'], Decimal('63.00'))
        self.assertEqual(state['price_source'], 'agent_custom')
        self.assertEqual(state['agent_customer_pricing_id'], saved.id)
        self.assertIn('no-store', response['Cache-Control'])

    def test_parent_agent_can_update_only_their_sub_agent_custom_price(self):
        PackagePricing.objects.create(
            package=self.package,
            user=self.agent,
            set_by=self.agent,
            price_type=PackagePricing.PriceType.AGENT_SUB_BASE_PRICE,
            price=Decimal('54.00'),
        )
        custom = PackagePricing.objects.create(
            package=self.package,
            user=self.sub_agent,
            set_by=self.agent,
            price_type=PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE,
            price=Decimal('57.00'),
        )

        self.client.force_authenticate(self.agent)
        response = self.client.patch(
            f'/data/pricing/{custom.id}/',
            {'price': '58.00'},
            format='json',
            HTTP_HOST='pricing-agent-store.trustbyte.store',
        )
        self.assertEqual(response.status_code, 200)
        custom.refresh_from_db()
        self.assertEqual(custom.price, Decimal('58.00'))
        self.assertEqual(
            response.data['data']['effective_pricing']['agent_sub_custom_price'],
            Decimal('58.00'),
        )

        self.client.force_authenticate(self.other_agent)
        denied = self.client.patch(
            f'/data/pricing/{custom.id}/',
            {'price': '59.00'},
            format='json',
            HTTP_HOST='other-pricing-store.trustbyte.store',
        )
        self.assertEqual(denied.status_code, 403)
        custom.refresh_from_db()
        self.assertEqual(custom.price, Decimal('58.00'))

    def test_updates_cannot_drop_below_the_actual_inherited_cost(self):
        PackagePricing.objects.create(
            package=self.package,
            user=self.agent,
            set_by=self.admin,
            price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM,
            price=Decimal('56.00'),
        )
        customer_price = PackagePricing.objects.create(
            package=self.package,
            user=self.agent,
            set_by=self.agent,
            price_type=PackagePricing.PriceType.AGENT_CUSTOMER_PRICE,
            price=Decimal('60.00'),
        )
        sub_agent_price = PackagePricing.objects.create(
            package=self.package,
            user=self.sub_agent,
            set_by=self.sub_agent,
            price_type=PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE,
            price=Decimal('60.00'),
        )

        self.client.force_authenticate(self.agent)
        agent_response = self.client.patch(
            f'/data/pricing/{customer_price.id}/',
            {'price': '55.00'},
            format='json',
            HTTP_HOST='pricing-agent-store.trustbyte.store',
        )
        self.assertEqual(agent_response.status_code, 400)

        self.client.force_authenticate(self.sub_agent)
        sub_response = self.client.patch(
            f'/data/pricing/{sub_agent_price.id}/',
            {'price': '55.00'},
            format='json',
            HTTP_HOST='pricing-sub-agent-store.trustbyte.store',
        )
        self.assertEqual(sub_response.status_code, 400)
        customer_price.refresh_from_db()
        sub_agent_price.refresh_from_db()
        self.assertEqual(customer_price.price, Decimal('60.00'))
        self.assertEqual(sub_agent_price.price, Decimal('60.00'))

    def test_management_ids_are_visible_only_to_the_store_owner(self):
        own_price = PackagePricing.objects.create(
            package=self.package,
            user=self.sub_agent,
            set_by=self.sub_agent,
            price_type=PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE,
            price=Decimal('62.00'),
        )
        host = 'pricing-sub-agent-store.trustbyte.store'

        self.client.force_authenticate(self.sub_agent)
        owner_response = self.client.get('/data/packages/', HTTP_HOST=host)
        self.assertEqual(owner_response.status_code, 200)
        owner_row = owner_response.data['data'][0]
        self.assertEqual(owner_row['pricing_id'], own_price.id)
        self.assertIn('no-store', owner_response['Cache-Control'])

        self.client.force_authenticate(user=None)
        public_response = self.client.get('/data/packages/', HTTP_HOST=host)
        self.assertEqual(public_response.status_code, 200)
        self.assertNotIn('pricing_id', public_response.data['data'][0])

    def test_sub_agent_detail_returns_the_parent_editable_row_id(self):
        base = PackagePricing.objects.create(
            package=self.package,
            user=self.agent,
            set_by=self.agent,
            price_type=PackagePricing.PriceType.AGENT_SUB_BASE_PRICE,
            price=Decimal('55.00'),
        )
        custom = PackagePricing.objects.create(
            package=self.package,
            user=self.sub_agent,
            set_by=self.agent,
            price_type=PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE,
            price=Decimal('58.00'),
        )
        self.client.force_authenticate(self.agent)

        response = self.client.get(
            f'/data/sub-agent-pricing/?sub_agent_id={self.sub_agent.id}',
            HTTP_HOST='pricing-agent-store.trustbyte.store',
        )

        self.assertEqual(response.status_code, 200)
        row = response.data['data']['packages'][0]
        self.assertEqual(row['pricing_id'], custom.id)
        self.assertEqual(row['agent_sub_base_pricing_id'], base.id)
        self.assertIn('no-store', response['Cache-Control'])

    def test_sub_agent_can_remove_only_their_own_customer_override(self):
        own_price = PackagePricing.objects.create(
            package=self.package,
            user=self.sub_agent,
            set_by=self.sub_agent,
            price_type=PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE,
            price=Decimal('62.00'),
        )
        self.client.force_authenticate(self.sub_agent)

        response = self.client.delete(
            f'/data/pricing/{own_price.id}/',
            HTTP_HOST='pricing-sub-agent-store.trustbyte.store',
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(PackagePricing.objects.filter(id=own_price.id).exists())
        state = response.data['data']['effective_pricing']
        self.assertEqual(state['effective_price'], Decimal('50.00'))
        self.assertEqual(state['price_source'], 'base')
        self.assertIsNone(state['pricing_id'])


class GuestDataOrderTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_user(
            username='guest-admin',
            email='guest-admin@example.com',
            phone_number='0200000001',
            password='pass',
            role=User.Role.ADMIN,
        )
        self.agent = User.objects.create_user(
            username='guest-agent',
            email='guest-agent@example.com',
            phone_number='0200000002',
            password='pass',
            role=User.Role.AGENT,
        )
        self.agent_profile = AgentProfile.objects.create(
            user=self.agent,
            shop_name='Guest Agent Store',
            store_url='guest-agent-store',
        )
        self.sub_agent = User.objects.create_user(
            username='guest-sub-agent',
            email='guest-sub-agent@example.com',
            phone_number='0200000003',
            password='pass',
            role=User.Role.SUB_AGENT,
        )
        self.sub_agent_profile = AgentProfile.objects.create(
            user=self.sub_agent,
            shop_name='Guest Sub Agent Store',
            store_url='guest-sub-agent-store',
            parent_agent=self.agent_profile,
        )
        self.package = DataPackage.objects.create(
            network='MTN',
            size_gb=Decimal('5.00'),
            base_price_customer=Decimal('60.00'),
            base_price_agent=Decimal('50.00'),
            created_by=self.admin,
        )

    def payload(self, **overrides):
        data = {
            'package': str(self.package.id),
            'guest_name': 'Guest Buyer',
            'recipient_name': 'Recipient',
            'recipient_phone': '0242222222',
        }
        data.update(overrides)
        return data

    def create_guest_order(self, host='trustbyte.store', token=None, **overrides):
        headers = {'HTTP_HOST': host}
        if token:
            headers['HTTP_X_GUEST_TOKEN'] = token
        return self.client.post(
            '/data/guest/orders/',
            self.payload(**overrides),
            format='json',
            **headers,
        )

    def test_guest_order_lock_targets_only_order_table_on_postgresql(self):
        connection = DatabaseWrapper({
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': 'compile-only',
            'USER': '',
            'PASSWORD': '',
            'HOST': '',
            'PORT': '',
            'OPTIONS': {},
            'TIME_ZONE': None,
            'AUTOCOMMIT': True,
            'ATOMIC_REQUESTS': False,
            'CONN_MAX_AGE': 0,
            'CONN_HEALTH_CHECKS': False,
        }, alias='postgres_sql_compile')
        queryset = _lock_guest_orders(Order.objects.all()).select_related(
            'package', 'transaction'
        )

        with patch.object(connection, 'get_autocommit', return_value=False):
            sql, _ = queryset.query.get_compiler(connection=connection).as_sql()

        self.assertIn('FOR UPDATE OF "data_orders"', sql)

    def test_main_site_guest_checkout_uses_server_price_and_private_token(self):
        response = self.create_guest_order(
            customer_price='0.01',
            guest_email='legacy-frontend@example.com',
            guest_phone='0241111111',
        )

        self.assertEqual(response.status_code, 201)
        token = response.data['data']['guest_token']
        order = Order.objects.get(id=response.data['data']['order']['id'])
        self.assertIsNone(order.customer)
        self.assertEqual(order.customer_price, Decimal('60.00'))
        self.assertIsNone(order.guest_email)
        self.assertEqual(order.guest_phone, '0242222222')
        self.assertEqual(order.recipient_phone, '0242222222')
        self.assertNotIn('guest_email', response.data['data']['order'])
        self.assertNotEqual(order.guest_access_token_hash, token)
        self.assertEqual(len(order.guest_access_token_hash), 64)

        no_token = self.client.get('/data/guest/orders/', HTTP_HOST='trustbyte.store')
        self.assertEqual(no_token.status_code, 401)

        order_list = self.client.get(
            '/data/guest/orders/',
            HTTP_HOST='trustbyte.store',
            HTTP_X_GUEST_TOKEN=token,
        )
        self.assertEqual(order_list.status_code, 200)
        self.assertEqual(order_list.data['count'], 1)
        self.assertNotIn('agent_profit', order_list.data['data'][0])

    def test_sub_agent_guest_checkout_preserves_pricing_hierarchy(self):
        PackagePricing.objects.create(
            package=self.package,
            user=self.agent,
            set_by=self.admin,
            price_type=PackagePricing.PriceType.ADMIN_AGENT_CUSTOM,
            price=Decimal('40.00'),
        )
        PackagePricing.objects.create(
            package=self.package,
            user=self.agent,
            set_by=self.agent,
            price_type=PackagePricing.PriceType.AGENT_SUB_BASE_PRICE,
            price=Decimal('45.00'),
        )
        PackagePricing.objects.create(
            package=self.package,
            user=self.sub_agent,
            set_by=self.agent,
            price_type=PackagePricing.PriceType.AGENT_SUB_CUSTOM_PRICE,
            price=Decimal('47.00'),
        )
        PackagePricing.objects.create(
            package=self.package,
            user=self.sub_agent,
            set_by=self.sub_agent,
            price_type=PackagePricing.PriceType.SUB_AGENT_CUSTOMER_PRICE,
            price=Decimal('55.00'),
        )

        response = self.create_guest_order(host='guest-sub-agent-store.trustbyte.store')

        self.assertEqual(response.status_code, 201)
        order = Order.objects.get(id=response.data['data']['order']['id'])
        self.assertEqual(order.agent, self.agent)
        self.assertEqual(order.sub_agent, self.sub_agent)
        self.assertEqual(order.customer_price, Decimal('55.00'))
        self.assertEqual(order.agent_base_price, Decimal('40.00'))
        self.assertEqual(order.sub_agent_base_price, Decimal('47.00'))
        self.assertEqual(order.agent_profit, Decimal('7.00'))
        self.assertEqual(order.sub_agent_profit, Decimal('8.00'))
        self.assertEqual(order.metadata['source_context'], 'sub_agent_site')

    def test_wrong_guest_token_cannot_open_order(self):
        response = self.create_guest_order()
        order_id = response.data['data']['order']['id']

        denied = self.client.get(
            f'/data/guest/orders/{order_id}/',
            HTTP_HOST='trustbyte.store',
            HTTP_X_GUEST_TOKEN='x' * 40,
        )
        self.assertEqual(denied.status_code, 404)

    @patch('data.views.PaystackAPI.initialize_transaction')
    def test_guest_payment_uses_placeholder_email_and_nullable_transaction_owner(self, initialize):
        initialize.return_value = {
            'status': True,
            'data': {
                'authorization_url': 'https://paystack.test/pay/guest',
                'access_code': 'guest-access-code',
            },
        }
        created = self.create_guest_order()
        token = created.data['data']['guest_token']
        order_id = created.data['data']['order']['id']

        response = self.client.post(
            f'/data/guest/orders/{order_id}/pay/',
            {},
            format='json',
            HTTP_HOST='trustbyte.store',
            HTTP_REFERER='https://trustbyte.com/data',
            HTTP_X_GUEST_TOKEN=token,
        )

        self.assertEqual(response.status_code, 200)
        order = Order.objects.select_related('transaction').get(id=order_id)
        self.assertIsNone(order.transaction.user)
        self.assertEqual(order.transaction.amount, Decimal('61.20'))
        initialize.assert_called_once()
        self.assertEqual(
            initialize.call_args.kwargs['email'],
            f'guest-{order.id.hex}@trustbyte.com',
        )
        self.assertEqual(initialize.call_args.kwargs['amount'], Decimal('61.20'))
        self.assertEqual(
            response.data['data']['payment_breakdown'],
            {
                'base_amount': '60.00',
                'transaction_fee': '1.20',
                'total_amount': '61.20',
                'fee_label': 'Paystack transaction fee',
            },
        )

        repeated = self.client.post(
            f'/data/guest/orders/{order_id}/pay/',
            {},
            format='json',
            HTTP_HOST='trustbyte.store',
            HTTP_X_GUEST_TOKEN=token,
        )
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.data['data']['authorization_url'], 'https://paystack.test/pay/guest')
        self.assertEqual(
            Transaction.objects.filter(metadata__order_id=str(order_id)).count(),
            1,
        )
        initialize.assert_called_once()

    @patch('data.views.PaystackAPI.initialize_transaction')
    def test_guest_payment_keeps_storefront_callback_and_ownership(self, initialize):
        initialize.return_value = {
            'status': True,
            'data': {
                'authorization_url': 'https://paystack.test/pay/store-guest',
                'access_code': 'store-guest-access-code',
            },
        }
        host = 'guest-sub-agent-store.trustbyte.store'
        created = self.create_guest_order(host=host)
        token = created.data['data']['guest_token']
        order_id = created.data['data']['order']['id']

        response = self.client.post(
            f'/data/guest/orders/{order_id}/pay/',
            {},
            format='json',
            HTTP_HOST=host,
            HTTP_REFERER=f'https://{host}/data',
            HTTP_X_GUEST_TOKEN=token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data['data']['callback_url'],
            f'https://{host}/orders?guest_order={order_id}',
        )
        order = Order.objects.get(id=order_id)
        self.assertEqual(order.agent, self.agent)
        self.assertEqual(order.sub_agent, self.sub_agent)

    @patch('data.views.PaystackAPI.initialize_transaction')
    def test_guest_payment_invalid_provider_response_is_retryable(self, initialize):
        initialize.return_value = []
        created = self.create_guest_order()
        token = created.data['data']['guest_token']
        order_id = created.data['data']['order']['id']

        response = self.client.post(
            f'/data/guest/orders/{order_id}/pay/',
            {},
            format='json',
            HTTP_HOST='trustbyte.store',
            HTTP_X_GUEST_TOKEN=token,
        )

        self.assertEqual(response.status_code, 502)
        self.assertIn('error_id', response.data)
        order = Order.objects.select_related('transaction').get(id=order_id)
        self.assertEqual(order.payment_status, Transaction.Status.FAILED)
        self.assertEqual(order.transaction.status, Transaction.Status.FAILED)
        self.assertNotIn('payment_initializing', order.transaction.metadata)

        initialize.return_value = {
            'status': True,
            'data': {
                'authorization_url': 'https://paystack.test/pay/retry',
                'access_code': 'retry-access-code',
            },
        }
        retry = self.client.post(
            f'/data/guest/orders/{order_id}/pay/',
            {},
            format='json',
            HTTP_HOST='trustbyte.store',
            HTTP_X_GUEST_TOKEN=token,
        )

        self.assertEqual(retry.status_code, 200)
        self.assertEqual(
            Transaction.objects.filter(metadata__order_id=str(order_id)).count(),
            2,
        )

    def test_guest_payment_database_error_returns_searchable_503(self):
        created = self.create_guest_order()
        token = created.data['data']['guest_token']
        order_id = created.data['data']['order']['id']

        with patch(
            'data.views.Transaction.objects.create',
            side_effect=DatabaseError('simulated database error'),
        ):
            response = self.client.post(
                f'/data/guest/orders/{order_id}/pay/',
                {},
                format='json',
                HTTP_HOST='trustbyte.store',
                HTTP_X_GUEST_TOKEN=token,
            )

        self.assertEqual(response.status_code, 503)
        self.assertIn('error_id', response.data)
        order = Order.objects.get(id=order_id)
        self.assertIsNone(order.transaction_id)

    def test_signed_in_customer_can_claim_same_phone_guest_orders(self):
        created = self.create_guest_order()
        token = created.data['data']['guest_token']
        order_id = created.data['data']['order']['id']
        customer = User.objects.create_user(
            username='claimed-customer',
            email='different-email@example.com',
            phone_number='+233242222222',
            password='pass',
            role=User.Role.CUSTOMER,
        )
        self.client.force_authenticate(customer)

        response = self.client.post(
            '/data/guest/orders/claim/',
            {},
            format='json',
            HTTP_HOST='trustbyte.store',
            HTTP_X_GUEST_TOKEN=token,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['claimed_count'], 1)
        order = Order.objects.get(id=order_id)
        self.assertEqual(order.customer, customer)
        self.assertIsNone(order.guest_access_token_hash)

    @patch('data.views.process_successful_payment')
    @patch('data.views.PaystackAPI.verify_transaction')
    @patch('data.views.PaystackAPI.initialize_transaction')
    def test_guest_verification_rejects_wrong_paid_amount(
        self, initialize, verify, process_successful_payment_mock,
    ):
        initialize.return_value = {
            'status': True,
            'data': {
                'authorization_url': 'https://paystack.test/pay/guest',
                'access_code': 'guest-access-code',
            },
        }
        verify.return_value = {
            'status': True,
            'data': {'status': 'success', 'amount': 100, 'currency': 'GHS'},
        }
        created = self.create_guest_order()
        token = created.data['data']['guest_token']
        order_id = created.data['data']['order']['id']
        self.client.post(
            f'/data/guest/orders/{order_id}/pay/',
            {},
            format='json',
            HTTP_HOST='trustbyte.store',
            HTTP_X_GUEST_TOKEN=token,
        )

        response = self.client.get(
            f'/data/guest/orders/{order_id}/verify-payment/',
            HTTP_HOST='trustbyte.store',
            HTTP_X_GUEST_TOKEN=token,
        )

        self.assertEqual(response.status_code, 400)
        process_successful_payment_mock.assert_not_called()
