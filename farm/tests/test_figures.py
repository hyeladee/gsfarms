"""
Step 23a: the farm derived figures and their bulk versions (§1.3.2, §5.2).

The single-record functions are the definition. Each bulk function must give
exactly the same answer, in a number of queries that does not grow with the
number of records.
"""

from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.test.utils import CaptureQueriesContext
from django.db import connection

from common.dates import today
from common.errors import NotFound
from farm import selectors, services
from farm.shapes import BatchFigures, QuarantineTotals
from farm.tests.testing import FarmTestCase

D = Decimal


class FigureWorld(FarmTestCase):
    """
    Three batches. A has every kind of event, B has only its opening movement,
    C was placed and then fully emptied by an adjustment.
    """

    def setUp(self):
        super().setUp()
        self.today = today()
        self.product = services.create_product("Broiler", self.manager)
        self.a = self.batch("A", 1000)
        self.b = self.batch("B", 300)
        self.c = self.batch("C", 40)
        services.adjust_stock(self.c.pk, -40, "all gone", self.manager)
        # Batch A: a manual loss, normal deaths (one voided), and quarantine
        # with a release, a death inside it and a voided incident.
        services.adjust_stock(self.a.pk, -30, "recount", self.manager)
        self.died_1 = services.record_mortality(self.a.pk, 12, None, self.manager)
        died_2 = services.record_mortality(self.a.pk, 10, None, self.manager)
        services.void_mortality(died_2.pk, "typed twice", self.manager)
        self.incident = services.quarantine_stock(self.a.pk, 50, "sick", self.manager)
        services.release_quarantine(self.incident.pk, 10, self.manager)
        services.record_mortality(
            self.a.pk, 5, None, self.manager, from_quarantine_id=self.incident.pk
        )
        with transaction.atomic():
            self.voided = services.start_quarantine(
                self.a.pk, 30, "returned", 1, None, self.manager
            )
            services.void_quarantine(self.voided.pk, 1, self.manager)
        # A second incident on batch B, left untouched.
        self.second = services.quarantine_stock(self.b.pk, 20, "check", self.manager)

    def batch(self, name, quantity):
        return services.create_batch(
            self.product.pk,
            name,
            quantity,
            self.today - timedelta(days=5),
            self.manager,
        )

    def ids(self):
        return [self.a.pk, self.b.pk, self.c.pk]


class BatchFigureTests(FigureWorld):
    def test_fixed_figures_for_each_batch(self):
        got = selectors.batch_figures(self.ids())
        # A: 1000 - 30 - 12 - 5 (died in quarantine) = 953 alive.
        # In quarantine: 50 + 30 - 10 - 5 - 30 = 35. Available 918.
        # Deaths counted: 12 + 5 = 17 of 1000 placed.
        self.assertEqual(
            got[self.a.pk],
            BatchFigures(self.a.pk, 953, 35, 918, D("0.0170"), 1000),
        )
        self.assertEqual(
            got[self.b.pk], BatchFigures(self.b.pk, 300, 20, 280, D("0.0000"), 300)
        )
        self.assertEqual(
            got[self.c.pk], BatchFigures(self.c.pk, 0, 0, 0, D("0.0000"), 40)
        )

    def test_bulk_equals_the_single_record_functions(self):
        got = selectors.batch_figures(self.ids())
        for pk in self.ids():
            self.assertEqual(got[pk].live_quantity, selectors.live_quantity(pk))
            self.assertEqual(
                got[pk].quarantined_quantity, selectors.quarantined_quantity(pk)
            )
            self.assertEqual(
                got[pk].available_quantity, selectors.available_quantity(pk)
            )
            self.assertEqual(got[pk].mortality_rate, selectors.mortality_rate(pk))
            self.assertEqual(got[pk].birds_placed, selectors.birds_placed(pk))

    def test_birds_placed_counts_placements_less_those_voided(self):
        # A starts with 1000. Two more placements are made and one is voided.
        services.place_birds(self.a.pk, 200, None, self.manager)
        extra = services.place_birds(self.a.pk, 50, None, self.manager)
        self.assertEqual(selectors.birds_placed(self.a.pk), 1250)
        services.void_placement(extra.pk, "counted twice", self.manager)
        self.assertEqual(selectors.birds_placed(self.a.pk), 1200)
        # Deaths 17 of 1200 placed = 0.0142 (0.014166...).
        self.assertEqual(selectors.mortality_rate(self.a.pk), D("0.0142"))
        self.assertEqual(selectors.batch_figures([self.a.pk])[self.a.pk].birds_placed, 1200)

    def test_a_batch_with_no_birds_placed_has_a_zero_rate(self):
        empty = services.create_batch(
            self.product.pk, "EMPTY", None, self.today, self.manager
        )
        self.assertEqual(selectors.birds_placed(empty.pk), 0)
        self.assertEqual(selectors.mortality_rate(empty.pk), D("0.0000"))
        self.assertEqual(
            selectors.batch_figures([empty.pk])[empty.pk],
            BatchFigures(empty.pk, 0, 0, 0, D("0.0000"), 0),
        )

    def test_a_voided_mortality_is_ignored(self):
        self.assertEqual(selectors.mortality_rate(self.a.pk), D("0.0170"))
        services.void_mortality(self.died_1.pk, "wrong batch", self.manager)
        self.assertEqual(selectors.mortality_rate(self.a.pk), D("0.0050"))
        self.assertEqual(
            selectors.batch_figures([self.a.pk])[self.a.pk].mortality_rate, D("0.0050")
        )

    def test_the_rate_is_rounded_half_up_to_four_places(self):
        batch = self.batch("D", 3)
        services.record_mortality(batch.pk, 1, None, self.manager)
        self.assertEqual(selectors.mortality_rate(batch.pk), D("0.3333"))
        batch = self.batch("E", 8)
        services.record_mortality(batch.pk, 1, None, self.manager)
        self.assertEqual(selectors.mortality_rate(batch.pk), D("0.1250"))
        batch = self.batch("F", 16)
        services.record_mortality(batch.pk, 1, None, self.manager)
        self.assertEqual(selectors.mortality_rate(batch.pk), D("0.0625"))
        batch = self.batch("G", 32)
        services.record_mortality(batch.pk, 1, None, self.manager)
        # 1 / 32 = 0.03125 exactly, which rounds half up to 0.0313.
        self.assertEqual(selectors.mortality_rate(batch.pk), D("0.0313"))

    def test_an_unknown_batch(self):
        with self.assertRaises(NotFound):
            selectors.mortality_rate(self.c.pk + 1000)
        self.assertEqual(selectors.batch_figures([self.c.pk + 1000]), {})
        self.assertEqual(selectors.batch_figures([]), {})

    def test_repeated_and_unknown_ids_in_one_list(self):
        got = selectors.batch_figures([self.a.pk, self.a.pk, self.c.pk + 1000])
        self.assertEqual(list(got), [self.a.pk])

    def test_the_number_of_queries_does_not_grow(self):
        for count in (1, 3):
            with CaptureQueriesContext(connection) as queries:
                selectors.batch_figures(self.ids()[:count])
            self.assertEqual(len(queries), 4)
        extra = [self.batch(f"X{i}", 10 + i).pk for i in range(20)]
        with CaptureQueriesContext(connection) as queries:
            got = selectors.batch_figures(self.ids() + extra)
        self.assertEqual(len(queries), 4)
        self.assertEqual(len(got), 23)

    def test_the_figures_cannot_be_changed(self):
        figures = selectors.batch_figures([self.a.pk])[self.a.pk]
        with self.assertRaises(Exception):
            figures.live_quantity = 0


class QuarantineTotalsTests(FigureWorld):
    def test_fixed_figures(self):
        # A: START 50 + 30 - VOID 30 = 50 quarantined in all; RELEASE 10; DIED 5.
        self.assertEqual(
            selectors.quarantine_totals(self.a.pk), QuarantineTotals(50, 10, 5)
        )
        self.assertEqual(
            selectors.quarantine_totals(self.b.pk), QuarantineTotals(20, 0, 0)
        )
        self.assertEqual(
            selectors.quarantine_totals(self.c.pk), QuarantineTotals(0, 0, 0)
        )

    def test_bulk_equals_the_single_record_function(self):
        got = selectors.quarantine_totals_many(self.ids())
        self.assertEqual(set(got), set(self.ids()))
        for pk in self.ids():
            self.assertEqual(got[pk], selectors.quarantine_totals(pk))

    def test_the_totals_agree_with_the_current_figure(self):
        # still in quarantine = quarantined - released - died
        totals = selectors.quarantine_totals(self.a.pk)
        self.assertEqual(
            totals.total_quarantined
            - totals.total_released
            - totals.total_died_in_quarantine,
            selectors.quarantined_quantity(self.a.pk),
        )

    def test_unknown_and_empty(self):
        self.assertEqual(selectors.quarantine_totals_many([self.c.pk + 1000]), {})
        self.assertEqual(selectors.quarantine_totals_many([]), {})

    def test_the_number_of_queries_does_not_grow(self):
        extra = [self.batch(f"X{i}", 10 + i).pk for i in range(20)]
        counts = []
        for ids in (self.ids()[:1], self.ids() + extra):
            with CaptureQueriesContext(connection) as queries:
                selectors.quarantine_totals_many(ids)
            counts.append(len(queries))
        self.assertEqual(counts, [2, 2])


class QuarantineRemainingTests(FigureWorld):
    def test_bulk_equals_the_single_record_function(self):
        ids = [self.incident.pk, self.voided.pk, self.second.pk]
        got = selectors.quarantine_remaining_many(ids)
        self.assertEqual(got[self.incident.pk], 50 - 10 - 5)
        self.assertEqual(got[self.voided.pk], 0)
        self.assertEqual(got[self.second.pk], 20)
        for pk in ids:
            self.assertEqual(got[pk], selectors.quarantine_remaining(pk))

    def test_an_id_that_is_not_a_start_is_left_out(self):
        release = self.incident.__class__.objects.filter(origin=self.incident).first()
        got = selectors.quarantine_remaining_many([release.pk, release.pk + 1000])
        self.assertEqual(got, {})
        self.assertEqual(selectors.quarantine_remaining(release.pk), 0)
        self.assertEqual(selectors.quarantine_remaining_many([]), {})

    def test_the_number_of_queries_does_not_grow(self):
        extra = [
            services.quarantine_stock(self.b.pk, 1, f"check {i}", self.manager).pk
            for i in range(10)
        ]
        counts = []
        for ids in ([self.incident.pk], [self.incident.pk, self.second.pk] + extra):
            with CaptureQueriesContext(connection) as queries:
                selectors.quarantine_remaining_many(ids)
            counts.append(len(queries))
        self.assertEqual(counts, [2, 2])
