import json
import sqlite3
import tempfile
from pathlib import Path

BUSINESS_TABLES = ('links','capacity_samples','fault_windows','reservations',
                   'tenant_contracts','burst_loans','flow_admissions','congestion_windows',
                   'flow_evidence','compensation_cases','shared_sheets')

def connect(path):
    from . import capacity, contract, congestion, shared_rates
    db=sqlite3.connect(path)
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY,subsystem TEXT NOT NULL,payload TEXT NOT NULL,decision TEXT NOT NULL)')
    for schema in (capacity.SCHEMA,contract.SCHEMA,congestion.SCHEMA,shared_rates.SCHEMA):db.executescript(schema)
    db.commit()
    return db

def one(db,sql,args=()):
    row=db.execute(sql,args).fetchone()
    return dict(row) if row else None

def rows(db,sql,args=()):
    return [dict(x) for x in db.execute(sql,args).fetchall()]

def run(db,subsystem,event):
    from . import capacity, contract, congestion, shared_rates
    if subsystem not in ('capacity','contract','congestion','shared'):
        raise ValueError('unknown subsystem')
    if not isinstance(event,dict) or not event.get('event_id') or not event.get('op'):
        raise ValueError('event_id and op required')
    raw=json.dumps(event,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    try:
        db.execute('BEGIN IMMEDIATE')
        old=one(db,'SELECT * FROM events WHERE id=?',(event['event_id'],))
        if old:
            db.rollback()
            return json.loads(old['decision']) if old['subsystem']==subsystem and old['payload']==raw else {'decision':'event_identity_conflict'}
        handler={'capacity':capacity,'contract':contract,'congestion':congestion,'shared':shared_rates}[subsystem]
        result=handler.handle(db,event)
        db.execute('INSERT INTO events VALUES(?,?,?,?)',(event['event_id'],subsystem,raw,json.dumps(result,ensure_ascii=False,sort_keys=True)))
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise

def replay(path):
    original=connect(path)
    events=rows(original,'SELECT * FROM events ORDER BY rowid')
    with tempfile.TemporaryDirectory() as folder:
        fresh=connect(str(Path(folder)/'fresh.sqlite'))
        divergences=[]
        for e in events:
            actual=run(fresh,e['subsystem'],json.loads(e['payload']))
            if actual!=json.loads(e['decision']):divergences.append({'event':e['id'],'expected':json.loads(e['decision']),'actual':actual})
        for table in BUSINESS_TABLES:
            left=rows(original,f'SELECT * FROM {table} ORDER BY rowid')
            right=rows(fresh,f'SELECT * FROM {table} ORDER BY rowid')
            if left!=right:divergences.append({'table':table,'expected_count':len(left),'actual_count':len(right)})
        original.close();fresh.close()
    return {'verified':not divergences,'decisions':len(events),'divergences':divergences}
