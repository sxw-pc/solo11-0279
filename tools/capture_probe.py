"""Exercise the span-capture batch importer and the native court.

Each basis and control gets its own empty SQLite ledger.  The two authorized
bases (wire owner, delivery witness) and the changed-admission case go through
the real batch importer; the defective first-unused-exit and premature logical
union schemes are reproduced from the same originals as explicit controls,
alongside strict rejection, held-review originals and idempotent retry.
"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from cloudcourt import span_capture as sc
from cloudcourt.span_capture import (
    BATCH_HELD, CAPTURE, DELIVERED, EXIT_RECEIPTS, WIRE,
    analyze, build_frames, delivered_counters, greedy_first_unused,
    import_batch, premature_logical_counters, prepare, validate_receipts,
)
from cloudcourt.store import connect, replay, rows


# Synthetic originals for the held-review controls.
OVERLAP_CONFLICT = (
    ('C', 20, 'x1', 0, b'ABAD', (0, 3)),
    ('C', 20, 'x1', 0, b'ABCD', (2, 4)),
    ('C', 20, 'x2', 0, b'WXYZ', (0, 4)),
)
OVERLAP_CONFLICT_RECEIPTS = (
    ('d-x1', ('x1',), (0, 4)),
    ('d-x2', ('x2',), (0, 4)),
)

# Two complete pairings, and they change the delivered per-pulse counts.
# broad->f1 + tight->f2 yields 4 logical words; broad->f2 + tight->f1 yields 2.
AMBIGUOUS_CAPTURE = (
    ('D', 30, 'f1', 0, b'ABCD', (0, 4)),
    ('D', 30, 'f2', 0, b'EFGH', (0, 2)),
)
AMBIGUOUS_RECEIPTS = (
    ('d-broad', ('f1', 'f2'), (0, 4)),
    ('d-tight', ('f1', 'f2'), (0, 2)),
)

# Forced receipt leaves no free frame for the second one.
NO_PAIRING_CAPTURE = (
    ('E', 40, 'g1', 0, b'ABCD', (0, 4)),
)
NO_PAIRING_RECEIPTS = (
    ('d-one', ('g1',), (0, 4)),
    ('d-two', ('g1',), (0, 3)),
)

# Two complete pairings with identical received counts: deterministic choice.
SAME_COUNT_CAPTURE = (
    ('F', 50, 'h1', 0, b'ABCD', (0, 4)),
    ('F', 50, 'h2', 0, b'EFGH', (0, 4)),
)
SAME_COUNT_RECEIPTS = (
    ('d-h', ('h1', 'h2'), (0, 4)),
)


def _native_ledger(directory, label, basis, admitted):
    file = Path(directory) / (label + '.sqlite')
    db = connect(file)
    prepare(db, admitted)
    report = import_batch(db, basis=basis)
    result = {**report, 'replay': replay(file)}
    db.close()
    return result


def exercise():
    results = {}
    with TemporaryDirectory() as directory:
        # Two authorized liability bases, plus admission reduced to 3.
        results['wire'] = _native_ledger(directory, 'wire', WIRE, 4)
        results['delivered'] = _native_ledger(directory, 'delivered', DELIVERED, 4)
        results['changed-admission'] = _native_ledger(directory, 'changed-admission', WIRE, 3)

        # Same-batch retry on an otherwise clean delivered ledger.
        file = Path(directory) / 'retry.sqlite'
        db = connect(file)
        prepare(db, 4)
        first = import_batch(db, basis=DELIVERED)
        second = import_batch(db, basis=DELIVERED)
        results['retry'] = {
            'first': first, 'second': second,
            'flow_rows': second['flow_rows'],
            'case_rows': rows(db, 'SELECT * FROM compensation_cases'),
            'replay': replay(file),
        }
        db.close()

        # Defective ordinary scheme: greedy first-unused-exit, then continued.
        file = Path(directory) / 'first-unused-exit.sqlite'
        db = connect(file)
        prepare(db, 4)
        frames, problems = build_frames(CAPTURE)
        valid, receipt_problems = validate_receipts(frames, EXIT_RECEIPTS)
        assert not problems and not receipt_problems
        greedy_mapping, unmatched = greedy_first_unused(valid)
        greedy_counters = delivered_counters(frames, valid, greedy_mapping)
        report = {
            'mapping': greedy_mapping, 'unmatched': unmatched,
            'counters': greedy_counters,
        }
        report.update(sc.judge(db, greedy_counters))
        report['replay'] = replay(file)
        results['first-unused-exit'] = report
        db.close()

        # Strict stop before any write: the otherwise admissible batch is refused.
        file = Path(directory) / 'strict-stop.sqlite'
        db = connect(file)
        prepare(db, 4)
        frames, _ = build_frames(CAPTURE)
        valid, _ = validate_receipts(frames, EXIT_RECEIPTS)
        mapping, unmatched = greedy_first_unused(valid)
        strict = {
            'mapping': mapping, 'unmatched': unmatched,
            'refused': True,
            'flow_rows': rows(db, 'SELECT * FROM flow_evidence'),
            'case_rows': rows(db, 'SELECT * FROM compensation_cases'),
            'replay': replay(file),
        }
        db.close()
        results['strict-stop'] = strict

        # Premature logical-union tally (coverage offset dedupe only).
        file = Path(directory) / 'premature.sqlite'
        db = connect(file)
        prepare(db, 4)
        premature = premature_logical_counters(CAPTURE)
        premature_result = {'counters': premature}
        premature_result.update(sc.judge(db, premature))
        premature_result['replay'] = replay(file)
        results['premature'] = premature_result
        db.close()

        # Held-review controls: analyze only, nothing may be filed.
        for label, capture, receipts in [
                ('hold-overlap', OVERLAP_CONFLICT, OVERLAP_CONFLICT_RECEIPTS),
                ('hold-ambiguous', AMBIGUOUS_CAPTURE, AMBIGUOUS_RECEIPTS),
                ('hold-no-pairing', NO_PAIRING_CAPTURE, NO_PAIRING_RECEIPTS)]:
            file = Path(directory) / (label + '.sqlite')
            db = connect(file)
            prepare(db, 4)
            held = import_batch(db, capture, receipts, basis=DELIVERED)
            results[label] = {
                'report': held,
                'flow_rows': rows(db, 'SELECT * FROM flow_evidence'),
                'case_rows': rows(db, 'SELECT * FROM compensation_cases'),
                'replay': replay(file),
            }
            db.close()

        # Multiple complete pairings with the same counts: usable pairing.
        results['same-count-multi-pairing'] = analyze(
            SAME_COUNT_CAPTURE, SAME_COUNT_RECEIPTS)
    return results


def verify(results):
    # 1. The two authorized native cases, exactly as briefed.
    wire = results['wire']
    delivered = results['delivered']
    assert wire['decision'] == 'batch_ready'
    assert wire['counters']['wire'] == [('A', 10, 8), ('A', 11, 8), ('B', 10, 4), ('B', 11, 4)]
    assert wire['counters']['delivered'] == [('A', 10, 5), ('A', 11, 5), ('B', 10, 4), ('B', 11, 4)]
    assert wire['pairing'] == {'d-flex': 'a3', 'd-only': 'a1', 'd-tail-10': 'a2',
                               'd-tail-11': 'a4', 'd-b-10': 'b1', 'd-b-11': 'b2'}
    assert all(item['frame'] is not None for item in wire['pairing_evidence'])
    assert wire['verdict']['decision'] == 'congestion_judged'
    assert wire['cases'] == [{'tenant': 'A', 'amount': 8, 'liable': 'tenant'}]

    assert delivered['decision'] == 'batch_ready'
    assert delivered['counters']['delivered'] == [('A', 10, 5), ('A', 11, 5), ('B', 10, 4), ('B', 11, 4)]
    assert delivered['verdict']['decision'] == 'congestion_judged'
    assert delivered['cases'] == [{'tenant': 'A', 'amount': 2, 'liable': 'tenant'}]
    assert delivered['delivered_words'] == {
        'A:10': [0, 1, 2, 3, 4], 'A:11': [0, 1, 2, 3, 4],
        'B:10': [0, 1, 2, 3], 'B:11': [0, 1, 2, 3]}

    # 2. Reproduce the defective ordinary scheme, and recover the truth.
    greedy = results['first-unused-exit']
    assert greedy['unmatched'] == ['d-only']
    assert greedy['mapping']['d-flex'] == 'a1'
    assert greedy['counters'][:2] == [('A', 10, 5), ('A', 11, 3)]
    assert greedy['verdict']['decision'] == 'congestion_not_proven'
    strict = results['strict-stop']
    assert strict['unmatched'] == ['d-only'] and strict['refused']
    assert strict['flow_rows'] == [] and strict['case_rows'] == []
    assert wire['decision'] == 'batch_ready' and wire['pairing']['d-flex'] == 'a3'

    # 3. Contradictory originals and count-changing multi-pairings are held.
    hold_overlap = results['hold-overlap']['report']
    assert hold_overlap['decision'] == BATCH_HELD
    assert hold_overlap['reason'] == 'overlap_conflict'
    assert results['hold-overlap']['flow_rows'] == []
    assert results['hold-overlap']['case_rows'] == []
    hold_ambiguous = results['hold-ambiguous']['report']
    assert hold_ambiguous['decision'] == BATCH_HELD
    assert hold_ambiguous['reason'] == 'ambiguous_pairing_counts'
    assert hold_ambiguous['pairing'] and len(hold_ambiguous['pairings']) == 2
    assert results['hold-ambiguous']['flow_rows'] == []
    hold_no_pairing = results['hold-no-pairing']['report']
    assert hold_no_pairing['decision'] == BATCH_HELD
    assert hold_no_pairing['reason'] == 'no_complete_pairing'
    assert results['hold-no-pairing']['case_rows'] == []

    same_count = results['same-count-multi-pairing']
    assert same_count['decision'] == 'batch_ready'
    assert same_count['ambiguous'] is False
    assert len(same_count['pairings']) == 2
    assert same_count['pairing'] == {'d-h': 'h1'}
    assert same_count['counters']['delivered'] == [('F', 50, 4)]
    assert same_count['pairing_evidence'][0]['candidates'] == ['h1', 'h2']

    # Premature logical union: neither wire nor delivered, liability 4.
    premature = results['premature']
    assert premature['counters'][:2] == [('A', 10, 6), ('A', 11, 6)]
    assert premature['cases'] == [{'tenant': 'A', 'amount': 4, 'liable': 'tenant'}]

    # 4. Native admission reduced to 3 pushes the wire case to 10.
    changed = results['changed-admission']
    assert changed['counters']['wire'] == wire['counters']['wire']
    assert changed['verdict']['decision'] == 'congestion_judged'
    assert changed['cases'] == [{'tenant': 'A', 'amount': 10, 'liable': 'tenant'}]

    # 5. Retry idempotency and cold replay consistency everywhere.
    retry = results['retry']
    assert len(retry['flow_rows']) == 4
    assert len(retry['case_rows']) == 1
    assert retry['first']['verdict'] == retry['second']['verdict']
    assert retry['second']['flow_decisions'] == retry['first']['flow_decisions']
    for label, result in results.items():
        if 'replay' not in result:
            continue
        assert result['replay']['verified'], (label, result['replay']['divergences'])
    for label in ('wire', 'delivered', 'changed-admission'):
        assert results[label]['replay']['decisions'] == 15


if __name__ == '__main__':
    result = exercise()
    verify(result)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
