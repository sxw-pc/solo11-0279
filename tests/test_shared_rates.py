import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cloudcourt.__main__ import main
from cloudcourt.capacity import limit
from cloudcourt.shared_rates import snapshot
from cloudcourt.store import connect, one, rows, run, replay

ROOT=Path(__file__).resolve().parents[1]

TENANTS=[{'tenant':'A','links':['L'],'cap':6},
         {'tenant':'B','links':['L','R'],'cap':6},
         {'tenant':'C','links':['R'],'cap':6}]


class SharedRatesTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
    def tearDown(self):
        self.tmp.cleanup()

    def ledger(self,name,right_fault=7,skip=()):
        path=Path(self.tmp.name)/name
        db=connect(str(path))
        def send(sub,op,key,**values):
            return run(db,sub,{'event_id':key,'id':key,'op':op,**values})
        for link,rating,actual in [('L',11,9),('R',12,right_fault)]:
            send('capacity','sample','sample-'+link,link=link,generation=1,at=0,capacity=rating,source='bench')
            send('capacity','fault','fault-'+link,link=link,start=8,ends=9,capacity=actual,receipt='bench')
        for tenant,links in [('A',('L',)),('B',('L','R')),('C',('R',))]:
            for link in links:
                contract=tenant+link
                if contract in skip:continue
                send('contract','sign','contract-'+contract,link=link,tenant=tenant,generation=1,
                     start=8,ends=9,guarantee=6,burst_allowed=False)
        return db,path,send

    def sheet(self,db,key,policy,minimum=1,cap=6,token=None):
        event={'event_id':key,'id':key,'op':'file','at':8,'policy':policy,'minimum':minimum,
               'tenants':[dict(t,cap=cap) for t in TENANTS]}
        if token is not None:event['snapshot']=token
        return run(db,'shared',event)

    def admitted(self,db):
        return [r['amount'] for r in rows(db,"SELECT tenant,link,amount FROM flow_admissions WHERE status='accepted' ORDER BY tenant,link")]

    def test_uniform_and_joint_authorizations_land_native_rates(self):
        db,path,_=self.ledger('uniform.sqlite')
        decision=self.sheet(db,'sheet-uniform','uniform')
        self.assertEqual(decision['decision'],'sheet_filed')
        self.assertEqual(decision['vector'],{'A':3,'B':3,'C':3})
        self.assertEqual(decision['sorted'],[3,3,3])
        self.assertEqual([(r['tenant'],r['link'],r['amount'],r['reservation'],r['admission']) for r in decision['receipts']],
                         [('A','L',3,'reservation_active','flow_admitted'),
                          ('B','L',3,'reservation_active','flow_admitted'),
                          ('B','R',3,'reservation_active','flow_admitted'),
                          ('C','R',3,'reservation_active','flow_admitted')])
        self.assertEqual(self.admitted(db),[3,3,3,3])
        self.assertEqual([limit(db,link,8,9) for link in ('L','R')],[9,7])
        db.close()
        self.assertEqual(replay(str(path))['divergences'],[])

        db,path,_=self.ledger('joint.sqlite')
        decision=self.sheet(db,'sheet-joint','joint')
        self.assertEqual(decision['decision'],'sheet_filed')
        self.assertEqual(decision['vector'],{'A':6,'B':3,'C':4})
        self.assertEqual(decision['sorted'],[3,4,6])
        self.assertEqual(self.admitted(db),[6,3,3,4])
        totals={r['link']:r['n'] for r in rows(db,"SELECT link,SUM(amount) n FROM flow_admissions WHERE status='accepted' GROUP BY link")}
        self.assertEqual(totals,{'L':9,'R':7})
        db.close()
        self.assertEqual(replay(str(path))['divergences'],[])

    def test_local_path_commits_a_worse_sheet_and_joint_corrects_it(self):
        db,path,_=self.ledger('local.sqlite')
        decision=self.sheet(db,'sheet-local','local')
        self.assertEqual(decision['decision'],'sheet_filed')
        self.assertEqual(decision['vector'],{'A':5,'B':4,'C':3})
        self.assertEqual(self.admitted(db),[5,4,4,3])
        db.close()
        self.assertEqual(replay(str(path))['divergences'],[])

        db,path,_=self.ledger('joint.sqlite')
        decision=self.sheet(db,'sheet-joint','joint')
        self.assertEqual(decision['decision'],'sheet_filed')
        self.assertEqual(decision['vector'],{'A':6,'B':3,'C':4})
        self.assertEqual(self.admitted(db),[6,3,3,4])
        db.close()
        self.assertEqual(replay(str(path))['divergences'],[])
        self.assertGreater(sorted(decision['vector'].values()),[3,4,5])

    def test_raised_right_fault_recomputes_production_sheet(self):
        path=Path(self.tmp.name)/'raised.sqlite'
        argv=['cloudcourt','shared','--db',str(path),'--fixture',str(ROOT/'fixtures'/'shared-raised-right.json')]
        out=io.StringIO()
        with mock.patch.object(sys,'argv',argv),contextlib.redirect_stdout(out):
            main()
        decisions=json.loads(out.getvalue())
        self.assertEqual(decisions[-1]['decision'],'sheet_filed')
        self.assertEqual(decisions[-1]['vector'],{'A':5,'B':4,'C':6})
        db=connect(str(path))
        self.assertEqual(self.admitted(db),[5,4,4,6])
        self.assertEqual([limit(db,link,8,9) for link in ('L','R')],[9,10])
        db.close()
        self.assertEqual(replay(str(path))['divergences'],[])

    def test_conflict_or_unsatisfiable_minimum_commits_nothing(self):
        db,_,_=self.ledger('floor.sqlite')
        decision=self.sheet(db,'sheet-floor','uniform',minimum=4)
        self.assertEqual(decision['decision'],'sheet_infeasible')
        self.assertEqual(one(db,'SELECT COUNT(*) n FROM reservations')['n'],0)
        self.assertEqual(one(db,'SELECT COUNT(*) n FROM flow_admissions')['n'],0)
        db.close()

        db,_,_=self.ledger('cap.sqlite')
        decision=self.sheet(db,'sheet-cap','joint',cap=7)
        self.assertEqual(decision['decision'],'sheet_branch_conflict')
        self.assertEqual(decision['reason'],'cap_exceeds_guarantee')
        self.assertEqual(one(db,'SELECT COUNT(*) n FROM flow_admissions')['n'],0)
        db.close()

        db,_,_=self.ledger('missing.sqlite',skip=('BR',))
        decision=self.sheet(db,'sheet-missing','joint')
        self.assertEqual(decision['decision'],'sheet_branch_conflict')
        self.assertEqual(decision['reason'],'missing_contract')
        self.assertEqual(one(db,'SELECT COUNT(*) n FROM flow_admissions')['n'],0)
        db.close()

        db,_,send=self.ledger('refused.sqlite')
        send('capacity','reserve','reserve-pre',link='L',tenant='A',start=8,ends=9,amount=6)
        send('contract','admit','admit-pre',contract='contract-AL',at=8,amount=6)
        decision=self.sheet(db,'sheet-refused','uniform')
        self.assertEqual(decision['decision'],'sheet_commit_refused')
        self.assertEqual(decision['refused']['decision'],'flow_denied')
        self.assertEqual(one(db,'SELECT COUNT(*) n FROM reservations')['n'],1)
        self.assertEqual(one(db,'SELECT COUNT(*) n FROM flow_admissions')['n'],1)
        self.assertEqual(one(db,'SELECT COUNT(*) n FROM shared_sheets')['n'],0)
        db.close()

    def test_repeat_conflict_and_cold_replay_are_distinguished(self):
        db,path,_=self.ledger('replay.sqlite')
        token=snapshot(db,8,TENANTS)
        event={'event_id':'sheet-joint','id':'sheet-joint','op':'file','at':8,'policy':'joint','minimum':1,
               'snapshot':token,'tenants':TENANTS}
        first=run(db,'shared',event)
        self.assertEqual(first['decision'],'sheet_filed')
        self.assertEqual(first['snapshot'],token)
        second=run(db,'shared',dict(event))
        self.assertEqual(second,first)
        self.assertEqual(one(db,'SELECT COUNT(*) n FROM flow_admissions')['n'],4)
        conflict=run(db,'shared',dict(event,minimum=2))
        self.assertEqual(conflict['decision'],'event_identity_conflict')
        stale=run(db,'shared',dict(event,event_id='sheet-next',id='sheet-next'))
        self.assertEqual(stale['decision'],'sheet_snapshot_stale')
        recomputed=run(db,'shared',dict(event,event_id='sheet-after',id='sheet-after',snapshot=stale['snapshot']))
        self.assertEqual(recomputed['decision'],'sheet_infeasible')
        self.assertEqual(one(db,'SELECT COUNT(*) n FROM shared_sheets')['n'],1)
        db.close()
        result=replay(str(path))
        self.assertTrue(result['verified'],result['divergences'])
        self.assertEqual(result['decisions'],11)


if __name__=='__main__':unittest.main()
