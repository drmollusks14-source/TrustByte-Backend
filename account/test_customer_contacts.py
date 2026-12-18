from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from data.models import DataPackage, Order as DataOrder

from .models import AgentProfile, SiteSettings, Transaction, User


class CustomerContactReportTests(APITestCase):
    def setUp(self):
        self.admin = self.make_user(
            "contacts-admin", User.Role.ADMIN, "0200000001"
        )
        self.agent = self.make_seller(
            "contacts-agent", User.Role.AGENT, "0200000002", "Contact Store"
        )
        self.other_agent = self.make_seller(
            "other-agent", User.Role.AGENT, "0200000003", "Other Store"
        )
        self.sub_agent = self.make_seller(
            "contacts-sub",
            User.Role.SUB_AGENT,
            "0200000004",
            "Contact Mini Store",
            parent=self.agent.agent_profile,
        )
        self.customer = self.make_user(
            "registered-buyer", User.Role.CUSTOMER, "+233241111111"
        )
        self.sub_customer = self.make_user(
            "sub-buyer", User.Role.CUSTOMER, "0242222222"
        )
        self.other_customer = self.make_user(
            "other-buyer", User.Role.CUSTOMER, "0243333333"
        )
        self.main_customer = self.make_user(
            "main-buyer", User.Role.CUSTOMER, "0244444444"
        )
        self.package = DataPackage.objects.create(
            network="MTN",
            size_gb=Decimal("1.00"),
            base_price_customer=Decimal("6.00"),
            base_price_agent=Decimal("5.00"),
            created_by=self.admin,
        )
        settings_obj = SiteSettings.get_settings()
        settings_obj.customer_inactivity_days = 14
        settings_obj.save(update_fields=["customer_inactivity_days", "updated_at"])

    @staticmethod
    def make_user(username, role, phone_number):
        return User.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            phone_number=phone_number,
            password="pass12345",
            role=role,
        )

    def make_seller(self, username, role, phone_number, shop_name, parent=None):
        user = self.make_user(username, role, phone_number)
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
        phone,
        created_at,
        customer=None,
        agent=None,
        sub_agent=None,
        payment_status=Transaction.Status.COMPLETED,
        order_status=DataOrder.Status.COMPLETED,
        refunded=False,
    ):
        order = DataOrder.objects.create(
            customer=customer,
            package=self.package,
            agent=agent,
            sub_agent=sub_agent,
            recipient_phone=phone,
            customer_price=Decimal("6.00"),
            agent_base_price=Decimal("5.00"),
            sub_agent_base_price=Decimal("5.50"),
            status=order_status,
            payment_status=payment_status,
            refunded_at=timezone.now() if refunded else None,
        )
        DataOrder.objects.filter(pk=order.pk).update(created_at=created_at)
        return order

    def seed_scoped_orders(self):
        now = timezone.now()
        self.make_data_order(
            customer=self.customer,
            phone="0559999999",
            created_at=now - timedelta(days=2),
            agent=self.agent,
        )
        self.make_data_order(
            phone="+233242222222",
            created_at=now - timedelta(days=3),
            agent=self.agent,
            sub_agent=self.sub_agent,
        )
        self.make_data_order(
            customer=self.other_customer,
            phone=self.other_customer.phone_number,
            created_at=now - timedelta(days=1),
            agent=self.other_agent,
        )
    def test_admin_gets_all_contacts_without_identity_fields(self):
        self.seed_scoped_orders()
        self.client.force_authenticate(self.admin)

        response = self.client.get("/accounts/customer-contacts/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["summary"]["total"], 8)
        by_phone = {row["phone_number"]: row for row in response.data["data"]}
        registered = by_phone["0241111111"]
        self.assertEqual(registered["customer_type"], "REGISTERED")
        self.assertEqual(registered["order_count"], 1)
        self.assertEqual(registered["data_order_count"], 1)
        self.assertEqual(registered["joined_or_first_purchase_type"], "DATE_JOINED")
        self.assertNotIn("0559999999", by_phone)

        matched_registration = by_phone["0242222222"]
        self.assertEqual(matched_registration["customer_type"], "REGISTERED")
        self.assertEqual(
            matched_registration["joined_or_first_purchase_type"], "DATE_JOINED"
        )
        registered_without_orders = by_phone["0200000002"]
        self.assertEqual(registered_without_orders["order_count"], 0)
        self.assertIsNone(registered_without_orders["last_purchase_at"])
        self.assertEqual(registered_without_orders["activity_status"], "INACTIVE")
        forbidden = {"username", "email", "name", "customer_id"}
        self.assertTrue(forbidden.isdisjoint(registered.keys()))

    def test_admin_merges_registered_and_guest_contacts_by_normalised_phone(self):
        self.make_data_order(
            phone="+233241111111",
            created_at=timezone.now(),
        )
        self.make_data_order(
            phone="0271234567",
            created_at=timezone.now(),
        )
        self.client.force_authenticate(self.admin)

        response = self.client.get("/accounts/customer-contacts/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        by_phone = {row["phone_number"]: row for row in response.data["data"]}
        self.assertEqual(len(by_phone), 9)
        self.assertEqual(by_phone["0241111111"]["customer_type"], "REGISTERED")
        self.assertEqual(by_phone["0241111111"]["order_count"], 1)
        self.assertEqual(by_phone["0271234567"]["customer_type"], "GUEST")

    def test_admin_total_includes_registered_contacts_beyond_first_page(self):
        for index in range(30):
            self.make_user(
                f"bulk-contact-{index}",
                User.Role.CUSTOMER,
                f"026{index:07d}",
            )
        self.client.force_authenticate(self.admin)

        response = self.client.get("/accounts/customer-contacts/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["summary"]["total"], 38)
        self.assertEqual(response.data["count"], 38)
        self.assertEqual(len(response.data["data"]), 25)
        self.assertEqual(response.data["total_pages"], 2)

    def test_agent_includes_child_sub_agent_contacts_but_not_other_stores(self):
        self.seed_scoped_orders()
        self.client.force_authenticate(self.agent)

        response = self.client.get("/accounts/customer-contacts/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["summary"]["total"], 2)
        phones = {row["phone_number"] for row in response.data["data"]}
        self.assertEqual(phones, {"0241111111", "0242222222"})

    def test_sub_agent_gets_only_own_store_contacts(self):
        self.seed_scoped_orders()
        self.client.force_authenticate(self.sub_agent)

        response = self.client.get("/accounts/customer-contacts/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["summary"]["total"], 1)
        self.assertEqual(response.data["data"][0]["phone_number"], "0242222222")

    def test_configured_boundary_and_activity_filters_are_applied(self):
        now = timezone.now()
        self.make_data_order(
            phone="0245555555",
            created_at=now - timedelta(days=13, hours=23),
            agent=self.agent,
        )
        self.make_data_order(
            phone="0246666666",
            created_at=now - timedelta(days=14, hours=1),
            agent=self.agent,
        )
        self.client.force_authenticate(self.agent)

        active = self.client.get(
            "/accounts/customer-contacts/?activity=ACTIVE"
        )
        inactive = self.client.get(
            "/accounts/customer-contacts/?activity=INACTIVE"
        )

        self.assertEqual(active.data["inactivity_days"], 14)
        self.assertEqual(active.data["summary"], {"total": 2, "active": 1, "inactive": 1})
        self.assertEqual(active.data["count"], 1)
        self.assertEqual(active.data["data"][0]["phone_number"], "0245555555")
        self.assertEqual(inactive.data["count"], 1)
        self.assertEqual(inactive.data["data"][0]["phone_number"], "0246666666")

    def test_unpaid_failed_cancelled_and_refunded_orders_are_excluded(self):
        now = timezone.now()
        self.make_data_order(
            phone="0247000001",
            created_at=now,
            agent=self.agent,
        )
        self.make_data_order(
            phone="0247000002",
            created_at=now,
            agent=self.agent,
            payment_status=Transaction.Status.PENDING,
        )
        self.make_data_order(
            phone="0247000003",
            created_at=now,
            agent=self.agent,
            order_status=DataOrder.Status.FAILED,
        )
        self.make_data_order(
            phone="0247000004",
            created_at=now,
            agent=self.agent,
            refunded=True,
        )
        self.client.force_authenticate(self.agent)

        response = self.client.get("/accounts/customer-contacts/")

        self.assertEqual(response.data["summary"]["total"], 1)
        self.assertEqual(response.data["data"][0]["phone_number"], "0247000001")

    def test_admin_can_update_inactivity_days_but_customer_cannot(self):
        self.client.force_authenticate(self.admin)
        admin_response = self.client.patch(
            "/accounts/registration-fees/",
            {"customer_inactivity_days": 21},
            format="json",
        )

        self.assertEqual(admin_response.status_code, status.HTTP_200_OK)
        self.assertEqual(admin_response.data["data"]["customer_inactivity_days"], 21)

        self.client.force_authenticate(self.customer)
        customer_response = self.client.patch(
            "/accounts/registration-fees/",
            {"customer_inactivity_days": 30},
            format="json",
        )
        self.assertEqual(customer_response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(SiteSettings.get_settings().customer_inactivity_days, 21)

    def test_csv_export_contains_only_allowed_contact_fields(self):
        self.make_data_order(
            customer=self.customer,
            phone="0559999999",
            created_at=timezone.now(),
            agent=self.agent,
        )
        self.client.force_authenticate(self.agent)

        response = self.client.get(
            "/accounts/customer-contacts/?export=csv&activity=ALL"
        )
        content = response.content.decode("utf-8-sig")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("0241111111", content)
        self.assertNotIn(self.customer.username, content)
        self.assertNotIn(self.customer.email, content)

    def test_contact_only_exports_are_comma_separated_for_csv_and_word(self):
        self.make_data_order(
            phone="0247000101",
            created_at=timezone.now(),
            agent=self.agent,
        )
        self.make_data_order(
            phone="0247000102",
            created_at=timezone.now(),
            agent=self.agent,
        )
        self.client.force_authenticate(self.agent)

        csv_response = self.client.get(
            "/accounts/customer-contacts/?export=csv&scope=contacts"
        )
        word_response = self.client.get(
            "/accounts/customer-contacts/?export=word&scope=contacts"
        )

        csv_content = csv_response.content.decode("utf-8-sig").strip()
        word_content = word_response.content.decode("utf-8")
        self.assertEqual(csv_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            set(csv_content.split(",")),
            {"0247000101", "0247000102"},
        )
        self.assertEqual(word_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            word_response["Content-Type"],
            "application/msword; charset=utf-8",
        )
        self.assertTrue(
            "0247000101, 0247000102" in word_content
            or "0247000102, 0247000101" in word_content
        )
        self.assertNotIn("Total orders", word_content)

    def test_full_word_export_contains_contact_details(self):
        self.make_data_order(
            customer=self.customer,
            phone=self.customer.phone_number,
            created_at=timezone.now(),
            agent=self.agent,
        )
        self.client.force_authenticate(self.agent)

        response = self.client.get(
            "/accounts/customer-contacts/?export=word&scope=full"
        )
        content = response.content.decode("utf-8")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("Total orders", content)
        self.assertIn("0241111111", content)
        self.assertNotIn(self.customer.username, content)
        self.assertNotIn(self.customer.email, content)

    def test_customers_cannot_access_contact_report(self):
        self.client.force_authenticate(self.customer)

        response = self.client.get("/accounts/customer-contacts/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
