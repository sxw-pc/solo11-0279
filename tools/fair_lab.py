"""Exercise manual whole-service rate vectors on real, independent ledgers."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from cloudcourt.capacity import limit
from cloudcourt.store import connect, replay, rows, run


ROUTES = {'A': ('L',), 'B': ('L', 'R'), 'C': ('R',)}
MANUAL = {'uniform': (3, 3, 3), 'joint': (6, 3, 4), 'local': (5, 4, 3), 'raised-right': (5, 4, 6)}


def exercise():
    report = {}
    with TemporaryDirectory() as directory:
        for policy, quota in MANUAL.items():
            path = Path(directory) / (policy + '.sqlite')
            db = connect(path)

            def send(sub, op, key, **values):
                return run(db, sub, {'event_id': key, 'id': key, 'op': op, **values})

            for link, rating, actual in [('L', 11, 9), ('R', 12, 10 if policy == 'raised-right' else 7)]:
                send('capacity','sample',link,link=link,generation=1,at=0,capacity=rating,source='bench')
                send('capacity','fault','fault-'+link,link=link,start=8,ends=9,capacity=actual,receipt='bench')
            decisions = []
            for (name, route), amount in zip(ROUTES.items(), quota):
                for link in route:
                    contract = name + link
                    send('contract','sign',contract,link=link,tenant=name,generation=1,start=8,ends=9,
                         guarantee=6,burst_allowed=False)
                    reserved = send('capacity','reserve','reserve-'+contract,link=link,tenant=name,start=8,ends=9,amount=amount)
                    admitted = send('contract','admit','admit-'+contract,contract=contract,at=8,amount=amount)
                    decisions.append((contract, reserved['decision'], admitted['decision']))
            rates = rows(db, "SELECT tenant, link, amount FROM flow_admissions WHERE status='accepted' ORDER BY tenant,link")
            caps = [limit(db, link,8,9) for link in ('L','R')]
            db.close()
            report[policy] = {'capacity':caps,'decisions':decisions,'actual':rates,'replay':replay(path)}
    return report


def verify(report):
    assert all(case['replay'] == {'decisions':16,'divergences':[],'verified':True} for case in report.values())
    assert all(all(step[1:] == ('reservation_active','flow_admitted') for step in case['decisions'])
               for case in report.values())
    assert report['uniform']['capacity'] == report['joint']['capacity'] == report['local']['capacity'] == [9,7]
    assert report['raised-right']['capacity'] == [9,10]
    assert [row['amount'] for row in report['uniform']['actual']] == [3,3,3,3]
    assert [row['amount'] for row in report['joint']['actual']] == [6,3,3,4]
    assert [row['amount'] for row in report['local']['actual']] == [5,4,4,3]
    assert [row['amount'] for row in report['raised-right']['actual']] == [5,4,4,6]


if __name__ == '__main__':
    result = exercise()
    verify(result)
    print(json.dumps(result, indent=2, sort_keys=True))
