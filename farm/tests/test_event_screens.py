"""The event screens: deaths, quarantine, release, void (step 26c2)."""

from datetime import timedelta

from django.urls import reverse

from common.dates import today
from common.errors import NotFound
from farm import selectors, services
from farm.models import Batch, BirdMovement, MortalityRecord, QuarantineEvent
from farm.shapes import (
    BATCH_STATUS_CHOICES,
    CAUSE_CATEGORY_CHOICES,
    NEW_BATCH_STATUS_CHOICES,
    BatchStatus,
    BirdMovementType,
    CauseCategory,
    QuarantineEventType,
)
from farm.tests.test_screens import ScreenCase


class FixedListsAreDefinedOnceTests(ScreenCase):
    """The model uses the very classes of shapes.py, so no list is written twice."""

    def test_the_model_uses_the_shapes_classes(self):
        self.assertIs(Batch.Status, BatchStatus)
        self.assertIs(BirdMovement.Type, BirdMovementType)
        self.assertIs(MortalityRecord.CauseCategory, CauseCategory)
        self.assertIs(QuarantineEvent.Type, QuarantineEventType)

    def test_the_screen_lists_come_from_those_classes(self):
        self.assertEqual(BATCH_STATUS_CHOICES, tuple(BatchStatus.choices))
        self.assertEqual(CAUSE_CATEGORY_CHOICES, tuple(CauseCategory.choices))
        self.assertEqual(
            [v for v, _ in NEW_BATCH_STATUS_CHOICES], ["ACTIVE", "PLANNED"]
        )


class EventScreenCase(ScreenCase):
    def urls(self):
        b = self.batch.pk
        incident = services.quarantine_stock(b, 10, "coughing", self.manager)
        record = services.record_mortality(b, 3, None, self.manager)
        self.incident, self.record = incident, record
        return {
            "mortality_new": reverse("farm:mortality_new", args=[b]),
            "quarantine_new": reverse("farm:quarantine_new", args=[b]),
            "quarantine_release": reverse("farm:quarantine_release", args=[incident.pk]),
        }


class WhoMayUseTheEventPagesTests(EventScreenCase):
    def test_who_gets_which_page(self):
        urls = self.urls()
        expected = {
            self.manager: (200, 200, 200),
            self.admin: (200, 200, 200),
            self.staff: (200, 200, 403),  # Farm Staff may record and quarantine, not release
            self.sales: (403, 403, 403),
            self.viewer: (403, 403, 403),
            self.accountant: (403, 403, 403),
        }
        for user, codes in expected.items():
            self.login(user)
            for name, code in zip(("mortality_new", "quarantine_new", "quarantine_release"), codes):
                with self.subTest(user=user.username, page=name):
                    self.assertEqual(self.client.get(urls[name]).status_code, code)

    def test_a_visitor_is_sent_to_sign_in(self):
        for name, url in self.urls().items():
            self.assertEqual(self.client.get(url).status_code, 302)
        void = reverse("farm:mortality_void", args=[self.record.pk])
        self.assertEqual(self.client.post(void, {"reason": "typo"}).status_code, 302)

    def test_missing_records_are_the_404_page(self):
        self.login(self.manager)
        self.assertEqual(self.client.get(reverse("farm:mortality_new", args=[9999])).status_code, 404)
        self.assertEqual(self.client.get(reverse("farm:quarantine_new", args=[9999])).status_code, 404)
        self.assertEqual(self.client.get(reverse("farm:quarantine_release", args=[9999])).status_code, 404)
        self.assertEqual(
            self.client.post(reverse("farm:mortality_void", args=[9999]), {"reason": "typo"}).status_code, 404
        )

    def test_a_release_page_for_an_event_that_is_not_a_start_is_404(self):
        self.urls()
        release = services.release_quarantine(self.incident.pk, 2, self.manager)
        self.login(self.manager)
        self.assertEqual(self.client.get(reverse("farm:quarantine_release", args=[release.pk])).status_code, 404)

    def test_the_buttons_follow_the_permissions(self):
        self.urls()
        page = reverse("farm:batch_detail", args=[self.batch.pk])
        self.login(self.manager)
        body = self.client.get(page)
        for text in ("Record deaths", "Start quarantine", "Release birds", 'name="reason"'):
            self.assertContains(body, text)
        self.login(self.staff)
        body = self.client.get(page)
        self.assertContains(body, "Record deaths")
        self.assertContains(body, "Start quarantine")
        self.assertNotContains(body, "Release birds")
        self.assertNotContains(body, 'name="reason"')
        self.login(self.viewer)
        body = self.client.get(page)
        for text in ("Record deaths", "Start quarantine", "Release birds", 'name="reason"'):
            self.assertNotContains(body, text)

    def test_posts_without_permission_change_nothing(self):
        urls = self.urls()
        before = selectors.available_quantity(self.batch.pk)
        self.login(self.staff)
        self.assertEqual(self.client.post(urls["quarantine_release"], {"quantity": "5"}).status_code, 403)
        self.assertEqual(
            self.client.post(reverse("farm:mortality_void", args=[self.record.pk]), {"reason": "typo"}).status_code, 403
        )
        self.login(self.viewer)
        self.assertEqual(self.client.post(urls["mortality_new"], {"quantity": "5"}).status_code, 403)
        self.assertEqual(selectors.available_quantity(self.batch.pk), before)
        self.record.refresh_from_db()
        self.assertEqual(self.record.status, "POSTED")


class RecordDeathsTests(EventScreenCase):
    def test_a_normal_death_and_the_page_it_returns_to(self):
        self.login(self.manager)
        url = reverse("farm:mortality_new", args=[self.batch.pk])
        page = self.client.get(url)
        self.assertContains(page, 'name="request_key"')
        response = self.client.post(
            url, {"quantity": "7", "cause_category": "HEAT", "cause": "hot week", "date": "",
                  "request_key": str(page.context["form"]["request_key"].value())}
        )
        self.assertRedirects(response, reverse("farm:batch_detail", args=[self.batch.pk]))
        record = MortalityRecord.objects.get(quantity=7)
        self.assertEqual((record.cause_category, record.cause), ("HEAT", "hot week"))
        self.assertEqual(selectors.live_quantity(self.batch.pk), 493)

    def test_sending_it_twice_records_it_once(self):
        self.login(self.manager)
        url = reverse("farm:mortality_new", args=[self.batch.pk])
        key = str(self.client.get(url).context["form"]["request_key"].value())
        data = {"quantity": "7", "cause_category": "UNKNOWN", "cause": "", "date": "", "request_key": key}
        self.client.post(url, data)
        self.client.post(url, data)
        self.assertEqual(MortalityRecord.objects.filter(quantity=7).count(), 1)

    def test_from_quarantine_lists_only_open_incidents_of_this_batch(self):
        done = services.quarantine_stock(self.batch.pk, 4, "all gone", self.manager)
        services.release_quarantine(done.pk, 4, self.manager)
        other = services.create_batch(self.product.pk, "B-OTH", 50, today(), self.manager)
        services.quarantine_stock(other.pk, 5, "elsewhere", self.manager)
        urls = self.urls()
        self.login(self.manager)
        page = self.client.get(urls["mortality_new"])
        self.assertContains(page, "coughing")
        self.assertNotContains(page, "all gone")
        self.assertNotContains(page, "elsewhere")

    def test_a_death_from_quarantine_takes_birds_out_of_that_incident(self):
        urls = self.urls()
        self.login(self.manager)
        response = self.client.post(
            urls["mortality_new"],
            {"quantity": "4", "cause_category": "DISEASE", "cause": "", "date": "",
             "from_quarantine": str(self.incident.pk), "request_key": "11111111-1111-4111-8111-111111111111"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(selectors.quarantine_remaining(self.incident.pk), 6)
        self.assertEqual(selectors.get_quarantine_incident(self.incident.pk).died, 4)

    def test_more_than_the_incident_holds_is_refused_in_words(self):
        urls = self.urls()
        self.login(self.manager)
        response = self.client.post(
            urls["mortality_new"],
            {"quantity": "11", "cause_category": "DISEASE", "date": "",
             "from_quarantine": str(self.incident.pk), "request_key": "22222222-2222-4222-8222-222222222222"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "alert")
        self.assertEqual(selectors.quarantine_remaining(self.incident.pk), 10)

    def test_wrong_shapes_are_stopped(self):
        urls = self.urls()
        self.login(self.manager)
        for data in (
            {"quantity": "0", "cause_category": "HEAT"},
            {"quantity": "5", "cause_category": "NOPE"},
            {"quantity": "5", "cause_category": "HEAT", "date": "x"},
            {"quantity": "5", "cause_category": "HEAT", "from_quarantine": "99999"},
        ):
            with self.subTest(data=data):
                data["request_key"] = "33333333-3333-4333-8333-333333333333"
                self.assertEqual(self.client.post(urls["mortality_new"], data).status_code, 200)
        self.assertEqual(MortalityRecord.objects.count(), 1)  # only the setup one

    def test_a_date_too_far_back_is_shown_under_the_date(self):
        urls = self.urls()
        self.login(self.manager)
        old = (today() - timedelta(days=60)).isoformat()
        response = self.client.post(
            urls["mortality_new"],
            {"quantity": "1", "cause_category": "HEAT", "date": old, "request_key": "44444444-4444-4444-8444-444444444444"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "errorlist")


class QuarantineScreenTests(EventScreenCase):
    def test_start_and_release(self):
        urls = self.urls()
        self.login(self.staff)
        response = self.client.post(
            urls["quarantine_new"],
            {"quantity": "8", "reason": "sneezing", "date": "", "request_key": "55555555-5555-4555-8555-555555555555"},
        )
        self.assertRedirects(response, reverse("farm:batch_detail", args=[self.batch.pk]))
        self.assertEqual(selectors.quarantined_quantity(self.batch.pk), 18)
        self.login(self.manager)
        page = self.client.get(urls["quarantine_release"])
        self.assertContains(page, "10 of the 10 birds")
        response = self.client.post(
            urls["quarantine_release"],
            {"quantity": "6", "date": "", "request_key": "66666666-6666-4666-8666-666666666666"},
        )
        self.assertRedirects(response, reverse("farm:batch_detail", args=[self.batch.pk]))
        self.assertEqual(selectors.quarantine_remaining(self.incident.pk), 4)

    def test_quarantining_more_than_available_or_releasing_more_than_held_is_refused(self):
        urls = self.urls()
        self.login(self.manager)
        response = self.client.post(
            urls["quarantine_new"],
            {"quantity": "9999", "reason": "too many", "date": "", "request_key": "77777777-7777-4777-8777-777777777777"},
        )
        self.assertEqual(response.status_code, 200)
        response = self.client.post(
            urls["quarantine_release"],
            {"quantity": "11", "date": "", "request_key": "88888888-8888-4888-8888-888888888888"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(selectors.quarantine_remaining(self.incident.pk), 10)

    def test_a_blank_reason_and_a_repeat_post(self):
        urls = self.urls()
        self.login(self.manager)
        data = {"quantity": "2", "reason": "", "date": "", "request_key": "99999999-9999-4999-8999-999999999999"}
        self.assertEqual(self.client.post(urls["quarantine_new"], data).status_code, 200)
        data["reason"] = "cough"
        self.client.post(urls["quarantine_new"], data)
        self.client.post(urls["quarantine_new"], data)
        self.assertEqual(selectors.quarantined_quantity(self.batch.pk), 12)


class VoidDeathsTests(EventScreenCase):
    def test_void_comes_back_to_the_batch_page(self):
        self.urls()
        self.login(self.manager)
        url = reverse("farm:mortality_void", args=[self.record.pk])
        response = self.client.post(url, {"reason": "typed twice"})
        self.assertRedirects(response, reverse("farm:batch_detail", args=[self.batch.pk]))
        self.record.refresh_from_db()
        self.assertEqual((self.record.status, self.record.void_reason), ("VOIDED", "typed twice"))

    def test_a_refusal_is_shown_as_a_message_on_the_page(self):
        self.urls()
        self.login(self.manager)
        url = reverse("farm:mortality_void", args=[self.record.pk])
        self.client.post(url, {"reason": "typed twice"})
        response = self.client.post(url, {"reason": "again"}, follow=True)
        self.assertContains(response, "already")
        short = self.client.post(url, {"reason": ""}, follow=True)
        self.assertEqual(short.status_code, 200)

    def test_only_a_post_is_allowed(self):
        self.urls()
        self.login(self.manager)
        self.assertEqual(self.client.get(reverse("farm:mortality_void", args=[self.record.pk])).status_code, 405)

    def test_a_death_from_quarantine_shows_the_button_and_the_service_refuses(self):
        urls = self.urls()
        died = services.record_mortality(
            self.batch.pk, 2, None, self.manager, from_quarantine_id=self.incident.pk
        )
        self.login(self.manager)
        page = self.client.get(reverse("farm:batch_detail", args=[self.batch.pk])).content.decode()
        # the screen does not copy the service's rule: it offers the button
        self.assertIn(reverse("farm:mortality_void", args=[died.pk]), page)
        self.assertIn(reverse("farm:mortality_void", args=[self.record.pk]), page)
        response = self.client.post(reverse("farm:mortality_void", args=[died.pk]), {"reason": "oops"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "cannot be voided")
        died.refresh_from_db()
        self.assertEqual(died.status, "POSTED")

    def test_a_voided_death_has_no_button(self):
        self.urls()
        services.void_mortality(self.record.pk, "typed twice", self.manager)
        self.login(self.manager)
        page = self.client.get(reverse("farm:batch_detail", args=[self.batch.pk])).content.decode()
        self.assertNotIn(reverse("farm:mortality_void", args=[self.record.pk]), page)


class NewSelectorTests(EventScreenCase):
    def test_get_mortality_and_open_incidents(self):
        self.urls()
        row = selectors.get_mortality(self.record.pk)
        self.assertEqual((row.batch_id, row.quantity, row.from_quarantine), (self.batch.pk, 3, False))
        died = services.record_mortality(self.batch.pk, 2, None, self.manager, from_quarantine_id=self.incident.pk)
        self.assertTrue(selectors.get_mortality(died.pk).from_quarantine)
        with self.assertRaises(NotFound):
            selectors.get_mortality(9999)
        second = services.quarantine_stock(self.batch.pk, 5, "later", self.manager)
        services.release_quarantine(second.pk, 5, self.manager)
        open_ = selectors.open_quarantine_incidents(self.batch.pk)
        self.assertEqual([(i.id, i.remaining) for i in open_], [(self.incident.pk, 8)])
