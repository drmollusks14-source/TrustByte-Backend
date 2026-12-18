from decimal import Decimal

from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from data.models import DataPackage, Order as DataOrder

from .models import AgentProfile, Transaction, User


class SellerOrderLeaderboardTests(APITestCase):
    def setUp(self):
        self.admin = self.make_user("admin", User.Role.ADMIN)
        self.customer = self.make_user("customer", User.Role.CUSTOMER)
        self.agent = self.make_seller("agent", User.Role.AGENT, "Alpha Store")
        self.other_agent = self.make_seller(
            "otheragent", User.Role.AGENT, "Beta Store"
        )
        self.sub_agent = self.make_seller(
            "subagent",
            User.Role.SUB_AGENT,
            "Alpha Mini Store",
            parent=self.agent.agent_profile,
        )

        self.package = DataPackage.objects.create(
            network="MTN",
            size_gb=Decimal("1.00"),
            base_price_customer=Decimal("6.00"),
            base_price_agent=Decimal("5.00"),
            created_by=self.admin,
        )

    @staticmethod
    def make_user(username, role):
        sequence = User.objects.count() + 1
        return User.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            phone_number=f"024{sequence:07d}",
            password="pass12345",
            role=role,
        )

    def make_seller(self, username, role, shop_name, parent=None):
        user = self.make_user(username, role)
        AgentProfile.objects.create(
            user=user,
            shop_name=shop_name,
            store_url=username,
            parent_agent=parent,
            registration_fee_paid=True,
        )
        return user

    def make_data_order(
        self,
        *,
        agent=None,
        sub_agent=None,
        order_status=DataOrder.Status.COMPLETED,
        payment_status=Transaction.Status.COMPLETED,
        refunded=False,
    ):
        return DataOrder.objects.create(
            customer=self.customer,
            package=self.package,
            agent=agent,
            sub_agent=sub_agent,
            recipient_name=self.customer.username,
            recipient_phone=self.customer.phone_number,
            customer_price=Decimal("6.00"),
            agent_base_price=Decimal("5.00"),
            sub_agent_base_price=Decimal("5.50"),
            status=order_status,
            payment_status=payment_status,
            refunded_at=timezone.now() if refunded else None,
        )

    def seed_orders(self):
        self.make_data_order(agent=self.agent)
        self.make_data_order(agent=self.agent, sub_agent=self.sub_agent)
        self.make_data_order(agent=self.other_agent)

        self.make_data_order(
            agent=self.agent,
            order_status=DataOrder.Status.PENDING,
        )
        self.make_data_order(agent=self.agent, refunded=True)

    def test_admin_sees_only_sellers_ranked_by_qualifying_orders(self):
        self.seed_orders()
        self.client.force_authenticate(self.admin)

        with self.assertNumQueries(2):
            response = self.client.get("/accounts/leaderboards/seller-orders/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        payload = response.data["data"]
        self.assertEqual(payload["leaderboard_type"], "GENERAL_SELLER_ORDERS")
        self.assertEqual(payload["seller_count"], 3)
        by_name = {row["seller_name"]: row for row in payload["leaderboard"]}
        self.assertEqual(by_name["Alpha Store"]["total_orders"], 2)
        self.assertEqual(by_name["Alpha Store"]["data_orders"], 2)
        self.assertEqual(by_name["Alpha Mini Store"]["total_orders"], 1)
        self.assertEqual(by_name["Beta Store"]["total_orders"], 1)
        self.assertNotIn("email", payload["leaderboard"][0])
        self.assertNotIn("phone_number", payload["leaderboard"][0])
        self.assertNotIn("user_id", payload["leaderboard"][0])

    def test_role_filter_and_seller_standing_are_returned(self):
        self.seed_orders()
        self.client.force_authenticate(self.sub_agent)

        response = self.client.get(
            "/accounts/leaderboards/seller-orders/?role=SUB_AGENT&period=all"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        payload = response.data["data"]
        self.assertEqual(payload["seller_count"], 1)
        self.assertEqual(payload["leaderboard"][0]["seller_role"], User.Role.SUB_AGENT)
        self.assertEqual(payload["my_standing"]["rank"], 1)
        self.assertTrue(payload["my_standing"]["is_in_top_list"])

    def test_customers_cannot_access_seller_order_leaderboard(self):
        self.client.force_authenticate(self.customer)

        response = self.client.get("/accounts/leaderboards/seller-orders/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_invalid_filters_are_rejected(self):
        self.client.force_authenticate(self.admin)

        bad_period = self.client.get(
            "/accounts/leaderboards/seller-orders/?period=quarter"
        )
        bad_role = self.client.get(
            "/accounts/leaderboards/seller-orders/?role=CUSTOMER"
        )

        self.assertEqual(bad_period.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(bad_role.status_code, status.HTTP_400_BAD_REQUEST)
