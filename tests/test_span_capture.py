import unittest

from cloudcourt.span_capture import (
    BATCH_HELD, BATCH_READY, CAPTURE, DELIVERED, EXIT_RECEIPTS, WIRE,
    analyze, build_frames, delivered_counters, greedy_first_unused,
    import_batch, prepare, validate_receipts, wire_counters,
)
from cloudcourt.store import connect, rows
from tools.capture_probe import exercise, verify


class SpanCaptureProbeTest(unittest.TestCase):
    def test_native_independent_cases(self):
        results = exercise()
        verify(results)


class SpanCaptureAnalysisTest(unittest.TestCase):
    def test_canonical_pairing_is_forced_and_unique(self):
        report = analyze()
        self.assertEqual(report['decision'], BATCH_READY)
        self.assertFalse(report['ambiguous'])
        self.assertEqual(report['pairing'], {
            'd-flex': 'a3', 'd-only': 'a1', 'd-tail-10': 'a2',
            'd-tail-11': 'a4', 'd-b-10': 'b1', 'd-b-11': 'b2'})
        self.assertEqual(len(report['pairings']), 1)
        self.assertEqual(report['counters'][WIRE],
                         [('A', 10, 8), ('A', 11, 8), ('B', 10, 4), ('B', 11, 4)])
        self.assertEqual(report['counters'][DELIVERED],
                         [('A', 10, 5), ('A', 11, 5), ('B', 10, 4), ('B', 11, 4)])

    def test_overlap_words_are_merged_once_per_physical_frame(self):
        frames, problems = build_frames(CAPTURE)
        self.assertEqual(problems, [])
        frame = frames['a1']
        self.assertEqual(frame['coverage'], (0, 1, 2, 3))
        self.assertEqual(frame['spans'], ((0, 3), (2, 4)))
        # Two heads over CD still count as two wire words, not four.
        self.assertEqual(wire_counters(frames),
                         [('A', 10, 8), ('A', 11, 8), ('B', 10, 4), ('B', 11, 4)])

    def test_physical_frames_with_equal_logical_offsets_are_not_merged(self):
        frames, _ = build_frames(CAPTURE)
        valid, problems = validate_receipts(frames, EXIT_RECEIPTS)
        self.assertEqual(problems, [])
        # d-flex on a3: ABCD and retransmitted CDEF share logical positions
        # 2 and 3, yet delivered counts must not collapse those frames.
        mapping = {receipt_id: frame for receipt_id, frame in
                   [('d-flex', 'a3'), ('d-only', 'a1'), ('d-tail-10', 'a2'),
                    ('d-tail-11', 'a4'), ('d-b-10', 'b1'), ('d-b-11', 'b2')]}
        self.assertEqual(delivered_counters(frames, valid, mapping),
                         [('A', 10, 5), ('A', 11, 5), ('B', 10, 4), ('B', 11, 4)])

    def test_overlap_conflict_holds_the_batch(self):
        capture = (
            ('C', 20, 'x1', 0, b'ABAD', (0, 3)),
            ('C', 20, 'x1', 0, b'ABCD', (2, 4)),
        )
        frames, problems = build_frames(capture)
        self.assertEqual([p['reason'] for p in problems], ['overlap_conflict'])
        report = analyze(capture, (('d-x1', ('x1',), (0, 4)),))
        self.assertEqual(report['decision'], BATCH_HELD)
        self.assertEqual(report['reason'], 'overlap_conflict')

    def test_count_changing_multiple_pairings_are_held(self):
        capture = (
            ('D', 30, 'f1', 0, b'ABCD', (0, 4)),
            ('D', 30, 'f2', 0, b'EFGH', (0, 2)),
        )
        receipts = (
            ('d-broad', ('f1', 'f2'), (0, 4)),
            ('d-tight', ('f1', 'f2'), (0, 2)),
        )
        report = analyze(capture, receipts)
        self.assertEqual(report['decision'], BATCH_HELD)
        self.assertEqual(report['reason'], 'ambiguous_pairing_counts')
        signatures = {tuple(note['distinct_count_signatures'] for note in report['component_notes'])}
        self.assertEqual(signatures, {(2,)})

    def test_same_count_multiple_pairings_use_deterministic_choice(self):
        capture = (
            ('F', 50, 'h1', 0, b'ABCD', (0, 4)),
            ('F', 50, 'h2', 0, b'EFGH', (0, 4)),
        )
        receipts = (('d-h', ('h1', 'h2'), (0, 4)),)
        report = analyze(capture, receipts)
        self.assertEqual(report['decision'], BATCH_READY)
        self.assertEqual(report['pairing'], {'d-h': 'h1'})
        self.assertEqual(len(report['pairings']), 2)
        self.assertEqual(report['counters'][DELIVERED], [('F', 50, 4)])

    def test_no_complete_pairing_is_held_not_partially_filed(self):
        capture = (('E', 40, 'g1', 0, b'ABCD', (0, 4)),)
        receipts = (('d-one', ('g1',), (0, 4)), ('d-two', ('g1',), (0, 3)))
        report = analyze(capture, receipts)
        self.assertEqual(report['decision'], BATCH_HELD)
        self.assertEqual(report['reason'], 'no_complete_pairing')

    def test_receipt_validation_rejects_unknown_and_duplicate_originals(self):
        frames, _ = build_frames(CAPTURE)
        receipts = (
            ('dup', ('a1',), (0, 4)),
            ('dup', ('a3',), (0, 4)),
            ('ghost', ('nope',), (0, 4)),
            ('wide', ('a1',), (0, 9)),
        )
        _valid, problems = validate_receipts(frames, receipts)
        self.assertEqual(sorted(p['reason'] for p in problems),
                         ['duplicate_receipt', 'receipt_bounds_out_of_frame', 'unknown_candidate_frame'])

    def test_greedy_baseline_orphans_the_forced_receipt(self):
        frames, _ = build_frames(CAPTURE)
        valid, problems = validate_receipts(frames, EXIT_RECEIPTS)
        self.assertEqual(problems, [])
        mapping, unmatched = greedy_first_unused(valid)
        self.assertEqual(mapping['d-flex'], 'a1')
        self.assertEqual(unmatched, ['d-only'])
        self.assertEqual(delivered_counters(frames, valid, mapping)[:2],
                         [('A', 10, 5), ('A', 11, 3)])

    def test_held_import_writes_nothing(self):
        import tempfile
        from pathlib import Path
        capture = (('E', 40, 'g1', 0, b'ABCD', (0, 4)),)
        receipts = (('d-one', ('g1',), (0, 4)), ('d-two', ('g1',), (0, 3)))
        with tempfile.TemporaryDirectory() as directory:
            db = connect(str(Path(directory) / 'held.sqlite'))
            prepare(db, 4)
            report = import_batch(db, capture, receipts, basis=DELIVERED)
            self.assertEqual(report['decision'], BATCH_HELD)
            self.assertEqual(rows(db, 'SELECT * FROM flow_evidence'), [])
            self.assertEqual(rows(db, 'SELECT * FROM compensation_cases'), [])
            db.close()

    def test_retry_same_batch_is_idempotent(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            db = connect(str(Path(directory) / 'retry.sqlite'))
            prepare(db, 4)
            first = import_batch(db, basis=DELIVERED)
            second = import_batch(db, basis=DELIVERED)
            self.assertEqual(first['verdict'], second['verdict'])
            self.assertEqual(len(rows(db, 'SELECT * FROM flow_evidence')), 4)
            self.assertEqual(len(rows(db, 'SELECT * FROM compensation_cases')), 1)
            db.close()


if __name__ == '__main__':
    unittest.main()
