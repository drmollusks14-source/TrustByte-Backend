from datetime import datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal
from io import StringIO

from django.core.management import call_command

from django.utils import timezone
from rest_framework.test import APITestCase

from account.models import AgentProfile, Transaction, User
from data.models import DataPackage, Order as DataOrder

from .models import Target, TargetAchievement
from .views import _locked_achievement_queryset, _locked_target_queryset
from .recurrence import roll_over_due_targets


class TargetAdminApiTests(APITestCase):
    def setUp(self):
        self.admin = self.make_user("admin", User.Role.ADMIN)
        self.customer = self.make_user("customer", User.Role.CUSTOMER)
        self.store_customer = self.make_user("store_customer", User.Role.CUSTOMER)
        self.agent = self.make_user("agent", User.Role.AGENT)
        self.sub_agent = self.make_user("subagent", User.Role.SUB_AGENT)
        self.other_customer = self.make_user("other_customer", User.Role.CUSTOMER)

        self.agent_profile = AgentProfile.objects.create(
            user=self.agent,
            shop_name="Agent Shop",
            store_url="agent-shop",
        )
        AgentProfile.objects.create(
            user=self.sub_agent,
            shop_name="Sub Shop",
            store_url="sub-shop",
            parent_agent=self.agent_profile,
        )

        self.package = DataPackage.objects.create(
            network="MTN",
            size_gb=Decimal("2.00"),
            base_price_customer=Decimal("10.00"),
            base_price_agent=Decimal("8.00"),
            created_by=self.admin,
        )
        self.client.force_authenticate(self.admin)

    @staticmethod
    def make_user(name, role):
        sequence = User.objects.count() + 1
        return User.objects.create_user(
            username=name,
            email=f"{name}@example.com",
            phone_number=f"020{sequence:08d}",
            password="pass12345",
            role=role,
        )

    def make_target(self, **overrides):
        values = {
            "title": "Weekly sales race",
            "period_type": Target.PeriodType.WEEKLY,
            "start_at": timezone.now() - timedelta(hours=1),
            "audience_customers": True,
            "audience_agents": True,
            "audience_sub_agents": True,
            "include_data": True,
            "metric": Target.Metric.ORDER_COUNT,
            "threshold": Decimal("1.00"),
            "reward_type": Target.RewardType.CASH,
            "reward_cash_amount": Decimal("25.00"),
            "created_by": self.admin,
            "status": Target.Status.PUBLISHED,
            "published_at": timezone.now(),
        }
        values.update(overrides)
        return Target.objects.create(**values)

    def make_data_order(
        self,
        customer,
        *,
        agent=None,
        sub_agent=None,
        price="10.00",
        agent_profit="0.00",
        sub_profit="0.00",
    ):
        return DataOrder.objects.create(
            customer=customer,
            package=self.package,
            agent=agent,
            sub_agent=sub_agent,
            recipient_name=customer.username,
            recipient_phone=customer.phone_number,
            customer_price=Decimal(price),
            agent_base_price=Decimal("8.00"),
            sub_agent_base_price=Decimal("8.50"),
            agent_profit=Decimal(agent_profit),
            sub_agent_profit=Decimal(sub_profit),
            status=DataOrder.Status.COMPLETED,
            payment_status=Transaction.Status.COMPLETED,
        )

    def test_only_admins_can_access_target_management(self):
        self.client.force_authenticate(self.customer)
        response = self.client.get("/targets/admin/targets/")
        self.assertEqual(response.status_code, 403)

    def test_admin_can_hide_ended_and_cancelled_targets(self):
        current = self.make_target(title="Current target")
        self.make_target(
            title="Ended target",
            start_at=timezone.now() - timedelta(days=8),
        )
        self.make_target(
            title="Cancelled target",
            status=Target.Status.CANCELLED,
            cancelled_at=timezone.now(),
        )

        response = self.client.get(
            "/targets/admin/targets/?include_archived=false&page_size=100"
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            {row["id"] for row in response.data["data"]},
            {str(current.id)},
        )

    def test_create_draft_calculates_period_end_and_requires_data_scope(self):
        start = timezone.now().replace(microsecond=0)
        response = self.client.post(
            "/targets/admin/targets/",
            {
                "title": "Daily data goal",
                "period_type": "DAILY",
                "start_at": start.isoformat(),
                "audience_agents": True,
                "include_data": True,
                "metric": "DATA_VOLUME_GB",
                "threshold": "20.00",
                "reward_type": "DATA",
                "reward_data_package": str(self.package.id),
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        target = Target.objects.get(id=response.data["data"]["id"])
        self.assertEqual(target.status, Target.Status.DRAFT)
        self.assertEqual(target.end_at, target.start_at + timedelta(days=1))

        invalid = self.client.post(
            "/targets/admin/targets/",
            {
                "title": "Invalid data scope",
                "period_type": "DAILY",
                "start_at": start.isoformat(),
                "audience_agents": True,
                "include_data": False,
                "metric": "DATA_VOLUME_GB",
                "threshold": "20.00",
                "reward_type": "CASH",
                "reward_cash_amount": "10.00",
            },
            format="json",
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("include_data", invalid.data)

    def test_completed_order_threshold_accepts_whole_numbers_only(self):
        start = timezone.now().replace(microsecond=0)
        payload = {
            "title": "Twenty completed orders",
            "period_type": "WEEKLY",
            "start_at": start.isoformat(),
            "audience_agents": True,
            "include_data": True,
            "metric": Target.Metric.ORDER_COUNT,
            "threshold": "20",
            "reward_type": Target.RewardType.CASH,
            "reward_cash_amount": "10.00",
        }

        response = self.client.post(
            "/targets/admin/targets/",
            payload,
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["data"]["threshold"], "20.00")

        invalid = self.client.post(
            "/targets/admin/targets/",
            {**payload, "title": "Invalid fractional orders", "threshold": "20.50"},
            format="json",
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("threshold", invalid.data)

    def test_locking_querysets_only_lock_the_primary_rows(self):
        self.assertEqual(
            _locked_target_queryset().query.select_for_update_of,
            ("self",),
        )
        self.assertEqual(
            _locked_achievement_queryset().query.select_for_update_of,
            ("self",),
        )

    def test_main_site_customer_boundary_and_agent_hierarchy(self):
        self.make_data_order(self.customer)
        self.make_data_order(
            self.store_customer,
            agent=self.agent,
            agent_profit="2.00",
        )
        self.make_data_order(
            self.other_customer,
            agent=self.agent,
            sub_agent=self.sub_agent,
            agent_profit="1.00",
            sub_profit="1.50",
        )
        target = self.make_target()

        response = self.client.get(f"/targets/admin/targets/{target.id}/leaderboard/")
        self.assertEqual(response.status_code, 200, response.data)
        by_user = {
            row["username"]: row for row in response.data["data"]["leaderboard"]
        }
        self.assertEqual(by_user[self.agent.username]["progress"], "2.00")
        self.assertEqual(by_user[self.sub_agent.username]["progress"], "1.00")
        self.assertEqual(by_user[self.customer.username]["progress"], "1.00")
        self.assertNotIn(self.store_customer.username, by_user)
        self.assertNotIn(self.other_customer.username, by_user)
        self.assertEqual(response.data["data"]["qualified_count"], 3)

    def test_targets_use_completed_backend_records(self):
        self.make_data_order(self.customer)
        target = self.make_target(
            audience_agents=False,
            audience_sub_agents=False,
            threshold=Decimal("1.00"),
        )

        response = self.client.get(f"/targets/admin/targets/{target.id}/leaderboard/")
        row = response.data["data"]["leaderboard"][0]
        self.assertEqual(row["username"], self.customer.username)
        self.assertEqual(row["progress"], "1.00")
        self.assertTrue(row["qualified"])

    def test_revenue_excludes_seller_store_customer_spend(self):
        self.make_data_order(self.customer, price="10.00")
        self.make_data_order(
            self.store_customer,
            agent=self.agent,
            price="99.00",
            agent_profit="10.00",
        )
        target = self.make_target(
            audience_agents=False,
            audience_sub_agents=False,
            metric=Target.Metric.REVENUE,
            threshold=Decimal("5.00"),
        )

        response = self.client.get(f"/targets/admin/targets/{target.id}/leaderboard/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["data"]["leaderboard"]), 1)
        row = response.data["data"]["leaderboard"][0]
        self.assertEqual(row["username"], self.customer.username)
        self.assertEqual(row["progress"], "10.00")

    def test_data_volume_metric(self):
        self.make_data_order(self.customer)
        data_target = self.make_target(
            audience_agents=False,
            audience_sub_agents=False,
            metric=Target.Metric.DATA_VOLUME_GB,
            threshold=Decimal("2.00"),
        )
        data_response = self.client.get(
            f"/targets/admin/targets/{data_target.id}/leaderboard/"
        )
        self.assertEqual(
            data_response.data["data"]["leaderboard"][0]["progress"],
            "2.00",
        )

    def test_profit_credits_parent_agent_and_sub_agent_separately(self):
        self.make_data_order(
            self.store_customer,
            agent=self.agent,
            agent_profit="2.00",
        )
        self.make_data_order(
            self.other_customer,
            agent=self.agent,
            sub_agent=self.sub_agent,
            agent_profit="1.00",
            sub_profit="1.50",
        )
        target = self.make_target(
            audience_customers=False,
            metric=Target.Metric.PROFIT,
            threshold=Decimal("1.00"),
        )

        response = self.client.get(f"/targets/admin/targets/{target.id}/leaderboard/")
        by_user = {
            row["username"]: row for row in response.data["data"]["leaderboard"]
        }
        self.assertEqual(by_user[self.agent.username]["progress"], "3.00")
        self.assertEqual(by_user[self.sub_agent.username]["progress"], "1.50")

    def test_reward_queue_can_be_fulfilled_and_reopened(self):
        self.make_data_order(self.customer)
        target = self.make_target(audience_agents=False, audience_sub_agents=False)

        rewards = self.client.get(f"/targets/admin/targets/{target.id}/rewards/")
        self.assertEqual(rewards.status_code, 200)
        self.assertEqual(rewards.data["count"], 1)
        achievement_id = rewards.data["data"][0]["id"]

        fulfilled = self.client.patch(
            f"/targets/admin/rewards/{achievement_id}/",
            {
                "reward_status": "FULFILLED",
                "fulfillment_reference": "MOMO-123",
                "fulfillment_notes": "Paid by mobile money",
            },
            format="json",
        )
        self.assertEqual(fulfilled.status_code, 200, fulfilled.data)
        achievement = TargetAchievement.objects.get(id=achievement_id)
        self.assertEqual(achievement.reward_status, TargetAchievement.RewardStatus.FULFILLED)
        self.assertEqual(achievement.fulfilled_by, self.admin)

        reopened = self.client.patch(
            f"/targets/admin/rewards/{achievement_id}/",
            {"reward_status": "PENDING"},
            format="json",
        )
        self.assertEqual(reopened.status_code, 200)
        achievement.refresh_from_db()
        self.assertIsNone(achievement.fulfilled_at)
        self.assertIsNone(achievement.fulfilled_by)

    def test_refunded_order_is_removed_from_pending_qualifiers(self):
        order = self.make_data_order(self.customer)
        target = self.make_target(audience_agents=False, audience_sub_agents=False)
        self.client.get(f"/targets/admin/targets/{target.id}/leaderboard/")
        achievement = TargetAchievement.objects.get(target=target, user=self.customer)
        self.assertTrue(achievement.is_qualified)

        order.refunded_at = timezone.now()
        order.save(update_fields=["refunded_at"])
        refreshed = self.client.get(f"/targets/admin/targets/{target.id}/leaderboard/")
        self.assertEqual(refreshed.data["data"]["leaderboard"], [])
        achievement.refresh_from_db()
        self.assertFalse(achievement.is_qualified)

    def test_leaderboard_never_returns_more_than_twenty_participants(self):
        target = self.make_target(audience_agents=False, audience_sub_agents=False)
        for index in range(21):
            user = self.make_user(f"rank{index}", User.Role.CUSTOMER)
            self.make_data_order(user, price=str(10 + index))

        response = self.client.get(f"/targets/admin/targets/{target.id}/leaderboard/")
        self.assertEqual(len(response.data["data"]["leaderboard"]), 20)
        self.assertEqual(response.data["data"]["leaderboard_limit"], 20)
        self.assertEqual(response.data["data"]["participants_with_progress"], 21)

    def test_published_targets_are_locked_for_rule_edits(self):
        target = self.make_target()
        response = self.client.patch(
            f"/targets/admin/targets/{target.id}/",
            {"threshold": "99.00"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        target.refresh_from_db()
        self.assertEqual(target.threshold, Decimal("1.00"))

    def test_weekly_rollover_keeps_rewards_and_starts_fresh_at_the_boundary(self):
        target = self.make_target(start_at=timezone.now() - timedelta(days=7))
        self.assertTrue(target.repeat)
        for customer in (self.customer, self.other_customer):
            order = self.make_data_order(customer)
            DataOrder.objects.filter(pk=order.pk).update(created_at=target.end_at - timedelta(seconds=1))
        fulfilled = TargetAchievement.objects.create(
            target=target, user=self.customer, participant_role=self.customer.role, progress=Decimal("1.00"),
            is_qualified=True, reward_status=TargetAchievement.RewardStatus.FULFILLED,
            fulfillment_reference="old-reward", fulfilled_by=self.admin,
        )

        call_command("roll_over_targets", stdout=StringIO())
        call_command("roll_over_targets", stdout=StringIO())

        successor = Target.objects.get(previous_period=target)
        self.assertEqual(successor.start_at, target.end_at)
        self.assertEqual(successor.end_at, target.end_at + timedelta(days=7))
        self.assertEqual(successor.threshold, target.threshold)
        self.assertEqual(successor.reward_cash_amount, target.reward_cash_amount)
        self.assertEqual(successor.phase, "ACTIVE")
        self.assertFalse(successor.achievements.exists())
        fulfilled.refresh_from_db()
        self.assertEqual(fulfilled.reward_status, TargetAchievement.RewardStatus.FULFILLED)
        self.assertEqual(fulfilled.fulfillment_reference, "old-reward")
        self.assertTrue(target.achievements.get(user=self.other_customer).is_qualified)

        self.client.force_authenticate(self.customer)
        current = self.client.get("/targets/me/targets/?scope=current").data["data"]
        past = self.client.get("/targets/me/targets/?scope=past").data["data"]
        self.assertEqual([row["target"]["id"] for row in current], [str(successor.pk)])
        self.assertEqual(current[0]["my_progress"]["progress"], "0.00")
        self.assertEqual([row["target"]["id"] for row in past], [str(target.pk)])
        self.assertEqual(past[0]["my_progress"]["reward_status"], "FULFILLED")

    def test_admin_can_stop_repeating_without_cancelling_the_period(self):
        target = self.make_target()
        response = self.client.patch(f"/targets/admin/targets/{target.pk}/", {"repeat": False}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["data"]["repeat"])
        target.refresh_from_db()
        self.assertEqual(target.status, Target.Status.PUBLISHED)
        self.assertEqual(roll_over_due_targets(now=target.end_at), 0)

    def test_monthly_rollover_keeps_the_original_day_and_skips_elapsed_cycles(self):
        def date(month, day):
            return datetime(2024, month, day, tzinfo=datetime_timezone.utc)

        target = self.make_target(start_at=date(1, 31), period_type=Target.PeriodType.MONTHLY)
        self.assertEqual(target.end_at, date(2, 29))
        self.assertEqual(roll_over_due_targets(now=date(4, 15)), 1)
        successor = Target.objects.get(previous_period=target)
        self.assertEqual((successor.start_at, successor.end_at), (date(3, 31), date(4, 30)))
        self.assertEqual(roll_over_due_targets(now=date(4, 30)), 1)
        self.assertEqual(Target.objects.get(previous_period=successor).end_at, date(5, 31))

    def test_admin_can_publish_then_cancel_a_draft(self):
        target = self.make_target(status=Target.Status.DRAFT, published_at=None)

        published = self.client.post(
            f"/targets/admin/targets/{target.id}/publish/",
            format="json",
        )
        self.assertEqual(published.status_code, 200, published.data)
        target.refresh_from_db()
        self.assertEqual(target.status, Target.Status.PUBLISHED)
        self.assertIsNotNone(target.published_at)

        cancelled = self.client.post(
            f"/targets/admin/targets/{target.id}/cancel/",
            format="json",
        )
        self.assertEqual(cancelled.status_code, 200, cancelled.data)
        target.refresh_from_db()
        self.assertEqual(target.status, Target.Status.CANCELLED)
        self.assertIsNotNone(target.cancelled_at)

    def test_participant_pages_require_an_eligible_authenticated_role(self):
        self.client.force_authenticate(user=None)
        anonymous = self.client.get("/targets/me/dashboard/")
        self.assertEqual(anonymous.status_code, 401)

        self.client.force_authenticate(self.admin)
        admin = self.client.get("/targets/me/dashboard/")
        self.assertEqual(admin.status_code, 403)

    def test_participant_list_only_returns_targets_for_the_users_role(self):
        customer_target = self.make_target(
            title="Customer sprint",
            audience_agents=False,
            audience_sub_agents=False,
        )
        self.make_target(
            title="Agent sprint",
            audience_customers=False,
            audience_agents=True,
            audience_sub_agents=False,
        )

        self.client.force_authenticate(self.customer)
        response = self.client.get("/targets/me/targets/?scope=current")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["data"][0]["target"]["id"], str(customer_target.id))

    def test_participant_detail_returns_top_ten_and_the_viewers_gap(self):
        target = self.make_target(
            audience_agents=False,
            audience_sub_agents=False,
            threshold=Decimal("50.00"),
        )
        self.make_data_order(self.customer)
        for score in range(2, 12):
            participant = self.make_user(f"leader{score}", User.Role.CUSTOMER)
            for _ in range(score):
                self.make_data_order(participant)

        self.client.force_authenticate(self.customer)
        response = self.client.get(f"/targets/me/targets/{target.id}/")

        self.assertEqual(response.status_code, 200, response.data)
        payload = response.data["data"]
        self.assertEqual(len(payload["leaderboard"]), 10)
        self.assertEqual(payload["leaderboard_limit"], 10)
        self.assertEqual(payload["my_progress"]["progress"], "1.00")
        self.assertEqual(payload["my_progress"]["rank"], 11)
        self.assertFalse(payload["my_progress"]["is_on_leaderboard"])
        self.assertEqual(payload["my_progress"]["gap_to_leaderboard"], "2.00")
        self.assertNotIn("email", payload["leaderboard"][0])
        self.assertNotIn("phone_number", payload["leaderboard"][0])
        self.assertNotIn("user_id", payload["leaderboard"][0])

    def test_participant_detail_marks_the_current_user_and_exposes_reward_state(self):
        target = self.make_target(
            audience_agents=False,
            audience_sub_agents=False,
            threshold=Decimal("1.00"),
        )
        self.make_data_order(self.customer)

        self.client.force_authenticate(self.customer)
        response = self.client.get(f"/targets/me/targets/{target.id}/")

        self.assertEqual(response.status_code, 200, response.data)
        payload = response.data["data"]
        self.assertEqual(payload["my_progress"]["rank"], 1)
        self.assertTrue(payload["my_progress"]["is_on_leaderboard"])
        self.assertEqual(payload["my_progress"]["gap_to_leaderboard"], "0.00")
        self.assertEqual(payload["my_progress"]["reward_status"], "PENDING")
        self.assertTrue(payload["leaderboard"][0]["is_current_user"])

    def test_agent_participant_progress_includes_their_sub_agent_tree(self):
        self.make_data_order(self.store_customer, agent=self.agent)
        self.make_data_order(
            self.other_customer,
            agent=self.agent,
            sub_agent=self.sub_agent,
        )
        target = self.make_target(
            audience_customers=False,
            audience_agents=True,
            audience_sub_agents=False,
            threshold=Decimal("5.00"),
        )

        self.client.force_authenticate(self.agent)
        response = self.client.get(f"/targets/me/targets/{target.id}/")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["my_progress"]["progress"], "2.00")
