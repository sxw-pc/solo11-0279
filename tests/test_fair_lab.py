from unittest import TestCase

from tools.fair_lab import exercise, verify


class FairLabTests(TestCase):
    def test_all_native_reservations_and_admissions_are_replayed(self):
        verify(exercise())
