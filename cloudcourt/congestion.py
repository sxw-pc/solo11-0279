from .capacity import limit
from .store import one, rows

SCHEMA='''
CREATE TABLE IF NOT EXISTS congestion_windows(id TEXT PRIMARY KEY,link TEXT NOT NULL,start INTEGER NOT NULL,ends INTEGER NOT NULL,generation INTEGER NOT NULL,status TEXT NOT NULL,reason TEXT);
CREATE TABLE IF NOT EXISTS flow_evidence(id TEXT PRIMARY KEY,window TEXT NOT NULL,tenant TEXT NOT NULL,at INTEGER NOT NULL,amount INTEGER NOT NULL,source TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS compensation_cases(id TEXT PRIMARY KEY,window TEXT NOT NULL,tenant TEXT NOT NULL,amount INTEGER NOT NULL,liable TEXT NOT NULL,status TEXT NOT NULL,generation INTEGER NOT NULL);
'''

def peak_by_time(db,window):
    evidence=rows(db,'SELECT at,SUM(amount) amount FROM flow_evidence WHERE window=? GROUP BY at ORDER BY at',(window['id'],))
    return evidence

def handle(db,x):
    op=x['op']
    if op=='window':
        if x['start']>=x['ends'] or limit(db,x['link'],x['start'],x['ends']) is None:
            return {'decision':'window_denied'}
        db.execute("INSERT INTO congestion_windows VALUES(?,?,?,?,1,'observing',NULL)",(x['id'],x['link'],x['start'],x['ends']))
        return {'decision':'window_observing'}
    if op=='flow':
        window=one(db,'SELECT * FROM congestion_windows WHERE id=?',(x['window'],))
        if not window or not window['start']<=x['at']<window['ends'] or x['amount']<0 or not x.get('source'):
            return {'decision':'flow_evidence_denied'}
        db.execute('INSERT INTO flow_evidence VALUES(?,?,?,?,?,?)',(x['id'],x['window'],x['tenant'],x['at'],x['amount'],x['source']))
        if window['status'] in ('judged','settled'):
            db.execute("UPDATE congestion_windows SET status='review',generation=generation+1,reason='late_evidence' WHERE id=?",(window['id'],))
            db.execute("UPDATE compensation_cases SET status='review' WHERE window=? AND status='settled'",(window['id'],))
            return {'decision':'late_evidence_reopened'}
        return {'decision':'flow_evidence_recorded'}
    if op=='judge':
        window=one(db,'SELECT * FROM congestion_windows WHERE id=?',(x['window'],))
        if not window or window['status'] not in ('observing','review'):
            return {'decision':'judgement_denied'}
        samples=peak_by_time(db,window)
        if len(samples)<2:return {'decision':'evidence_window_incomplete'}
        cap=limit(db,window['link'],window['start'],window['ends'])
        if not all(s['amount']>cap for s in samples):
            db.execute("UPDATE congestion_windows SET status='cleared',reason='no_sustained_congestion' WHERE id=?",(window['id'],))
            return {'decision':'congestion_not_proven'}
        faults=rows(db,"SELECT * FROM fault_windows WHERE link=? AND status='active' AND start<? AND ends>?",(window['link'],window['ends'],window['start']))
        reservations=rows(db,"SELECT * FROM reservations WHERE link=? AND status IN ('active','review') AND start<? AND ends>?",(window['link'],window['ends'],window['start']))
        contract_totals={}
        for r in reservations:
            contract_totals[r['tenant']]=contract_totals.get(r['tenant'],0)+r['amount']
        total_reserved=sum(contract_totals.values())
        deficits=max(0,total_reserved-cap)
        actual=rows(db,'SELECT tenant,at,SUM(amount) amount FROM flow_evidence WHERE window=? GROUP BY tenant,at',(window['id'],))
        liability=[]
        if faults and deficits:
            loss=deficits*(window['ends']-window['start'])
            shares=[(tenant,loss*guarantee//total_reserved,loss*guarantee%total_reserved)
                    for tenant,guarantee in sorted(contract_totals.items())]
            remainder=loss-sum(amount for _,amount,_ in shares)
            bonus={tenant for tenant,_,_ in sorted(shares,key=lambda row:(-row[2],row[0]))[:remainder]}
            for tenant,amount,_ in shares:
                amount+=int(tenant in bonus)
                if amount:liability.append((tenant,amount,'platform'))
        else:
            excess_by_tenant={}
            for item in actual:
                admitted=one(db,"SELECT SUM(amount) n FROM flow_admissions WHERE tenant=? AND link=? AND at=? AND status='accepted'",(item['tenant'],window['link'],item['at']))['n'] or 0
                excess=max(0,item['amount']-admitted)
                excess_by_tenant[item['tenant']]=max(excess_by_tenant.get(item['tenant'],0),excess)
            for tenant,excess in sorted(excess_by_tenant.items()):
                if excess:liability.append((tenant,excess*(window['ends']-window['start']),'tenant'))
        db.execute("UPDATE compensation_cases SET status='superseded' WHERE window=? AND status IN ('proposed','review')",(window['id'],))
        for tenant,amount,liable in liability:
            case_id=f"{window['id']}:{window['generation']}:{tenant}"
            db.execute("INSERT INTO compensation_cases VALUES(?,?,?,?,?,'proposed',?)",(case_id,window['id'],tenant,amount,liable,window['generation']))
        db.execute("UPDATE congestion_windows SET status='judged',reason=? WHERE id=?",('platform_fault' if faults else 'tenant_excess',window['id']))
        return {'decision':'congestion_judged','liability':len(liability),'reason':'platform_fault' if faults else 'tenant_excess'}
    if op=='settle':
        case=one(db,'SELECT * FROM compensation_cases WHERE id=?',(x['case'],))
        window=one(db,'SELECT * FROM congestion_windows WHERE id=?',(case['window'],)) if case else None
        if not case or case['status']!='proposed' or not window or window['status']!='judged' or case['generation']!=window['generation']:
            return {'decision':'settlement_denied'}
        db.execute("UPDATE compensation_cases SET status='settled' WHERE id=?",(case['id'],))
        pending=one(db,"SELECT 1 FROM compensation_cases WHERE window=? AND generation=? AND status='proposed'",(window['id'],window['generation']))
        if not pending:db.execute("UPDATE congestion_windows SET status='settled' WHERE id=?",(window['id'],))
        return {'decision':'compensation_settled','amount':case['amount'],'liable':case['liable']}
    if op=='degrade':
        window=one(db,'SELECT * FROM congestion_windows WHERE id=?',(x['window'],))
        if not window or window['status']!='settled' or x['start']<window['ends'] or x['start']>=x['ends'] or x['capacity']<0:
            return {'decision':'degrade_denied'}
        old=one(db,'SELECT capacity FROM links WHERE id=?',(window['link'],))
        if not old or x['capacity']>=old['capacity']:
            return {'decision':'degrade_denied'}
        db.execute("INSERT INTO fault_windows VALUES(?,?,?,?,?,?,'active')",(x['id'],window['link'],x['start'],x['ends'],x['capacity'],f"settled:{window['id']}:{window['generation']}"))
        from .capacity import reconcile
        reconcile(db,window['link'],x['start'],x['ends'])
        return {'decision':'future_capacity_reduced','capacity':x['capacity']}
    return {'decision':'unknown_operation'}
