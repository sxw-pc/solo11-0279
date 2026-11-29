"""Local interval-capture records, exit-receipt pairing and native court intake.

Two observation heads each see only part of a physical frame, while receiver
exit receipts carry candidate frame numbers.  The batch importer first
validates those fragmented originals, then solves the receipt-to-frame
assignment as a constrained bipartite matching: every receipt is consumed at
most once and every physical frame accepts at most one receipt.  Word tallies
are derived per liability basis only after a complete pairing whose received
per-pulse counts are unambiguous; otherwise the whole batch is held for
review and no native testimony or case is written.
"""
from .store import rows, run


CAPTURE = (
    # tenant, pulse, frame, logical start, bytes, monitor span
    ('A', 10, 'a1', 0, b'ABCD', (0, 3)),
    ('A', 10, 'a1', 0, b'ABCD', (2, 4)),
    ('A', 10, 'a2', 2, b'CDEF', (0, 4)),
    ('B', 10, 'b1', 0, b'WXYZ', (0, 4)),
    ('A', 11, 'a3', 0, b'ABCD', (0, 3)),
    ('A', 11, 'a3', 0, b'ABCD', (2, 4)),
    ('A', 11, 'a4', 2, b'CDEF', (0, 4)),
    ('B', 11, 'b2', 0, b'WXYZ', (0, 4)),
)

# One physical receipt slot per frame. A collector clock admits the broad
# interval for d-flex, while d-only has an independent pulse anchor.
EXIT_RECEIPTS = (
    ('d-flex', ('a1', 'a3'), (0, 4)),
    ('d-only', ('a1',), (0, 4)),
    ('d-tail-10', ('a2',), (0, 3)),
    ('d-tail-11', ('a4',), (0, 3)),
    ('d-b-10', ('b1',), (0, 4)),
    ('d-b-11', ('b2',), (0, 4)),
)

WIRE = 'wire'
DELIVERED = 'delivered'

# Bounds for the constrained matching search (24 receipts x <=4 candidates).
SEARCH_NODE_LIMIT = 5_000_000
PAIRING_REPORT_LIMIT = 16

BATCH_READY = 'batch_ready'
BATCH_HELD = 'batch_held_for_review'


class _SearchLimit(Exception):
    """Raised when the per-component pairing search cannot finish in budget."""


def event(db, module, op, label, **fields):
    return run(db, module, {'event_id': label, 'id': label, 'op': op, **fields})


def prepare(db, admitted_a):
    assert event(db, 'capacity', 'sample', 'capacity', link='L', generation=1,
                 at=0, capacity=8, source='rig')['decision'] == 'capacity_adopted'
    for tenant, amount in [('A', 4), ('B', 4)]:
        assert event(db, 'capacity', 'reserve', f'r-{tenant}', tenant=tenant, link='L',
                     start=10, ends=12, amount=amount)['decision'] == 'reservation_active'
        assert event(db, 'contract', 'sign', f'c-{tenant}', tenant=tenant, link='L', generation=1,
                     start=10, ends=12, guarantee=amount, burst_allowed=False)['decision'] == 'contract_active'
        for pulse in (10, 11):
            actual = admitted_a if tenant == 'A' else amount
            assert event(db, 'contract', 'admit', f'admit-{tenant}-{pulse}',
                         contract=f'c-{tenant}', at=pulse, amount=actual)['decision'] == 'flow_admitted'
    assert event(db, 'congestion', 'window', 'capture', link='L', start=10,
                 ends=12)['decision'] == 'window_observing'


def judge(db, counters):
    for tenant, pulse, count in counters:
        assert event(db, 'congestion', 'flow', f'capture-{tenant}-{pulse}', window='capture',
                     tenant=tenant, at=pulse, amount=count, source='span-monitor')['decision'] == 'flow_evidence_recorded'
    verdict = event(db, 'congestion', 'judge', 'judgement', window='capture')
    return {'verdict': verdict,
            'cases': rows(db, 'SELECT tenant,amount,liable FROM compensation_cases ORDER BY tenant')}


# ---------------------------------------------------------------------------
# Pure observation validation
# ---------------------------------------------------------------------------

def build_frames(capture):
    """Group fragmented observation rows into validated physical frames.

    Spans of the same frame are merged by intra-frame position.  Overlapping
    positions must carry identical bytes on every observation head, otherwise
    the originals contradict each other.
    """
    raw = {}
    problems = []
    for tenant, pulse, frame, logical, data, span in capture:
        start, end = span
        data = bytes(data)
        if not 0 <= start <= end <= len(data):
            problems.append({'reason': 'malformed_span', 'frame': frame,
                             'span': [start, end], 'length': len(data)})
            continue
        raw.setdefault(frame, []).append(
            {'tenant': tenant, 'pulse': pulse, 'frame': frame, 'logical': logical,
             'data': data, 'start': start, 'end': end})
    frames = {}
    for frame, observations in raw.items():
        first = observations[0]
        tenant, pulse = first['tenant'], first['pulse']
        if any((o['tenant'], o['pulse']) != (tenant, pulse) for o in observations):
            problems.append({'reason': 'duplicate_frame_identity', 'frame': frame})
            continue
        if any(o['logical'] != first['logical'] for o in observations):
            problems.append({'reason': 'logical_origin_conflict', 'frame': frame})
            continue
        if any(len(o['data']) != len(first['data']) for o in observations):
            problems.append({'reason': 'frame_length_conflict', 'frame': frame})
            continue
        coverage = set()
        for o in observations:
            coverage.update(range(o['start'], o['end']))
        for pos in sorted(coverage):
            seen = {o['data'][pos] for o in observations if o['start'] <= pos < o['end']}
            if len(seen) > 1:
                problems.append({'reason': 'overlap_conflict', 'frame': frame,
                                 'position': pos, 'words': sorted(seen)})
        frames[frame] = {
            'tenant': tenant, 'pulse': pulse, 'frame': frame,
            'logical': first['logical'], 'data': first['data'],
            'length': len(first['data']),
            'spans': tuple(sorted((o['start'], o['end']) for o in observations)),
            'coverage': tuple(sorted(coverage)),
        }
    return frames, problems


def validate_receipts(frames, receipts):
    """Structural checks on exit receipts against the known physical frames."""
    problems = []
    valid = []
    seen = set()
    for receipt_id, candidates, bounds in receipts:
        start, end = bounds
        if receipt_id in seen:
            problems.append({'reason': 'duplicate_receipt', 'receipt': receipt_id})
            continue
        seen.add(receipt_id)
        if not candidates or any(frame not in frames for frame in candidates):
            problems.append({'reason': 'unknown_candidate_frame', 'receipt': receipt_id,
                             'candidates': list(candidates)})
            continue
        if any(not 0 <= start <= end <= frames[frame]['length'] for frame in candidates):
            problems.append({'reason': 'receipt_bounds_out_of_frame', 'receipt': receipt_id,
                             'bounds': [start, end]})
            continue
        valid.append((receipt_id, tuple(candidates), (start, end)))
    return valid, problems


# ---------------------------------------------------------------------------
# Constrained bipartite matching: receipts -> physical frames
# ---------------------------------------------------------------------------

def _connected_components(valid_receipts):
    parent = {}

    def find(node):
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left, right):
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for receipt_id, candidates, _bounds in valid_receipts:
        find(receipt_id)
        for frame in candidates:
            union(receipt_id, frame)
    groups = {}
    for receipt_id, _candidates, _bounds in valid_receipts:
        groups.setdefault(find(receipt_id), []).append(receipt_id)
    return [sorted(group) for group in groups.values()]


def _delivered_words(frames, receipts, mapping):
    """Logical service-word positions proven received, keyed by (tenant, pulse)."""
    bounds = {receipt_id: item_bounds for receipt_id, _candidates, item_bounds in receipts}
    words = {}
    for receipt_id, frame in mapping.items():
        record = frames[frame]
        start, end = bounds[receipt_id]
        for pos in record['coverage']:
            if start <= pos < end:
                words.setdefault((record['tenant'], record['pulse']), set()).add(
                    record['logical'] + pos)
    return words


def _signature(frames, receipts, mapping):
    words = _delivered_words(frames, receipts, mapping)
    return tuple(sorted((key, len(positions)) for key, positions in words.items()))


def _bipartite_feasible(remaining, used_frames):
    """Hall's condition via augmenting paths for the receipts left to place."""
    matches = {}

    def augment(receipt, seen):
        for frame in remaining[receipt]:
            if frame in used_frames or frame in seen:
                continue
            seen.add(frame)
            if frame not in matches or augment(matches[frame], seen):
                matches[frame] = receipt
                return True
        return False

    for receipt in remaining:
        if not augment(receipt, set()):
            return False
    return True


def _enumerate_component(component, by_id, frames):
    # Most-constrained receipts first keeps the Hall pruning effective.
    options = sorted(((receipt_id, by_id[receipt_id][1]) for receipt_id in component),
                     key=lambda item: len(item[1]))
    pairings = []
    signatures = set()
    nodes = 0
    current = {}

    def search(index, used_frames):
        nonlocal nodes
        nodes += 1
        if nodes > SEARCH_NODE_LIMIT:
            raise _SearchLimit(component)
        if index == len(options):
            mapping = dict(current)
            pairings.append(mapping)
            signatures.add(_signature(frames, tuple(by_id.values()), mapping))
            return
        # Two distinct count outcomes already prove the component is ambiguous.
        if len(signatures) > 1:
            return
        remaining = {receipt_id: candidates
                     for receipt_id, candidates in options[index:]}
        if not _bipartite_feasible(remaining, used_frames):
            return
        receipt_id, candidates = options[index]
        for frame in candidates:
            if frame not in used_frames:
                current[receipt_id] = frame
                used_frames.add(frame)
                search(index + 1, used_frames)
                used_frames.discard(frame)
                current.pop(receipt_id, None)

    search(0, set())
    return pairings, signatures, nodes


def _combine_pairings(per_component):
    """Cartesian product of component pairings, capped for the report."""
    merged = [{}]
    truncated = False
    for pairings in per_component:
        grown = []
        for base in merged:
            for pairing in pairings:
                if len(grown) >= PAIRING_REPORT_LIMIT:
                    truncated = True
                    break
                grown.append({**base, **pairing})
            if truncated:
                break
        merged = grown
    return merged, truncated


# ---------------------------------------------------------------------------
# Tallies per liability basis
# ---------------------------------------------------------------------------

def wire_counters(frames):
    """Physical words on the wire: each frame's coverage counted separately.

    Overlapping observation heads are already deduped per frame; words from
    different physical frames are never merged even at equal logical offsets.
    """
    totals = {}
    for record in frames.values():
        key = (record['tenant'], record['pulse'])
        totals[key] = totals.get(key, 0) + len(record['coverage'])
    return [(tenant, pulse, totals[(tenant, pulse)]) for tenant, pulse in sorted(totals)]


def delivered_counters(frames, receipts, mapping):
    """Received logical words: inside coverage AND a matched receipt's bounds.

    Works with partial mappings too (the defective greedy baseline leaves
    frames unmatched, which then contribute nothing).
    """
    words = _delivered_words(frames, receipts, mapping)
    totals = {(record['tenant'], record['pulse']): 0 for record in frames.values()}
    for key, positions in words.items():
        totals[key] = len(positions)
    return [(tenant, pulse, totals[(tenant, pulse)]) for tenant, pulse in sorted(totals)]


def greedy_first_unused(receipts):
    """Defective baseline: receipt-order greedy onto the earliest free frame.

    It does not require a complete pairing, so it can steal a forced frame
    and orphan a receipt that had no alternative candidate.
    """
    used = set()
    mapping = {}
    unmatched = []
    for receipt_id, candidates, _bounds in receipts:
        frame = next((candidate for candidate in candidates if candidate not in used), None)
        if frame is None:
            unmatched.append(receipt_id)
        else:
            mapping[receipt_id] = frame
            used.add(frame)
    return mapping, unmatched


def premature_logical_counters(capture):
    """Defective baseline: union every observed word by service offset only."""
    words = {}
    for tenant, pulse, _frame, logical, _data, (start, end) in capture:
        for pos in range(start, end):
            words.setdefault((tenant, pulse), set()).add(logical + pos)
    return [(tenant, pulse, len(positions))
            for (tenant, pulse), positions in sorted(words.items())]


# ---------------------------------------------------------------------------
# Whole-batch analysis and native import
# ---------------------------------------------------------------------------

def _frame_view(record):
    return {
        'tenant': record['tenant'], 'pulse': record['pulse'], 'frame': record['frame'],
        'logical_start': record['logical'], 'length': record['length'],
        'spans': [list(span) for span in record['spans']],
        'coverage': list(record['coverage']),
        'words': list(record['data']),
    }


def _pairing_evidence(receipts, mapping):
    return [
        {'receipt': receipt_id, 'candidates': list(candidates),
         'bounds': list(bounds), 'frame': mapping.get(receipt_id)}
        for receipt_id, candidates, bounds in receipts
    ]


def analyze(capture=CAPTURE, receipts=EXIT_RECEIPTS):
    """Validate originals and solve the pairing without touching any ledger."""
    frames, problems = build_frames(capture)
    valid, receipt_problems = validate_receipts(frames, receipts)
    problems.extend(receipt_problems)
    report = {
        'decision': BATCH_READY,
        'reason': None,
        'frames': [_frame_view(frames[name]) for name in sorted(frames)],
        'problems': problems,
        'pairing': {},
        'pairings': [],
        'pairing_enumeration_truncated': False,
        'pairing_evidence': [],
        'ambiguous': False,
        'component_notes': [],
        'counters': {},
        'delivered_words': {},
    }
    if problems:
        report['decision'] = BATCH_HELD
        report['reason'] = problems[0]['reason']
        return report

    by_id = {item[0]: item for item in valid}
    chosen = {}
    per_component = []
    ambiguous = False
    try:
        for component in _connected_components(valid):
            pairings, signatures, nodes = _enumerate_component(component, by_id, frames)
            report['component_notes'].append(
                {'receipts': component, 'complete_pairings': len(pairings),
                 'distinct_count_signatures': len(signatures), 'search_nodes': nodes})
            if not pairings:
                problems.append({'reason': 'no_complete_pairing', 'receipts': component})
                continue
            chosen.update(pairings[0])
            per_component.append(pairings)
            if len(signatures) > 1:
                ambiguous = True
    except _SearchLimit:
        problems.append({'reason': 'matching_search_limit'})

    if problems:
        report['decision'] = BATCH_HELD
        report['reason'] = problems[0]['reason']
        report['problems'] = problems
        return report

    global_pairings, truncated = _combine_pairings(per_component)
    words = _delivered_words(frames, valid, chosen)
    report.update({
        'pairing': chosen,
        'pairings': global_pairings,
        'pairing_enumeration_truncated': truncated,
        'pairing_evidence': _pairing_evidence(valid, chosen),
        'ambiguous': ambiguous,
        'counters': {
            WIRE: wire_counters(frames),
            DELIVERED: delivered_counters(frames, valid, chosen),
        },
        'delivered_words': {
            f'{tenant}:{pulse}': sorted(positions)
            for (tenant, pulse), positions in sorted(words.items())},
    })
    if ambiguous:
        report['decision'] = BATCH_HELD
        report['reason'] = 'ambiguous_pairing_counts'
    return report


def import_batch(db, capture=CAPTURE, receipts=EXIT_RECEIPTS, basis=WIRE):
    """Analyze a batch and, only if sound, file native flow evidence and judge.

    A held batch returns its review report after writing nothing: no partial
    testimony and no compensation cases.  Deterministic event ids make a
    retry of the same batch idempotent via the native event log.
    """
    report = analyze(capture, receipts)
    if report['decision'] != BATCH_READY:
        return report
    counters = report['counters'][basis]
    flow_decisions = []
    for tenant, pulse, amount in counters:
        flow_decisions.append(event(
            db, 'congestion', 'flow', f'capture-{tenant}-{pulse}', window='capture',
            tenant=tenant, at=pulse, amount=amount, source=f'span-capture:{basis}'))
    verdict = event(db, 'congestion', 'judge', 'judgement', window='capture')
    report.update({
        'basis': basis,
        'flow_decisions': flow_decisions,
        'flow_rows': rows(db, 'SELECT tenant,at,amount,source FROM flow_evidence ORDER BY tenant,at'),
        'verdict': verdict,
        'cases': rows(db, 'SELECT tenant,amount,liable FROM compensation_cases ORDER BY tenant'),
    })
    return report
