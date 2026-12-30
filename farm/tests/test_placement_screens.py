"""Place birds, void a placement and edit a batch on screen (step 26c3b)."""

from datetime import timedelta

from django.urls import reverse

from common.dates import today
from farm import selectors, services
from farm.models import Batch, BirdMovement
from farm.tests.test_screens import ScreenCase


class PlacementScreenCase(ScreenCase):
    def setUp(self):
        super().setUp()
        self.page = reverse("farm:batch_detail", args=[self.batch.pk])
        self.place_url = reverse("farm:place_birds", args=[self.batch.pk])
        self.edit_url = reverse("farm:batch_edit", args=[self.batch.pk])
        self.placement = BirdMovement.objects.get(batch=self.batch, type="PLACEMENT")
        self.void_url = reverse("farm:placement_void", args=[self.placement.pk])

    def key(self, url):
        return str(self.client.get(url).context["form"]["request_key"].value())


class WhoMayUseThemTests(PlacementScreenCase):
    def test_who_gets_which_page(self):
        expected = {
            self.manager: (200, 200),
            self.admin: (200, 200),
            self.staff: (403, 403),
            self.sales: (403, 403),
            self.viewer: (403, 403),
            self.accountant: (403, 403),
        }
        for user, (place, edit) in expected.items():
            self.login(user)
            with self.subTest(user=user.username):
                self.assertEqual(self.client.get(self.place_url).status_code, place)
                self.assertEqual(self.client.get(self.edit_url).status_code, edit)

    def test_a_visitor_is_sent_to_sign_in(self):
        for url in (self.place_url, self.edit_url):
            self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(self.client.post(self.void_url, {"reason": "typo"}).status_code, 302)

    def test_missing_records_are_the_404_page(self):
        self.login(self.manager)
        for name in ("place_birds", "batch_edit"):
            self.assertEqual(self.client.get(reverse(f"farm:{name}", args=[9999])).status_code, 404)
        self.assertEqual(
            self.client.post(reverse("farm:placement_void", args=[9999]), {"reason": "typo"}).status_code,
            404,
        )

    def test_posts_without_permission_change_nothing(self):
        self.login(self.staff)
        self.assertEqual(self.client.post(self.place_url, {"quantity": "5"}).status_code, 403)
        self.assertEqual(self.client.post(self.void_url, {"reason": "typo"}).status_code, 403)
        self.assertEqual(selectors.birds_placed(self.batch.pk), 500)

    def test_the_buttons_follow_the_permissions(self):
        self.login(self.manager)
        body = self.client.get(self.page)
        for text in ("Edit batch", "Place birds", 'name="reason"'):
            self.assertContains(body, text)
        self.login(self.staff)
        body = self.client.get(self.page)
        for text in ("Edit batch", "Place birds", 'name="reason"'):
            self.assertNotContains(body, text)


class PlaceBirdsTests(PlacementScreenCase):
    def test_places_birds_and_returns_to_the_batch(self):
        self.login(self.manager)
        response = self.client.post(
            self.place_url,
            {"quantity": "120", "date": "", "notes": "second lot", "request_key": self.key(self.place_url)},
        )
        self.assertRedirects(response, self.page)
        self.assertEqual(selectors.birds_placed(self.batch.pk), 620)
        move = BirdMovement.objects.get(quantity=120)
        self.assertEqual((move.type, move.notes, move.date), ("PLACEMENT", "second lot", today()))

    def test_sending_it_twice_places_once(self):
        self.login(self.manager)
        data = {"quantity": "10", "date": "", "request_key": self.key(self.place_url)}
        self.client.post(self.place_url, data)
        self.client.post(self.place_url, data)
        self.assertEqual(selectors.birds_placed(self.batch.pk), 510)

    def test_refusals_are_shown_not_raised(self):
        self.login(self.manager)
        later = services.create_batch(
            self.product.pk, "LATER", None, today() + timedelta(days=5), self.manager, status="PLANNED"
        )
        url = reverse("farm:place_birds", args=[later.pk])
        response = self.client.post(url, {"quantity": "10", "date": "", "request_key": self.key(url)})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "starts on")
        response = self.client.post(self.place_url, {"quantity": "0", "date": ""})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(selectors.birds_placed(self.batch.pk), 500)


class VoidPlacementTests(PlacementScreenCase):
    def test_voids_and_marks_the_row(self):
        self.login(self.manager)
        response = self.client.post(self.void_url, {"reason": "wrong count"})
        self.assertRedirects(response, self.page)
        self.assertEqual(selectors.birds_placed(self.batch.pk), 0)
        body = self.client.get(self.page)
        self.assertContains(body, "line-through")
        self.assertNotContains(body, self.void_url)  # no second Void button on a voided placement

    def test_a_refusal_comes_back_as_a_message(self):
        services.record_mortality(self.batch.pk, 495, None, self.manager)
        self.login(self.manager)
        response = self.client.post(self.void_url, {"reason": "wrong count"}, follow=True)
        self.assertRedirects(response, self.page)
        self.assertEqual(selectors.birds_placed(self.batch.pk), 500)
        self.assertContains(response, "no longer all in the batch")

    def test_a_blank_reason_changes_nothing(self):
        self.login(self.manager)
        self.client.post(self.void_url, {"reason": " "})
        self.assertEqual(selectors.birds_placed(self.batch.pk), 500)

    def test_only_a_placement_has_a_void_button(self):
        services.adjust_stock(self.batch.pk, 5, "recount", self.manager)
        self.login(self.manager)
        body = self.client.get(self.page).content.decode()
        self.assertEqual(body.count("/placements/"), 1)


class EditBatchTests(PlacementScreenCase):
    def data(self, **changes):
        base = {
            "product": self.product.pk,
            "code": "B-001",
            "start_date": (today() - timedelta(days=10)).isoformat(),
            "expected_quantity": "",
            "notes": "",
        }
        return {**base, **changes}

    def test_the_form_starts_with_the_batch(self):
        self.login(self.manager)
        initial = self.client.get(self.edit_url).context["form"].initial
        self.assertEqual(initial["code"], "B-001")
        self.assertEqual(initial["product"], self.product.pk)

    def test_saves_changes_and_returns_to_the_batch(self):
        self.login(self.manager)
        response = self.client.post(
            self.edit_url, self.data(code="b-777", expected_quantity="900", notes=" new shed ")
        )
        self.assertRedirects(response, self.page)
        batch = Batch.objects.get(pk=self.batch.pk)
        self.assertEqual((batch.code, batch.expected_quantity, batch.notes), ("B-777", 900, "new shed"))

    def test_clearing_the_note_and_number(self):
        services.update_batch(self.batch.pk, {"notes": "x", "expected_quantity": 5}, self.manager)
        self.login(self.manager)
        self.client.post(self.edit_url, self.data(code="B-002"))
        batch = Batch.objects.get(pk=self.batch.pk)
        self.assertEqual((batch.notes, batch.expected_quantity), ("", None))

    def test_a_start_date_past_standing_activity_is_shown_under_the_field(self):
        self.login(self.manager)
        later = (today() - timedelta(days=2)).isoformat()
        response = self.client.post(self.edit_url, self.data(start_date=later))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Void it first")
        self.assertEqual(
            Batch.objects.get(pk=self.batch.pk).start_date, today() - timedelta(days=10)
        )

    def test_a_planned_batch_can_be_moved_and_edited(self):
        planned = services.create_batch(
            self.product.pk, "PL", None, today() + timedelta(days=5), self.manager, status="PLANNED"
        )
        url = reverse("farm:batch_edit", args=[planned.pk])
        self.login(self.manager)
        new_start = (today() + timedelta(days=9)).isoformat()
        response = self.client.post(
            url, self.data(code="PL", start_date=new_start, expected_quantity="300")
        )
        self.assertRedirects(response, reverse("farm:batch_detail", args=[planned.pk]))
        planned.refresh_from_db()
        self.assertEqual(planned.start_date.isoformat(), new_start)
        body = self.client.get(reverse("farm:batch_detail", args=[planned.pk]))
        self.assertContains(body, "This batch starts on")

    def test_an_unused_product_stays_in_the_list_of_its_own_batch(self):
        services.update_product(self.product.pk, {"is_active": False}, self.manager)
        self.login(self.manager)
        form = self.client.get(self.edit_url).context["form"]
        self.assertIn(self.product.pk, [value for value, _ in form.fields["product"].choices])
