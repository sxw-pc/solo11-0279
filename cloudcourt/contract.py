from .capacity import limit, available
from .store import one, rows

SCHEMA='''
CREATE TABLE IF NOT EXISTS tenant_contracts(id TEXT PRIMARY KEY,tenant TEXT NOT NULL,link TEXT NOT NULL,generation INTEGER NOT NULL,start INTEGER NOT NULL,ends INTEGER NOT NULL,guarantee INTEGER NOT NULL,burst_allowed INTEGER NOT NULL,status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS burst_loans(id TEXT PRIMARY KEY,contract TEXT NOT NULL,link TEXT NOT NULL,tenant TEXT NOT NULL,start INTEGER NOT NULL,ends INTEGER NOT NULL,amount INTEGER NOT NULL,status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS flow_admissions(id TEXT PRIMARY KEY,contract TEXT NOT NULL,loan TEXT,link TEXT NOT NULL,tenant TEXT NOT NULL,at INTEGER NOT NULL,amount INTEGER NOT NULL,status TEXT NOT NULL);
'''

def active_contract(db,tenant,link,at):
    return one(db,"SELECT * FROM tenant_contracts WHERE tenant=? AND link=? AND status='active' AND start<=? AND ends>? ORDER BY generation DESC LIMIT 1",(tenant,link,at,at))

def reservation_amount(db,tenant,link,at):
    record=one(db,"SELECT SUM(amount) n FROM reservations WHERE tenant=? AND link=? AND status='active' AND start<=? AND ends>?",(tenant,link,at,at))
    return record['n'] or 0

def loan_amount(db,tenant,link,at):
    record=one(db,"SELECT SUM(amount) n FROM burst_loans WHERE tenant=? AND link=? AND status='active' AND start<=? AND ends>?",(tenant,link,at,at))
    return record['n'] or 0

def handle(db,x):
    op=x['op']
    if op=='sign':
        if x['start']>=x['ends'] or x['guarantee']<=0 or x['generation']<1 or limit(db,x['link'],x['start'],x['ends']) is None:
            return {'decision':'contract_denied'}
        old=one(db,'SELECT * FROM tenant_contracts WHERE id=?',(x['id'],))
        if old and (old['tenant'],old['link'])!=(x['tenant'],x['link']):return {'decision':'contract_identity_conflict'}
        if old and x['generation']<=old['generation']:return {'decision':'stale_contract'}
        db.execute("INSERT INTO tenant_contracts VALUES(?,?,?,?,?,?,?,?,'active') ON CONFLICT(id) DO UPDATE SET generation=excluded.generation,start=excluded.start,ends=excluded.ends,guarantee=excluded.guarantee,burst_allowed=excluded.burst_allowed,status='active'",(x['id'],x['tenant'],x['link'],x['generation'],x['start'],x['ends'],x['guarantee'],int(bool(x['burst_allowed']))))
        if old:
            db.execute("UPDATE flow_admissions SET status='review' WHERE contract=? AND status='accepted'",(x['id'],))
        return {'decision':'contract_active'}
    if op=='borrow':
        c=one(db,'SELECT * FROM tenant_contracts WHERE id=?',(x['contract'],))
        if not c or c['status']!='active' or not c['burst_allowed'] or x['start']<c['start'] or x['ends']>c['ends'] or x['start']>=x['ends'] or x['amount']<=0:
            return {'decision':'loan_denied'}
        spare=available(db,c['link'],x['start'],x['ends'],include_loans=True)
        if spare is None or spare<x['amount']:
            return {'decision':'loan_denied','available':max(0,spare or 0)}
        db.execute("INSERT INTO burst_loans VALUES(?,?,?,?,?,?,?,'active')",(x['id'],c['id'],c['link'],c['tenant'],x['start'],x['ends'],x['amount']))
        return {'decision':'loan_active','available':spare-x['amount']}
    if op=='admit':
        c=one(db,'SELECT * FROM tenant_contracts WHERE id=?',(x['contract'],))
        if not c or c['status']!='active' or not c['start']<=x['at']<c['ends'] or x['amount']<=0:
            return {'decision':'flow_denied'}
        reserve=reservation_amount(db,c['tenant'],c['link'],x['at'])
        guarantee=min(c['guarantee'],reserve)
        loan=loan_amount(db,c['tenant'],c['link'],x['at'])
        used=one(db,"SELECT SUM(amount) n FROM flow_admissions WHERE tenant=? AND link=? AND at=? AND status='accepted'",(c['tenant'],c['link'],x['at']))['n'] or 0
        cap=limit(db,c['link'],x['at'],x['at']+1)
        all_used=one(db,"SELECT SUM(amount) n FROM flow_admissions WHERE link=? AND at=? AND status='accepted'",(c['link'],x['at']))['n'] or 0
        if used+x['amount']>guarantee+loan or all_used+x['amount']>cap:
            return {'decision':'flow_denied','tenant_available':max(0,guarantee+loan-used),'link_available':max(0,cap-all_used)}
        loan_id=None
        if used+x['amount']>guarantee:
            active=one(db,"SELECT id FROM burst_loans WHERE tenant=? AND link=? AND status='active' AND start<=? AND ends>? ORDER BY id LIMIT 1",(c['tenant'],c['link'],x['at'],x['at']))
            loan_id=active['id'] if active else None
        db.execute("INSERT INTO flow_admissions VALUES(?,?,?,?,?,?,?,'accepted')",(x['id'],c['id'],loan_id,c['link'],c['tenant'],x['at'],x['amount']))
        return {'decision':'flow_admitted','from_burst':loan_id is not None}
    if op=='repay':
        loan=one(db,'SELECT * FROM burst_loans WHERE id=?',(x['loan'],))
        if not loan or loan['status'] not in ('active','review') or x['at']<loan['ends']:
            return {'decision':'repay_denied'}
        db.execute("UPDATE burst_loans SET status='repaid' WHERE id=?",(loan['id'],))
        return {'decision':'loan_repaid'}
    return {'decision':'unknown_operation'}
