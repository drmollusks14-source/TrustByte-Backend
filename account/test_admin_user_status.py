from unittest.mock import Mock

from django.core.cache import cache
from django.urls import reverse
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from trustbyte.middleware import SubdomainMiddleware
from data.views import handle_registration_payment

from .models import AgentProfile, Transaction, User


class AdminUserStatusTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.admin = User.objects.create_user(
            username='status-admin', email='status-admin@example.com', phone_number='0202001001',
            role=User.Role.ADMIN,
        )
        self.agent = User.objects.create_user(
            username='status-agent', email='status-agent@example.com', phone_number='0202001002',
            password='TestPassword-123', role=User.Role.AGENT,
        )
        self.profile = AgentProfile.objects.create(
            user=self.agent, shop_name='Status shop', store_url='status-shop', registration_fee_paid=True,
        )
        self.url = reverse('update_user_status', args=[self.agent.pk])
        self.client.force_authenticate(user=self.admin)

    def test_deactivation_blocks_access_and_reactivation_restores_it(self):
        access_token = str(RefreshToken.for_user(self.agent).access_token)
        middleware = SubdomainMiddleware(lambda request: None)
        self.assertIsNotNone(middleware.get_subdomain_context(self.profile.store_url))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(self.url, {'is_active': False}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['data']['is_active'])
        self.assertIsNone(middleware.get_subdomain_context(self.profile.store_url))
        self.assertEqual(self.client.get(reverse('users'), {'is_active': 'false'}).data['count'], 1)

        self.client.force_authenticate(user=None)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access_token}')
        self.assertEqual(self.client.get(reverse('current_user')).status_code, 401)
        self.client.credentials()

        self.client.force_authenticate(user=self.admin)
        response = self.client.patch(self.url, {'is_active': True}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data['data']['is_active'])
        self.assertIsNotNone(middleware.get_subdomain_context(self.profile.store_url))
        self.client.force_authenticate(user=None)
        response = self.client.post(reverse('login'), {
            'username': self.agent.username, 'password': 'TestPassword-123',
        }, format='json')
        self.assertEqual(response.status_code, 200)

    def test_non_admins_cannot_list_users_or_change_account_status(self):
        self.client.force_authenticate(user=self.agent)
        self.assertEqual(self.client.get(reverse('users')).status_code, 403)
        response = self.client.patch(self.url, {'is_active': False}, format='json')
        self.assertEqual(response.status_code, 403)
        self.agent.refresh_from_db()
        self.assertTrue(self.agent.is_active)

    def test_registration_payment_does_not_undo_admin_deactivation(self):
        self.profile.registration_fee_paid = False
        self.profile.save(update_fields=['registration_fee_paid'])
        self.assertEqual(self.client.patch(self.url, {'is_active': False}, format='json').status_code, 200)
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.post(reverse('initiate_registration_payment'), {
            'user_id': str(self.agent.pk),
        }, format='json').status_code, 403)

        payment = Transaction.objects.create(
            user=self.agent, amount='25.00', transaction_type=Transaction.TransactionType.REGISTRATION_FEE,
            source=Transaction.Source.REGISTRATION,
        )
        paystack = Mock()
        paystack.verify_transaction.return_value = {'status': True, 'data': {'status': 'success'}}
        self.assertEqual(handle_registration_payment(payment, 'test-payment', paystack, {}).status_code, 200)
        self.agent.refresh_from_db()
        self.profile.refresh_from_db()
        self.assertTrue(self.profile.registration_fee_paid)
        self.assertTrue(self.agent.is_suspended)
        self.assertFalse(self.agent.is_active)

        self.client.force_authenticate(user=self.admin)
        self.assertTrue(self.client.patch(self.url, {'is_active': True}, format='json').data['data']['is_active'])
