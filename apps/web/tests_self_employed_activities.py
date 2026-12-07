"""
Вид деятельности самозанятого вместо категории (перечень бизнеса 07.12.2026, Б-31.10-5, В20) и команда create_staff.
"""
from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.campaigns.models import Campaign
from apps.campaigns.testing import CARD_FIELDS
from apps.campaigns.validation import moderation_error, moderation_missing
from apps.platforms.models import Category, SelfEmployedActivity
from apps.profiles.models import AdvertiserProfile
from apps.registration.services import REGISTRATION_REVIEWERS_GROUP
from apps.users.models import User
from apps.web.forms import CampaignForm


def _user(email, role=User.Role.ADVERTISER, **extra):
    return User.objects.create_user(email=email, password="pass1234", role=role, status=User.Status.ACTIVE, **extra)


def _self_employed(user):
    AdvertiserProfile.objects.filter(user=user).update(category=AdvertiserProfile.Category.SELF_EMPLOYED)
    user.refresh_from_db()
    return user


class ActivityListTest(TestCase):
    def test_list_loaded_in_business_order_without_duplicate(self):
        names = list(SelfEmployedActivity.objects.values_list("name", flat=True))
        self.assertEqual(len(names), 72)
        self.assertEqual(len(set(names)), 72)
        self.assertEqual(names[0], "Создание контента в сфере дизайна, мультимедиа и искусства")
        self.assertEqual(names[3], "Деятельность в соцсетях (SMM, PR, реклама)")
        self.assertIn("Курьерская доставка (кроме грузоперевозок)", names)
        self.assertFalse([n for n in names if n.endswith(".")])


class SelfEmployedCampaignTest(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.adv = _self_employed(_user("se@test.com", is_demo=True))  # демо — без проверки аккаунта и лимита
        self.legal = _user("legal@test.com", is_demo=True)
        AdvertiserProfile.objects.filter(user=self.legal).update(category=AdvertiserProfile.Category.LEGAL_ENTITY)
        self.activity = SelfEmployedActivity.objects.get(name="Деятельность в соцсетях (SMM, PR, реклама)")
        self.category = Category.objects.create(name="Тест-категория", slug="test-cat")

    def _campaign(self, advertiser, **extra):
        return Campaign.objects.create(
            advertiser=advertiser, name="Кампания", payment_type=Campaign.PaymentType.FIXED,
            fixed_price=Decimal("150000"), budget=Decimal("1500000"),
            start_date=self.today, end_date=self.today + timedelta(days=40),
            **{"status": Campaign.Status.DRAFT, **CARD_FIELDS, **extra},
        )

    def _form_data(self, **extra):
        return {
            "name": "Кампания", "payment_type": "fixed", "fixed_price": "150000", "budget": "1500000",
            "start_date": self.today.isoformat(), "end_date": (self.today + timedelta(days=40)).isoformat(),
            "min_subscribers": "0", "max_bloggers": "0", **CARD_FIELDS, **extra,
        }

    # ── Модерация ────────────────────────────────────────────────────────────

    def test_self_employed_without_activity_not_submitted(self):
        campaign = self._campaign(self.adv)
        self.assertIn("вид деятельности", moderation_error(campaign))
        self.assertIn("вид деятельности из перечня для самозанятых", moderation_missing(campaign))
        self.client.force_login(self.adv)
        self.client.post(reverse("web:campaign_submit", kwargs={"pk": campaign.pk}))
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.DRAFT)

        api = APIClient()
        api.force_authenticate(self.adv)
        r = api.post(f"/api/v1/campaigns/{campaign.pk}/submit_for_moderation/")
        self.assertEqual(r.status_code, 400)

        Campaign.objects.filter(pk=campaign.pk).update(activity=self.activity)
        campaign.refresh_from_db()
        self.assertIsNone(moderation_error(campaign))
        self.client.post(reverse("web:campaign_submit", kwargs={"pk": campaign.pk}))
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.MODERATION)

    def test_legal_entity_submits_without_activity(self):
        campaign = self._campaign(self.legal)
        self.assertIsNone(moderation_error(campaign))
        self.assertNotIn("вид деятельности из перечня для самозанятых", moderation_missing(campaign))

    def test_old_approved_campaign_stays_active(self):
        campaign = self._campaign(self.adv, status=Campaign.Status.ACTIVE, category=self.category)
        self.client.force_login(_user("bl@test.com", User.Role.BLOGGER))
        self.assertEqual(self.client.get(reverse("web:campaign_detail", kwargs={"pk": campaign.pk})).status_code, 200)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.ACTIVE)

    # ── Веб-форма ────────────────────────────────────────────────────────────

    def test_form_shows_activity_instead_of_category(self):
        self.client.force_login(self.adv)
        html = self.client.get(reverse("web:campaign_create")).content.decode()
        self.assertIn('name="activity"', html)
        self.assertIn('id="activity-search"', html)
        self.assertNotIn('name="category"', html)
        first = html.index("Создание контента в сфере дизайна")
        self.assertLess(first, html.index("Сбор и сдача цист артемии"))

        self.client.force_login(self.legal)
        html = self.client.get(reverse("web:campaign_create")).content.decode()
        self.assertIn('name="category"', html)
        self.assertNotIn('name="activity"', html)

    def test_create_saves_activity_and_drops_category(self):
        self.client.force_login(self.adv)
        self.client.post(reverse("web:campaign_create"), self._form_data(
            name="Новая", activity=self.activity.pk, category=self.category.pk))
        campaign = Campaign.objects.get(name="Новая")
        self.assertEqual(campaign.activity, self.activity)
        self.assertIsNone(campaign.category)

    def test_legal_entity_cannot_set_activity(self):
        self.client.force_login(self.legal)
        self.client.post(reverse("web:campaign_create"), self._form_data(
            name="Юр", activity=self.activity.pk, category=self.category.pk))
        campaign = Campaign.objects.get(name="Юр")
        self.assertIsNone(campaign.activity)
        self.assertEqual(campaign.category, self.category)

    def test_paused_edit_requires_activity_and_clears_category(self):
        campaign = self._campaign(self.adv, status=Campaign.Status.PAUSED, category=self.category)
        form = CampaignForm(instance=campaign, data=self._form_data())
        self.assertFalse(form.is_valid())
        self.assertIn("activity", form.errors)

        form = CampaignForm(instance=campaign, data=self._form_data(activity=self.activity.pk))
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        campaign.refresh_from_db()
        self.assertEqual(campaign.activity, self.activity)
        self.assertIsNone(campaign.category)

    def test_inactive_activity_hidden_but_kept_on_edit(self):
        campaign = self._campaign(self.adv, activity=self.activity)
        SelfEmployedActivity.objects.filter(pk=self.activity.pk).update(is_active=False)
        form = CampaignForm(instance=campaign, data=self._form_data(activity=self.activity.pk))
        self.assertTrue(form.is_valid(), form.errors)
        new = CampaignForm(instance=Campaign(advertiser=self.adv), data=self._form_data(activity=self.activity.pk))
        self.assertFalse(new.is_valid())
        self.assertIn("activity", new.errors)

    # ── API ──────────────────────────────────────────────────────────────────

    def test_api_rules(self):
        api = APIClient()
        api.force_authenticate(self.adv)
        payload = {"name": "API", "payment_type": "fixed", "fixed_price": "150000", "budget": "1500000", **CARD_FIELDS}
        r = api.post("/api/v1/campaigns/", {**payload, "category": self.category.pk}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("category", r.json())
        r = api.post("/api/v1/campaigns/", {**payload, "activity": self.activity.pk}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        campaign = Campaign.objects.get(name="API")
        self.assertEqual(campaign.activity, self.activity)
        detail = api.get(f"/api/v1/campaigns/{campaign.pk}/").json()
        self.assertEqual(detail["activity_name"], self.activity.name)

        Campaign.objects.filter(pk=campaign.pk).update(status=Campaign.Status.PAUSED, activity=None,
                                                       start_date=self.today,
                                                       end_date=self.today + timedelta(days=40))
        r = api.patch(f"/api/v1/campaigns/{campaign.pk}/", {"description": "Новое"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("activity", r.json())

        api.force_authenticate(self.legal)
        r = api.post("/api/v1/campaigns/", {**payload, "name": "Юр", "activity": self.activity.pk}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("activity", r.json())

    # ── Правки модератора ───────────────────────────────────────────────────

    def test_moderator_proposes_activity_change(self):
        from apps.campaigns.models import CampaignEditProposal
        from apps.web.campaign_proposals import describe_changes, form_data_from_campaign

        campaign = self._campaign(self.adv, activity=self.activity, status=Campaign.Status.MODERATION)
        other = SelfEmployedActivity.objects.get(name="Подбор кадров и HR-услуги")
        data = form_data_from_campaign(campaign)
        payload = {k: data.getlist(k) for k in data}
        payload.update(activity=str(other.pk), proposal_comment="Вид деятельности — подбор кадров")
        self.client.force_login(_user("staff@test.com", is_staff=True))
        self.client.post(reverse("web:admin_campaign_propose", args=[campaign.pk]), payload)
        proposal = CampaignEditProposal.objects.get(campaign=campaign)
        self.assertEqual(describe_changes(proposal), [("Вид деятельности", self.activity.name, other.name)])

    # ── Показ ────────────────────────────────────────────────────────────────

    def test_activity_visible_to_moderator_and_blogger(self):
        campaign = self._campaign(self.adv, activity=self.activity, status=Campaign.Status.MODERATION)
        self.client.force_login(_user("staff@test.com", is_staff=True))
        html = self.client.get(reverse("web:admin_campaign_detail", kwargs={"pk": campaign.pk})).content.decode()
        self.assertIn("Вид деятельности", html)
        self.assertIn(self.activity.name, html)

        Campaign.objects.filter(pk=campaign.pk).update(status=Campaign.Status.ACTIVE)
        self.client.force_login(_user("bl@test.com", User.Role.BLOGGER))
        html = self.client.get(reverse("web:campaign_detail", kwargs={"pk": campaign.pk})).content.decode()
        self.assertIn(self.activity.name, html)
        html = self.client.get(reverse("web:campaign_list")).content.decode()
        self.assertIn(self.activity.name, html)


class CreateStaffCommandTest(TestCase):
    def _run(self, *args):
        out = StringIO()
        call_command("create_staff", *args, stdout=out)
        return out.getvalue()

    def _password(self, output):
        line = next(line for line in output.splitlines() if "Пароль (показан один раз)" in line)
        return line.rsplit(": ", 1)[1].strip()

    def test_new_staff_can_log_in(self):
        output = self._run("Boss@Company.uz")
        user = User.objects.get(email="boss@company.uz")
        self.assertTrue(user.is_staff)
        self.assertFalse(user.is_demo)
        self.assertFalse(user.is_superuser)
        self.assertTrue(user.is_email_confirmed)
        self.assertEqual(user.status, User.Status.ACTIVE)
        self.assertTrue(user.groups.filter(name=REGISTRATION_REVIEWERS_GROUP).exists())
        password = self._password(output)
        self.assertTrue(self.client.login(email="boss@company.uz", password=password))

    def test_rerun_keeps_password_and_adds_flags(self):
        password = self._password(self._run("boss@company.uz"))
        output = self._run("boss@company.uz", "--superuser", "--it-team")
        self.assertNotIn("Пароль (показан один раз)", output)
        user = User.objects.get(email="boss@company.uz")
        self.assertTrue(user.check_password(password))
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.groups.filter(name="IT Team").exists())

    def test_reset_password_clears_login_lock(self):
        self._run("boss@company.uz")
        User.objects.filter(email="boss@company.uz").update(
            login_attempts=5, blocked_until=timezone.now() + timedelta(minutes=15))
        password = self._password(self._run("boss@company.uz", "--reset-password"))
        user = User.objects.get(email="boss@company.uz")
        self.assertTrue(user.check_password(password))
        self.assertEqual((user.login_attempts, user.blocked_until), (0, None))

    def test_refuses_advertiser_and_blocked_staff(self):
        adv = _user("adv@company.uz")
        with self.assertRaises(CommandError):
            self._run("adv@company.uz")
        adv.refresh_from_db()
        self.assertFalse(adv.is_staff)

        _user("old@company.uz", is_staff=True)
        User.objects.filter(email="old@company.uz").update(status=User.Status.BLOCKED)
        with self.assertRaises(CommandError):
            self._run("old@company.uz")
