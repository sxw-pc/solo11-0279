import json
import tempfile
import unittest
from pathlib import Path

import cloudcourt
from cloudcourt.store import connect, one, rows, run, replay

ROOT=Path(__file__).resolve().parents[1]

class CloudCourtTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/'court.sqlite'
        self.db=connect(str(self.path))
    def tearDown(self):
        self.db.close();self.tmp.cleanup()
    def fixture(self,name):
        events=json.loads((ROOT/'fixtures'/f'{name}.json').read_text(encoding='utf-8'))
        return [run(self.db,x['subsystem'],x) for x in events]
    def normal(self):
        self.fixture('capacity-normal');self.fixture('contract-normal')

    def test_module_comes_from_this_repo(self):
        self.assertEqual(Path(cloudcourt.__file__).resolve().parents[1],ROOT)
        print('module_file',cloudcourt.__file__)
    def test_capacity_generation_and_reservation_collision(self):
        results=self.fixture('capacity-failure')
        self.assertEqual(results[-3]['decision'],'fault_capacity_reduced')
        self.assertEqual(results[-2]['decision'],'stale_capacity_generation')
        self.assertEqual(results[-1]['decision'],'reservation_denied')
        self.assertEqual(one(self.db,"SELECT status FROM reservations WHERE id='reserve-a'")['status'],'review')
    def test_contract_burst_cannot_steal_guarantee(self):
        self.normal()
        self.assertEqual(one(self.db,"SELECT amount FROM burst_loans WHERE id='loan-a'")['amount'],20)
        result=run(self.db,'contract',{'event_id':'excess-loan','op':'borrow','id':'excess-loan','contract':'contract-a','start':10,'ends':30,'amount':11})
        self.assertEqual(result,{'decision':'loan_denied','available':10})
        self.assertEqual(one(self.db,"SELECT status FROM flow_admissions WHERE id='flow-b'")['status'],'accepted')
    def test_nonoverlapping_reservations_share_capacity(self):
        run(self.db,'capacity',{'event_id':'link-b','op':'sample','id':'link-b','link':'link-b','generation':1,'at':0,'capacity':100,'source':'fabric-probe'})
        for rid,start,ends in [('early',10,15),('late',15,20)]:
            self.assertEqual(run(self.db,'capacity',{'event_id':rid,'op':'reserve','id':rid,'link':'link-b','tenant':rid,'start':start,'ends':ends,'amount':60})['decision'],'reservation_active')
        result=run(self.db,'capacity',{'event_id':'spanning','op':'reserve','id':'spanning','link':'link-b','tenant':'spanning','start':10,'ends':20,'amount':40})
        self.assertEqual(result,{'decision':'reservation_active','available':0})
    def test_flow_retry_and_conflict_do_not_double_debit(self):
        self.normal()
        x={'event_id':'flow-a','op':'admit','id':'flow-a','contract':'contract-a','at':15,'amount':50,'subsystem':'contract'}
        self.assertEqual(run(self.db,'contract',x)['decision'],'flow_admitted')
        self.assertEqual(run(self.db,'contract',dict(x,amount=51))['decision'],'event_identity_conflict')
        self.assertEqual(one(self.db,"SELECT COUNT(*) n FROM flow_admissions WHERE id='flow-a'")['n'],1)
    def test_borrowed_window_repayment_preserves_old_flow_receipt(self):
        self.normal()
        result=run(self.db,'contract',{'event_id':'repay-on-time','op':'repay','loan':'loan-a','at':30})
        self.assertEqual(result['decision'],'loan_repaid')
        self.assertEqual(one(self.db,"SELECT status FROM burst_loans WHERE id='loan-a'")['status'],'repaid')
        self.assertEqual(one(self.db,"SELECT status FROM flow_admissions WHERE id='flow-a'")['status'],'accepted')
        self.assertEqual(run(self.db,'contract',{'event_id':'new-flow-after-repay','op':'admit','id':'new-flow-after-repay','contract':'contract-a','at':30,'amount':1})['decision'],'flow_denied')
    def test_fault_changes_contract_and_loan_decision(self):
        self.normal();self.fixture('capacity-failure')
        results=self.fixture('contract-failure')
        self.assertEqual([x['decision'] for x in results[-3:]],['loan_denied','flow_denied','repay_denied'])
        self.assertEqual(one(self.db,"SELECT status FROM burst_loans WHERE id='loan-a'")['status'],'review')
    def test_single_peak_is_not_sustained_congestion(self):
        self.normal();results=self.fixture('congestion-normal')
        self.assertEqual(results[-1]['decision'],'congestion_not_proven')
        self.assertEqual(one(self.db,"SELECT COUNT(*) n FROM compensation_cases WHERE window='window-quiet'")['n'],0)
    def test_platform_fault_produces_and_reopens_liability(self):
        results=self.fixture('congestion-failure')
        decisions=[x['decision'] for x in results]
        self.assertEqual(decisions.count('congestion_judged'),2)
        self.assertEqual(decisions.count('compensation_settled'),4)
        self.assertIn('late_evidence_reopened',decisions)
        self.assertEqual(decisions[-2:],["future_capacity_reduced","reservation_denied"])
        self.assertEqual(one(self.db,"SELECT status FROM compensation_cases WHERE id='window-fault:1:tenant-a'")['status'],'superseded')
        self.assertEqual(one(self.db,"SELECT liable FROM compensation_cases WHERE id='window-fault:2:tenant-a'")['liable'],'platform')
        cases=rows(self.db,"SELECT amount FROM compensation_cases WHERE window='window-fault' AND generation=2")
        self.assertEqual(sum(x['amount'] for x in cases),100)
    def test_tenant_excess_has_different_liability_from_platform_fault(self):
        self.normal()
        run(self.db,'contract',{'event_id':'flow-a-16','op':'admit','id':'flow-a-16','contract':'contract-a','at':16,'amount':50})
        run(self.db,'contract',{'event_id':'flow-b-16','op':'admit','id':'flow-b-16','contract':'contract-b','at':16,'amount':30})
        make=lambda event_id,op,**kw:run(self.db,'congestion',{'event_id':event_id,'op':op,**kw})
        self.assertEqual(make('tenant-window','window',id='tenant-window',link='link-a',start=10,ends=20)['decision'],'window_observing')
        for at in (15,16):
            make(f'tenant-a-{at}','flow',id=f'tenant-a-{at}',window='tenant-window',tenant='tenant-a',at=at,amount=70,source='switch-counter')
            make(f'tenant-b-{at}','flow',id=f'tenant-b-{at}',window='tenant-window',tenant='tenant-b',at=at,amount=50,source='switch-counter')
        result=make('tenant-judge','judge',window='tenant-window')
        self.assertEqual(result,{'decision':'congestion_judged','liability':2,'reason':'tenant_excess'})
        self.assertEqual({x['liable'] for x in rows(self.db,"SELECT liable FROM compensation_cases WHERE window='tenant-window'")},{'tenant'})
    def test_new_guarantee_preempts_only_conflicting_burst_and_reviews_flow(self):
        self.normal()
        small=run(self.db,'capacity',{'event_id':'reserve-small','op':'reserve','id':'reserve-small','link':'link-a','tenant':'tenant-c','start':10,'ends':30,'amount':10})
        self.assertEqual(small['decision'],'reservation_active')
        self.assertEqual(one(self.db,"SELECT status FROM burst_loans WHERE id='loan-a'")['status'],'active')
        large=run(self.db,'capacity',{'event_id':'reserve-large','op':'reserve','id':'reserve-large','link':'link-a','tenant':'tenant-d','start':10,'ends':30,'amount':20})
        self.assertEqual(large['decision'],'reservation_active')
        self.assertEqual(one(self.db,"SELECT status FROM burst_loans WHERE id='loan-a'")['status'],'review')
        self.assertEqual(one(self.db,"SELECT status FROM flow_admissions WHERE id='flow-a'")['status'],'review')
        self.assertEqual(one(self.db,"SELECT status FROM flow_admissions WHERE id='flow-b'")['status'],'accepted')
    def test_wrong_tenant_flow_cannot_use_other_reservation(self):
        self.normal()
        result=run(self.db,'contract',{'event_id':'contract-c','op':'sign','id':'contract-c','tenant':'tenant-c','link':'link-a','generation':1,'start':10,'ends':30,'guarantee':10,'burst_allowed':False})
        self.assertEqual(result['decision'],'contract_active')
        self.assertEqual(run(self.db,'contract',{'event_id':'flow-c','op':'admit','id':'flow-c','contract':'contract-c','at':15,'amount':1})['decision'],'flow_denied')
    def test_fault_restore_does_not_need_new_sample(self):
        self.fixture('capacity-failure')
        result=run(self.db,'capacity',{'event_id':'restore-1','op':'restore','fault':'fault-1','at':20,'receipt':'repair-1'})
        self.assertEqual(result['decision'],'capacity_restored')
        self.assertEqual(one(self.db,"SELECT status FROM reservations WHERE id='reserve-a'")['status'],'active')
    def test_settled_congestion_reduces_future_reservation(self):
        self.fixture('congestion-failure')
        fault=one(self.db,"SELECT * FROM fault_windows WHERE id='degrade-future'")
        self.assertEqual((fault['capacity'],fault['receipt']),(80,'settled:window-fault:2'))
        self.assertEqual(one(self.db,"SELECT COUNT(*) n FROM reservations WHERE id='future-reserve'")['n'],0)
    def test_replay_all_business_tables(self):
        for kind in ('normal','failure'):
            for sub in ('capacity','contract','congestion'):self.fixture(f'{sub}-{kind}')
        result=replay(str(self.path))
        self.assertTrue(result['verified'],result['divergences'])
        self.assertEqual(result['decisions'],35)

if __name__=='__main__':unittest.main()
