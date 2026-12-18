from decimal import Decimal

from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status
from rest_framework.test import APITestCase, APIRequestFactory, force_authenticate
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import RefreshToken

from .models import AgentProfile, Notice, SiteSettings, Transaction, User, Wallet, WithdrawalRequest
from .views import get_dashboard_stats_view, get_users_view, manage_registration_fees
from trustbyte.middleware import SubdomainMiddleware
from data.models import DataPackage, Order, UtilityOrder


@override_settings(
    SECURE_SSL_REDIRECT=False,
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    PASSWORD_RESET_FRONTEND_URL='https://trustbyte.com/reset-password',
    PASSWORD_RESET_IP_RATE_LIMIT=100,
    PASSWORD_RESET_EMAIL_RATE_LIMIT=100,
)
class PasswordResetFlowTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username='password-reset-user',
            email='reset-user@example.com',
            phone_number='0201234567',
            password='CurrentStrongPass123!',
            role=User.Role.CUSTOMER,
        )

    def tearDown(self):
        cache.clear()

    def reset_payload(self, password='ReplacementStrongPass456!'):
        return {
            'uid': urlsafe_base64_encode(force_bytes(self.user.pk)),
            'token': default_token_generator.make_token(self.user),
            'new_password': password,
            'new_password_confirm': password,
        }

    def test_request_sends_a_brevo_ready_django_email(self):
        response = self.client.post(
            '/accounts/auth/password-reset/request/',
            {'email': 'RESET-USER@example.com'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['status'], 'success')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.user.email])
        self.assertIn(
            'https://trustbyte.com/reset-password?uid=',
            mail.outbox[0].body,
        )
        self.assertEqual(len(mail.outbox[0].alternatives), 1)

    def test_request_does_not_reveal_whether_an_account_exists(self):
        existing = self.client.post(
            '/accounts/auth/password-reset/request/',
            {'email': self.user.email},
            format='json',
        )
        unknown = self.client.post(
            '/accounts/auth/password-reset/request/',
            {'email': 'unknown@example.com'},
            format='json',
        )

        self.assertEqual(existing.status_code, status.HTTP_200_OK)
        self.assertEqual(unknown.status_code, status.HTTP_200_OK)
        self.assertEqual(existing.data, unknown.data)
        self.assertEqual(len(mail.outbox), 1)

    def test_valid_token_resets_password_and_blacklists_refresh_tokens(self):
        RefreshToken.for_user(self.user)
        payload = self.reset_payload()

        response = self.client.post(
            '/accounts/auth/password-reset/confirm/',
            payload,
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(payload['new_password']))
        self.assertEqual(BlacklistedToken.objects.filter(token__user=self.user).count(), 1)

        reused = self.client.post(
            '/accounts/auth/password-reset/confirm/',
            payload,
            format='json',
        )
        self.assertEqual(reused.status_code, status.HTTP_400_BAD_REQUEST)

    def test_invalid_token_does_not_change_password(self):
        payload = self.reset_payload()
        payload['token'] = 'invalid-token'

        response = self.client.post(
            '/accounts/auth/password-reset/confirm/',
            payload,
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('CurrentStrongPass123!'))

    def test_confirmation_rejects_mismatched_passwords(self):
        payload = self.reset_payload()
        payload['new_password_confirm'] = 'DifferentStrongPass789!'

        response = self.client.post(
            '/accounts/auth/password-reset/confirm/',
            payload,
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('new_password_confirm', response.data['errors'])


class WithdrawalFlowTests(APITestCase):
    def setUp(self):
        self.agent = User.objects.create_user(
            username='withdrawal-agent',
            email='withdrawal-agent@example.com',
            phone_number='0200000001',
            password='StrongPass123!',
            role=User.Role.AGENT,
        )
        self.admin = User.objects.create_user(
            username='withdrawal-admin',
            email='withdrawal-admin@example.com',
            phone_number='0200000002',
            password='StrongPass123!',
            role=User.Role.ADMIN,
        )
        self.wallet = Wallet.objects.create(
            user=self.agent,
            balance=Decimal('100.00'),
        )
        Wallet.objects.create(
            user=self.admin,
            balance=Decimal('1.00'),
        )
        self.payload = {
            'amount': '60.00',
            'payment_method': 'MOBILE_MONEY',
            'mobile_money_network': 'MTN',
            'mobile_money_number': '0240000000',
            'notes': 'Weekly payout',
        }

    def authenticate(self, user):
        self.client.force_authenticate(user=user)

    def create_withdrawal(self, payload=None):
        self.authenticate(self.agent)
        return self.client.post(
            '/accounts/withdrawals/',
            payload or self.payload,
            format='json',
        )

    def test_user_cannot_create_two_active_withdrawal_requests(self):
        first = self.create_withdrawal()
        second = self.create_withdrawal()

        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        self.assertEqual(second.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('non_field_errors', second.data['errors'])
        self.assertEqual(
            WithdrawalRequest.objects.filter(user=self.agent).count(),
            1,
        )

    def test_user_can_request_again_after_active_request_fails(self):
        first = self.create_withdrawal()
        withdrawal_id = first.data['data']['id']

        self.authenticate(self.admin)
        failed = self.client.patch(
            f'/accounts/withdrawals/{withdrawal_id}/update/',
            {'status': WithdrawalRequest.Status.FAILED},
            format='json',
        )
        self.assertEqual(failed.status_code, status.HTTP_200_OK)

        second = self.create_withdrawal()
        self.assertEqual(second.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            WithdrawalRequest.objects.filter(user=self.agent).count(),
            2,
        )

    def test_user_cannot_request_more_than_wallet_balance(self):
        response = self.create_withdrawal({
            **self.payload,
            'amount': '100.01',
        })

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            WithdrawalRequest.objects.filter(user=self.agent).count(),
            0,
        )

    def test_admin_list_includes_live_wallet_evidence(self):
        self.create_withdrawal()
        self.authenticate(self.admin)

        response = self.client.get('/accounts/withdrawals/')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        record = response.data['data'][0]
        self.assertEqual(Decimal(record['wallet_balance']), Decimal('100.00'))
        self.assertTrue(record['balance_covers_request'])
        self.assertEqual(
            Decimal(record['balance_after_payout']),
            Decimal('40.00'),
        )

    def test_admin_completion_deducts_once_and_creates_transaction(self):
        created = self.create_withdrawal()
        withdrawal_id = created.data['data']['id']
        self.authenticate(self.admin)

        completed = self.client.patch(
            f'/accounts/withdrawals/{withdrawal_id}/update/',
            {
                'status': WithdrawalRequest.Status.COMPLETED,
                'admin_notes': 'Paid and verified',
            },
            format='json',
        )

        self.assertEqual(completed.status_code, status.HTTP_200_OK)
        self.wallet.refresh_from_db()
        withdrawal = WithdrawalRequest.objects.get(id=withdrawal_id)
        self.assertEqual(self.wallet.balance, Decimal('40.00'))
        self.assertEqual(withdrawal.status, WithdrawalRequest.Status.COMPLETED)
        self.assertIsNotNone(withdrawal.completed_at)
        self.assertIsNotNone(withdrawal.transaction_id)
        self.assertEqual(
            Transaction.objects.filter(
                user=self.agent,
                transaction_type=Transaction.TransactionType.WITHDRAWAL,
            ).count(),
            1,
        )
        self.assertEqual(
            withdrawal.transaction.metadata['balance_before'],
            '100.00',
        )
        self.assertEqual(
            withdrawal.transaction.metadata['balance_after'],
            '40.00',
        )

        repeated = self.client.patch(
            f'/accounts/withdrawals/{withdrawal_id}/update/',
            {'status': WithdrawalRequest.Status.COMPLETED},
            format='json',
        )
        self.assertEqual(repeated.status_code, status.HTTP_400_BAD_REQUEST)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, Decimal('40.00'))
        self.assertEqual(
            Transaction.objects.filter(
                user=self.agent,
                transaction_type=Transaction.TransactionType.WITHDRAWAL,
            ).count(),
            1,
        )

    def test_completion_rechecks_live_balance_without_partial_changes(self):
        created = self.create_withdrawal({
            **self.payload,
            'amount': '80.00',
        })
        withdrawal_id = created.data['data']['id']

        self.wallet.balance = Decimal('50.00')
        self.wallet.save(update_fields=['balance', 'updated_at'])

        self.authenticate(self.admin)
        response = self.client.patch(
            f'/accounts/withdrawals/{withdrawal_id}/update/',
            {'status': WithdrawalRequest.Status.COMPLETED},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.wallet.refresh_from_db()
        withdrawal = WithdrawalRequest.objects.get(id=withdrawal_id)
        self.assertEqual(self.wallet.balance, Decimal('50.00'))
        self.assertEqual(withdrawal.status, WithdrawalRequest.Status.PENDING)
        self.assertIsNone(withdrawal.transaction_id)

    def test_summary_reports_processing_request_as_active(self):
        created = self.create_withdrawal()
        withdrawal_id = created.data['data']['id']
        self.authenticate(self.admin)
        self.client.patch(
            f'/accounts/withdrawals/{withdrawal_id}/update/',
            {'status': WithdrawalRequest.Status.PROCESSING},
            format='json',
        )

        self.authenticate(self.agent)
        response = self.client.get('/accounts/withdrawals/summary/')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['data']['total_processing'], 1)
        self.assertTrue(response.data['data']['has_active_request'])
        self.assertEqual(
            response.data['data']['active_request']['status'],
            WithdrawalRequest.Status.PROCESSING,
        )


class UserListSearchTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            username='user-list-admin',
            email='user-list-admin@example.com',
            phone_number='0209999999',
            password='StrongPass123!',
            role=User.Role.ADMIN,
        )

        users = []
        for index in range(205):
            is_target = index == 204
            users.append(User(
                username=f'user-{index:03d}',
                email=f'user-{index:03d}@example.com',
                phone_number=f'050{index:07d}',
                first_name='Needle' if is_target else 'Ordinary',
                last_name='BeyondTwoHundred' if is_target else 'User',
                role=User.Role.CUSTOMER,
                is_active=True,
            ))
        User.objects.bulk_create(users)
        cls.target = users[-1]

    def request_users(self, params):
        request = APIRequestFactory().get('/accounts/users/', params)
        force_authenticate(request, user=self.admin)
        return get_users_view(request)

    def test_search_finds_user_beyond_first_two_hundred(self):
        with self.assertNumQueries(5):
            response = self.request_users({
                'search': 'Needle BeyondTwoHundred',
                'page': 1,
                'page_size': 10,
            })

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['total_pages'], 1)
        self.assertEqual(response.data['data'][0]['id'], str(self.target.id))

    def test_search_includes_phone_and_caps_page_size(self):
        phone_response = self.request_users({'search': self.target.phone_number})
        self.assertEqual(phone_response.status_code, status.HTTP_200_OK)
        self.assertEqual(phone_response.data['count'], 1)
        self.assertEqual(phone_response.data['data'][0]['id'], str(self.target.id))

        page_response = self.request_users({'page_size': 1000})
        self.assertEqual(page_response.status_code, status.HTTP_200_OK)
        self.assertEqual(page_response.data['page_size'], 100)
        self.assertEqual(len(page_response.data['data']), 100)


class UserListOrderCountTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(
            username='order-count-admin',
            email='order-count-admin@example.com',
            phone_number='0207000001',
            password='StrongPass123!',
            role=User.Role.ADMIN,
        )
        cls.agent = User.objects.create_user(
            username='order-count-agent',
            email='order-count-agent@example.com',
            phone_number='0207000002',
            password='StrongPass123!',
            role=User.Role.AGENT,
        )
        cls.agent_profile = AgentProfile.objects.create(
            user=cls.agent,
            shop_name='Order Count Agent',
            store_url='order-count-agent',
        )
        cls.sub_agent = User.objects.create_user(
            username='order-count-sub-agent',
            email='order-count-sub-agent@example.com',
            phone_number='0207000003',
            password='StrongPass123!',
            role=User.Role.SUB_AGENT,
        )
        AgentProfile.objects.create(
            user=cls.sub_agent,
            shop_name='Order Count Sub Agent',
            store_url='order-count-sub-agent',
            parent_agent=cls.agent_profile,
        )
        cls.customer = User.objects.create_user(
            username='order-count-customer',
            email='order-count-customer@example.com',
            phone_number='0207000004',
            password='StrongPass123!',
            role=User.Role.CUSTOMER,
        )
        package = DataPackage.objects.create(
            network='MTN',
            size_gb=Decimal('1.00'),
            base_price_customer=Decimal('10.00'),
            base_price_agent=Decimal('8.00'),
            created_by=cls.admin,
        )

        Order.objects.create(
            customer=cls.customer,
            package=package,
            customer_price=Decimal('10.00'),
        )
        Order.objects.create(
            customer=cls.customer,
            package=package,
            agent=cls.agent,
            customer_price=Decimal('10.00'),
        )
        Order.objects.create(
            customer=cls.customer,
            package=package,
            agent=cls.agent,
            sub_agent=cls.sub_agent,
            customer_price=Decimal('10.00'),
        )
        UtilityOrder.objects.create(
            customer=cls.customer,
            agent=cls.agent,
            sub_agent=cls.sub_agent,
            service_type='ecg',
            recipient='01234567890',
            customer_name='Order Count Customer',
            amount=Decimal('50.00'),
        )

    def request_users(self, params=None):
        request = APIRequestFactory().get('/accounts/users/', params or {})
        force_authenticate(request, user=self.admin)
        return get_users_view(request)

    def test_user_list_counts_customer_and_store_orders_in_bulk(self):
        with self.assertNumQueries(5):
            response = self.request_users({'page_size': 10})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        counts = {
            row['username']: row['order_count']
            for row in response.data['data']
        }
        self.assertEqual(counts['order-count-customer'], 4)
        self.assertEqual(counts['order-count-agent'], 3)
        self.assertEqual(counts['order-count-sub-agent'], 2)
        self.assertEqual(counts['order-count-admin'], 0)


class DashboardAndSettingsPerformanceTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='performance-admin',
            email='performance-admin@example.com',
            phone_number='0208888888',
            password='StrongPass123!',
            role=User.Role.ADMIN,
        )
        Wallet.objects.create(user=self.admin, balance=Decimal('25.00'))

    def authenticated_get(self, path, view):
        request = APIRequestFactory().get(path)
        force_authenticate(request, user=self.admin)
        return lambda: view(request)

    def test_admin_dashboard_uses_grouped_weekly_queries(self):
        request_view = self.authenticated_get(
            '/accounts/dashboard/stats/', get_dashboard_stats_view,
        )

        with self.assertNumQueries(6):
            response = request_view()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data['data']['admin']['weekly']['revenue']), 7)
        self.assertEqual(len(response.data['data']['admin']['weekly']['orders']), 7)

    def test_admin_dashboard_groups_all_orders_created_today(self):
        package = DataPackage.objects.create(
            network='MTN',
            size_gb=Decimal('1.00'),
            base_price_customer=Decimal('60.00'),
            base_price_agent=Decimal('45.00'),
            created_by=self.admin,
        )
        for index in range(4):
            Order.objects.create(
                package=package,
                customer_price=Decimal('60.00') + index,
                agent_base_price=Decimal('45.00'),
                status=Order.Status.COMPLETED,
            )

        request = APIRequestFactory().get('/accounts/dashboard/stats/')
        force_authenticate(request, user=self.admin)
        response = get_dashboard_stats_view(request)

        weekly = response.data['data']['admin']['weekly']
        today = timezone.localdate().isoformat()
        today_orders = next(row for row in weekly['orders'] if row['date'] == today)

        self.assertEqual(today_orders['value'], 4)
        self.assertEqual(weekly['summary']['total_orders'], 4)

    def test_registration_fees_reuses_safe_global_cache(self):
        SiteSettings.get_settings()
        cache.clear()

        first_request = self.authenticated_get(
            '/accounts/registration-fees/', manage_registration_fees,
        )
        with self.assertNumQueries(1):
            first_response = first_request()

        second_request = self.authenticated_get(
            '/accounts/registration-fees/', manage_registration_fees,
        )
        with self.assertNumQueries(0):
            second_response = second_request()

        self.assertEqual(first_response.status_code, status.HTTP_200_OK)
        self.assertEqual(first_response.data, second_response.data)

    def test_registration_fee_update_refreshes_cached_value(self):
        SiteSettings.get_settings()
        cache.clear()

        patch_request = APIRequestFactory().patch(
            '/accounts/registration-fees/',
            {'agent_registration_fee': '35.00'},
            format='json',
        )
        force_authenticate(patch_request, user=self.admin)
        update_response = manage_registration_fees(patch_request)

        get_request = APIRequestFactory().get('/accounts/registration-fees/')
        force_authenticate(get_request, user=self.admin)
        with self.assertNumQueries(0):
            cached_response = manage_registration_fees(get_request)

        self.assertEqual(update_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            cached_response.data['data']['agent_registration_fee'],
            '35.00',
        )

    def test_agent_dashboard_uses_five_queries(self):
        agent = User.objects.create_user(
            username='performance-agent',
            email='performance-agent@example.com',
            phone_number='0208888887',
            password='StrongPass123!',
            role=User.Role.AGENT,
        )
        Wallet.objects.create(user=agent, balance=Decimal('10.00'))
        AgentProfile.objects.create(
            user=agent,
            shop_name='Performance Store',
            store_url='performance-store',
        )
        package = DataPackage.objects.create(
            network='MTN',
            size_gb=Decimal('1.00'),
            base_price_customer=Decimal('60.00'),
            base_price_agent=Decimal('45.00'),
            created_by=self.admin,
        )
        Order.objects.create(
            package=package,
            agent=agent,
            customer_price=Decimal('60.00'),
            agent_base_price=Decimal('45.00'),
            agent_profit=Decimal('15.00'),
            status=Order.Status.COMPLETED,
        )
        request = APIRequestFactory().get('/accounts/dashboard/stats/')
        force_authenticate(request, user=agent)

        with self.assertNumQueries(5):
            response = get_dashboard_stats_view(request)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['data']['agent']['shop_name'], 'Performance Store')
        self.assertEqual(response.data['data']['agent']['total_profit'], Decimal('15.00'))

    def test_sub_agent_dashboard_has_its_own_profit_and_status_totals(self):
        agent = User.objects.create_user(
            username='sub-parent-agent',
            email='sub-parent-agent@example.com',
            phone_number='0208888801',
            password='StrongPass123!',
            role=User.Role.AGENT,
        )
        parent_profile = AgentProfile.objects.create(
            user=agent,
            shop_name='Parent Store',
            store_url='parent-store',
        )
        sub_agent = User.objects.create_user(
            username='performance-sub-agent',
            email='performance-sub-agent@example.com',
            phone_number='0208888802',
            password='StrongPass123!',
            role=User.Role.SUB_AGENT,
        )
        Wallet.objects.create(user=sub_agent, balance=Decimal('8.00'))
        AgentProfile.objects.create(
            user=sub_agent,
            shop_name='Sub Store',
            store_url='sub-store',
            parent_agent=parent_profile,
        )
        package = DataPackage.objects.create(
            network='Telecel',
            size_gb=Decimal('2.00'),
            base_price_customer=Decimal('70.00'),
            base_price_agent=Decimal('45.00'),
            created_by=self.admin,
        )
        Order.objects.create(
            package=package,
            agent=agent,
            sub_agent=sub_agent,
            customer_price=Decimal('70.00'),
            agent_base_price=Decimal('45.00'),
            sub_agent_base_price=Decimal('55.00'),
            agent_profit=Decimal('10.00'),
            sub_agent_profit=Decimal('15.00'),
            status=Order.Status.COMPLETED,
        )
        request = APIRequestFactory().get('/accounts/dashboard/stats/')
        force_authenticate(request, user=sub_agent)

        with self.assertNumQueries(5):
            response = get_dashboard_stats_view(request)

        data = response.data['data']['sub_agent']
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(data['shop_name'], 'Sub Store')
        self.assertEqual(data['parent_agent'], 'Parent Store')
        self.assertEqual(data['total_orders'], 1)
        self.assertEqual(data['completed_orders'], 1)
        self.assertEqual(data['total_profit'], Decimal('15.00'))

    def test_admin_dashboard_does_not_infer_profit_from_seller_prices(self):
        package = DataPackage.objects.create(
            network='AirtelTigo',
            size_gb=Decimal('3.00'),
            base_price_customer=Decimal('90.00'),
            base_price_agent=Decimal('55.00'),
            created_by=self.admin,
        )
        Order.objects.create(
            package=package,
            customer_price=Decimal('90.00'),
            agent_base_price=Decimal('55.00'),
            agent_profit=Decimal('35.00'),
            status=Order.Status.COMPLETED,
        )
        Transaction.objects.create(
            user=self.admin,
            amount=Decimal('999.00'),
            transaction_type=Transaction.TransactionType.COMMISSION,
            source=Transaction.Source.DATASELLING,
            status=Transaction.Status.COMPLETED,
        )
        request = APIRequestFactory().get('/accounts/dashboard/stats/')
        force_authenticate(request, user=self.admin)
        response = get_dashboard_stats_view(request)

        admin_data = response.data['data']['admin']
        self.assertEqual(admin_data['total_orders'], 1)
        self.assertEqual(admin_data['total_revenue'], Decimal('90.00'))
        self.assertFalse(admin_data['profit_available'])
        self.assertNotIn('total_profit', admin_data)
        self.assertNotIn('profit', admin_data['weekly'])

    def test_customer_dashboard_uses_four_queries(self):
        customer = User.objects.create_user(
            username='performance-customer',
            email='performance-customer@example.com',
            phone_number='0208888886',
            password='StrongPass123!',
            role=User.Role.CUSTOMER,
        )
        Wallet.objects.create(user=customer, balance=Decimal('5.00'))
        request = APIRequestFactory().get('/accounts/dashboard/stats/')
        force_authenticate(request, user=customer)

        with self.assertNumQueries(4):
            response = get_dashboard_stats_view(request)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['data']['customer']['total_orders'], 0)


@override_settings(SECURE_SSL_REDIRECT=False)
class PublicSiteSettingsTests(APITestCase):
    DEFAULT_WHATSAPP_URL = 'https://chat.whatsapp.com/LTaaIBgg7Hb7TRuLOyZDw7'
    UPDATED_WHATSAPP_URL = 'https://wa.me/233200000000'
    USSD_CODE = '*123*456#'
    USSD_ACCESS_CODE = '2468'

    def setUp(self):
        self.admin = User.objects.create_user(
            username='settings-admin',
            email='settings-admin@example.com',
            phone_number='0207777771',
            password='StrongPass123!',
            role=User.Role.ADMIN,
        )
        self.customer = User.objects.create_user(
            username='settings-customer',
            email='settings-customer@example.com',
            phone_number='0207777772',
            password='StrongPass123!',
            role=User.Role.CUSTOMER,
        )
        SiteSettings.get_settings()
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_public_settings_are_available_anonymously_without_private_fees(self):
        response = self.client.get('/accounts/site-settings/public/')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['status'], 'success')
        self.assertEqual(
            response.data['data'],
            {
                'whatsapp_url': self.DEFAULT_WHATSAPP_URL,
                'ussd_code': '',
                'ussd_access_code': '',
            },
        )

    def test_admin_can_update_whatsapp_url(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.patch(
            '/accounts/registration-fees/',
            {'whatsapp_url': self.UPDATED_WHATSAPP_URL},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data['data']['whatsapp_url'],
            self.UPDATED_WHATSAPP_URL,
        )
        self.assertEqual(
            SiteSettings.get_settings().whatsapp_url,
            self.UPDATED_WHATSAPP_URL,
        )

    def test_existing_registration_fee_put_preserves_whatsapp_url(self):
        settings_obj = SiteSettings.get_settings()
        settings_obj.ussd_code = self.USSD_CODE
        settings_obj.ussd_access_code = self.USSD_ACCESS_CODE
        settings_obj.save()

        self.client.force_authenticate(user=self.admin)
        response = self.client.put(
            '/accounts/registration-fees/',
            {
                'agent_registration_fee': '30.00',
                'sub_agent_registration_fee': '25.00',
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data['data']['agent_registration_fee'],
            '30.00',
        )
        self.assertEqual(
            response.data['data']['sub_agent_registration_fee'],
            '25.00',
        )
        self.assertEqual(
            response.data['data']['whatsapp_url'],
            self.DEFAULT_WHATSAPP_URL,
        )
        self.assertEqual(response.data['data']['ussd_code'], self.USSD_CODE)
        self.assertEqual(
            response.data['data']['ussd_access_code'],
            self.USSD_ACCESS_CODE,
        )

    def test_admin_can_configure_ussd_code_with_access_code(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.patch(
            '/accounts/registration-fees/',
            {
                'ussd_code': ' *123*456# ',
                'ussd_access_code': self.USSD_ACCESS_CODE,
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['data']['ussd_code'], self.USSD_CODE)
        self.assertEqual(
            response.data['data']['ussd_access_code'],
            self.USSD_ACCESS_CODE,
        )

        self.client.force_authenticate(user=None)
        public_response = self.client.get('/accounts/site-settings/public/')
        self.assertEqual(
            public_response.data['data']['ussd_code'],
            self.USSD_CODE,
        )
        self.assertEqual(
            public_response.data['data']['ussd_access_code'],
            self.USSD_ACCESS_CODE,
        )

    def test_ussd_is_main_site_only_even_with_cached_settings(self):
        settings_obj = SiteSettings.get_settings()
        settings_obj.ussd_code = self.USSD_CODE
        settings_obj.ussd_access_code = self.USSD_ACCESS_CODE
        settings_obj.save()
        self.customer.role = User.Role.AGENT
        self.customer.save(update_fields=['role'])
        parent = AgentProfile.objects.create(user=self.customer, shop_name='Agent shop', store_url='agent-shop')
        sub_agent = User.objects.create_user(
            username='ussd-sub-agent', email='ussd-sub-agent@example.com', phone_number='0207777773',
            role=User.Role.SUB_AGENT,
        )
        AgentProfile.objects.create(user=sub_agent, parent_agent=parent, shop_name='Sub shop', store_url='sub-shop')
        public_path = '/accounts/site-settings/public/'
        self.assertEqual(self.client.get(public_path, HTTP_ORIGIN='https://trustbyte.com').data['data']['ussd_code'], self.USSD_CODE)

        self.client.force_authenticate(user=self.customer)
        for headers in (
            {'HTTP_X_SUBDOMAIN': 'agent-shop'},
            {'HTTP_X_SUBDOMAIN': 'sub-shop'},
            {'HTTP_ORIGIN': 'https://sub-shop.trustbyte.store'},
            {'HTTP_ORIGIN': 'http://agent-shop.lvh.me:3000'},
        ):
            with self.subTest(headers=headers):
                response = self.client.get(public_path, **headers)
                self.assertEqual(response.data['data'], {'whatsapp_url': self.DEFAULT_WHATSAPP_URL})
                self.assertIn('X-Subdomain', response['Vary'])
                self.assertIn('Origin', response['Vary'])

        main = self.client.get(public_path, HTTP_ORIGIN='https://www.trustbyte.com')
        self.assertEqual(main.data['data']['ussd_code'], self.USSD_CODE)

    def test_ussd_code_and_access_code_are_validated_as_a_pair(self):
        self.client.force_authenticate(user=self.admin)

        invalid_format = self.client.patch(
            '/accounts/registration-fees/',
            {
                'ussd_code': '123-456',
                'ussd_access_code': self.USSD_ACCESS_CODE,
            },
            format='json',
        )
        self.assertEqual(invalid_format.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('ussd_code', invalid_format.data['errors'])

        missing_access_code = self.client.patch(
            '/accounts/registration-fees/',
            {'ussd_code': self.USSD_CODE},
            format='json',
        )
        self.assertEqual(
            missing_access_code.status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertIn('ussd_access_code', missing_access_code.data['errors'])

    def test_non_admin_cannot_update_whatsapp_url(self):
        self.client.force_authenticate(user=self.customer)
        response = self.client.patch(
            '/accounts/registration-fees/',
            {'whatsapp_url': self.UPDATED_WHATSAPP_URL},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            SiteSettings.get_settings().whatsapp_url,
            self.DEFAULT_WHATSAPP_URL,
        )

    def test_public_cache_refreshes_after_admin_update(self):
        first_response = self.client.get('/accounts/site-settings/public/')
        self.assertEqual(
            first_response.data['data']['whatsapp_url'],
            self.DEFAULT_WHATSAPP_URL,
        )

        self.client.force_authenticate(user=self.admin)
        update_response = self.client.patch(
            '/accounts/registration-fees/',
            {'whatsapp_url': self.UPDATED_WHATSAPP_URL},
            format='json',
        )
        self.assertEqual(update_response.status_code, status.HTTP_200_OK)

        self.client.force_authenticate(user=None)
        refreshed_response = self.client.get('/accounts/site-settings/public/')
        self.assertEqual(
            refreshed_response.data['data']['whatsapp_url'],
            self.UPDATED_WHATSAPP_URL,
        )

    def test_invalid_or_unsafe_whatsapp_url_is_rejected(self):
        self.client.force_authenticate(user=self.admin)
        response = self.client.patch(
            '/accounts/registration-fees/',
            {'whatsapp_url': 'https://whatsapp.com.example.com/invite'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('whatsapp_url', response.data['errors'])


@override_settings(SECURE_SSL_REDIRECT=False)
class WhatsAppChannelNoticeTests(APITestCase):
    CHANNEL_URL = 'https://chat.whatsapp.com/ExampleChannelCode'

    def setUp(self):
        self.admin = User.objects.create_user(
            username='notice-admin',
            email='notice-admin@example.com',
            phone_number='0207777781',
            password='StrongPass123!',
            role=User.Role.ADMIN,
        )
        self.client.force_authenticate(user=self.admin)

    def test_admin_can_create_whatsapp_channel_popup(self):
        response = self.client.post(
            '/accounts/notices/',
            {
                'title': 'Join our WhatsApp channel',
                'message': 'Get quick updates and new offers.',
                'priority': Notice.Priority.URGENT,
                'target': Notice.Target.ALL,
                'is_displayed': True,
                'display_order': 1,
                'popup_type': Notice.PopupType.WHATSAPP_CHANNEL,
                'link_url': self.CHANNEL_URL,
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            response.data['data']['popup_type'],
            Notice.PopupType.WHATSAPP_CHANNEL,
        )
        self.assertEqual(
            response.data['data']['link_text'],
            'Join WhatsApp channel',
        )

    def test_whatsapp_channel_popup_requires_popup_priority(self):
        response = self.client.post(
            '/accounts/notices/',
            {
                'title': 'Join our WhatsApp channel',
                'message': 'Get quick updates.',
                'priority': Notice.Priority.HIGH,
                'target': Notice.Target.ALL,
                'is_displayed': True,
                'popup_type': Notice.PopupType.WHATSAPP_CHANNEL,
                'link_url': self.CHANNEL_URL,
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('priority', response.data['errors'])

    def test_whatsapp_channel_popup_rejects_lookalike_host(self):
        response = self.client.post(
            '/accounts/notices/',
            {
                'title': 'Join our WhatsApp channel',
                'message': 'Get quick updates.',
                'priority': Notice.Priority.URGENT,
                'target': Notice.Target.ALL,
                'is_displayed': True,
                'popup_type': Notice.PopupType.WHATSAPP_CHANNEL,
                'link_url': 'https://whatsapp.com.example.com/invite',
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('link_url', response.data['errors'])


class SubdomainContextPerformanceTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.agent = User.objects.create_user(
            username='context-agent',
            email='context-agent@example.com',
            phone_number='0207777771',
            password='StrongPass123!',
            role=User.Role.AGENT,
        )
        self.agent_profile = AgentProfile.objects.create(
            user=self.agent,
            shop_name='Context Agent Store',
            store_url='context-agent-store',
        )
        self.sub_agent = User.objects.create_user(
            username='context-sub-agent',
            email='context-sub-agent@example.com',
            phone_number='0207777772',
            password='StrongPass123!',
            role=User.Role.SUB_AGENT,
        )
        self.sub_profile = AgentProfile.objects.create(
            user=self.sub_agent,
            shop_name='Context Sub Store',
            store_url='context-sub-store',
            parent_agent=self.agent_profile,
        )
        self.middleware = SubdomainMiddleware(lambda request: None)

    def storefront_request(self):
        return APIRequestFactory().get(
            '/data/packages/',
            HTTP_X_SUBDOMAIN=self.sub_profile.store_url,
        )

    def test_sub_agent_context_loads_parent_in_one_query_then_uses_cache(self):
        first = self.storefront_request()
        with self.assertNumQueries(1):
            self.middleware.process_request(first)

        self.assertEqual(first.context_user.id, self.sub_agent.id)
        self.assertEqual(first.context_profile.parent_agent.user_id, self.agent.id)
        self.assertEqual(first.context_user._storefront_parent_user.id, self.agent.id)

        second = self.storefront_request()
        with self.assertNumQueries(0):
            self.middleware.process_request(second)

        self.assertEqual(second.context_user.id, self.sub_agent.id)
