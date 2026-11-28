"""Local interval-capture records and native congestion consumer."""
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
