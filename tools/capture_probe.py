"""Exercise measured hand tallies and the native court in four independent ledgers."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from cloudcourt.span_capture import CAPTURE, EXIT_RECEIPTS, judge, prepare
from cloudcourt.store import connect, replay


# A hand-selected reference for this particular capture. The new importer
# needs to find and validate the assignment from arbitrary receipt records.
MANUAL = dict(zip((receipt[0] for receipt in EXIT_RECEIPTS), ('a3','a1','a2','a4','b1','b2'), strict=True))


def reference_counts(kind):
    matched = {}
    used = set()
    for receipt, candidates, bounds in EXIT_RECEIPTS:
        if kind == 'first-unused-exit':
            frame = next((frame for frame in candidates if frame not in used), None)
            if frame is None:
                continue
        else:
            frame = MANUAL[receipt]
        assert frame in candidates and frame not in used
        used.add(frame)
        matched[frame] = bounds
    words = {}
    for tenant, pulse, frame, logical, data, (start, end) in CAPTURE:
        seen = words.setdefault((tenant, pulse), set())
        lower, upper = matched.get(frame, (0, 0))
        assert 0 <= start <= end <= len(data)
        for offset in range(start, end):
            if kind == 'wire':
                seen.add((frame, offset))
            elif kind == 'premature-logical-union' or lower <= offset < upper:
                seen.add(logical + offset)
    return [(tenant, pulse, len(seen)) for (tenant, pulse), seen in sorted(words.items())]


def exercise():
    results = {}
    with TemporaryDirectory() as directory:
        for label, kind, admitted in [('wire', 'wire', 4), ('delivered', 'delivered', 4),
                                      ('premature', 'premature-logical-union', 4),
                                      ('first-unused-exit', 'first-unused-exit', 4),
                                      ('changed-admission', 'wire', 3)]:
            file = Path(directory) / (label + '.sqlite')
            db = connect(file)
            prepare(db, admitted)
            counters = reference_counts(kind)
            results[label] = {**judge(db, counters), 'counters': counters}
            db.close()
            results[label]['replay'] = replay(file)
    return results


def verify(results):
    wire = results['wire']
    delivered = results['delivered']
    premature = results['premature']
    changed = results['changed-admission']
    assert wire['counters'] == [('A',10,8),('A',11,8),('B',10,4),('B',11,4)]
    assert wire['verdict']['decision'] == 'congestion_judged'
    assert wire['cases'] == [{'tenant':'A','amount':8,'liable':'tenant'}]
    assert delivered['counters'] == [('A',10,5),('A',11,5),('B',10,4),('B',11,4)]
    assert delivered['verdict']['decision'] == 'congestion_judged'
    assert delivered['cases'] == [{'tenant':'A','amount':2,'liable':'tenant'}]
    assert premature['counters'][:2] == [('A',10,6),('A',11,6)]
    assert premature['cases'] == [{'tenant':'A','amount':4,'liable':'tenant'}]
    assert results['first-unused-exit']['counters'][:2] == [('A',10,5),('A',11,3)]
    assert results['first-unused-exit']['verdict'] == {'decision':'congestion_not_proven'}
    assert changed['cases'] == [{'tenant':'A','amount':10,'liable':'tenant'}]
    assert all(result['replay']['verified'] for result in results.values())


if __name__ == '__main__':
    result = exercise()
    verify(result)
    print(json.dumps(result, indent=2, sort_keys=True))
