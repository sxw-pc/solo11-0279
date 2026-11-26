from .store import one, rows

SCHEMA='''
CREATE TABLE IF NOT EXISTS links(id TEXT PRIMARY KEY,generation INTEGER NOT NULL,capacity INTEGER NOT NULL,status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS capacity_samples(id TEXT PRIMARY KEY,link TEXT NOT NULL,generation INTEGER NOT NULL,at INTEGER NOT NULL,capacity INTEGER NOT NULL,source TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fault_windows(id TEXT PRIMARY KEY,link TEXT NOT NULL,start INTEGER NOT NULL,ends INTEGER NOT NULL,capacity INTEGER NOT NULL,receipt TEXT NOT NULL,status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reservations(id TEXT PRIMARY KEY,link TEXT NOT NULL,tenant TEXT NOT NULL,start INTEGER NOT NULL,ends INTEGER NOT NULL,amount INTEGER NOT NULL,status TEXT NOT NULL);
'''

def overlap(a,b,c,d):
    return a<d and c<b

def limit(db,link,start,ends):
    item=one(db,'SELECT * FROM links WHERE id=?',(link,))
    if not item:return None
    faults=rows(db,"SELECT capacity FROM fault_windows WHERE link=? AND status='active' AND start<? AND ends>?",(link,ends,start))
    return min([item['capacity']]+[f['capacity'] for f in faults])

def promised(db,link,start,ends,except_id=None):
    items=rows(db,"SELECT * FROM reservations WHERE link=? AND status IN ('active','review') AND start<? AND ends>?",(link,ends,start))
    items=[r for r in items if r['id']!=except_id]
    boundaries=sorted({start,ends,*[max(start,r['start']) for r in items],*[min(ends,r['ends']) for r in items]})
    return max((sum(r['amount'] for r in items if r['start']<=a and r['ends']>=b)
                for a,b in zip(boundaries,boundaries[1:])),default=0)

def available(db,link,start,ends,include_loans=False):
    if start>=ends:return None
    reservations=rows(db,"SELECT start,ends,amount FROM reservations WHERE link=? AND status IN ('active','review') AND start<? AND ends>?",(link,ends,start))
    loans=rows(db,"SELECT start,ends,amount FROM burst_loans WHERE link=? AND status='active' AND start<? AND ends>?",(link,ends,start)) if include_loans else []
    faults=rows(db,"SELECT start,ends FROM fault_windows WHERE link=? AND status='active' AND start<? AND ends>?",(link,ends,start))
    boundaries=sorted({start,ends,*[max(start,r['start']) for r in reservations+loans+faults],
                       *[min(ends,r['ends']) for r in reservations+loans+faults]})
    margins=[]
    for a,b in zip(boundaries,boundaries[1:]):
        cap=limit(db,link,a,b)
        if cap is None:return None
        used=sum(r['amount'] for r in reservations+loans if r['start']<=a and r['ends']>=b)
        margins.append(cap-used)
    return min(margins)

def reconcile(db,link,start,ends):
    cap=limit(db,link,start,ends)
    outstanding=promised(db,link,start,ends)
    status='review' if cap is None or outstanding>cap else 'active'
    db.execute("UPDATE reservations SET status=? WHERE link=? AND start<? AND ends>? AND status IN ('active','review')",(status,link,ends,start))
    db.execute("UPDATE burst_loans SET status='review' WHERE link=? AND status='active' AND start<? AND ends>?",(link,ends,start))
    db.execute("UPDATE flow_admissions SET status='review' WHERE link=? AND status='accepted' AND at>=? AND at<?",(link,start,ends))
    db.execute("UPDATE compensation_cases SET status='review' WHERE window IN (SELECT id FROM congestion_windows WHERE link=? AND start<? AND ends>?) AND status='settled'",(link,ends,start))
    return status

def handle(db,x):
    op=x['op']
    if op=='sample':
        if x['capacity']<=0 or x['generation']<1 or not x.get('source'):
            return {'decision':'invalid_sample'}
        old=one(db,'SELECT * FROM links WHERE id=?',(x['link'],))
        if old and x['generation']<=old['generation']:
            return {'decision':'stale_capacity_generation','current':old['generation']}
        db.execute('INSERT INTO capacity_samples VALUES(?,?,?,?,?,?)',(x['id'],x['link'],x['generation'],x['at'],x['capacity'],x['source']))
        db.execute("INSERT INTO links VALUES(?,?,?,'active') ON CONFLICT(id) DO UPDATE SET generation=excluded.generation,capacity=excluded.capacity,status='active'",(x['link'],x['generation'],x['capacity']))
        existing=rows(db,"SELECT start,ends FROM reservations WHERE link=? AND status IN ('active','review')",(x['link'],))
        for r in existing:reconcile(db,x['link'],r['start'],r['ends'])
        return {'decision':'capacity_adopted','generation':x['generation'],'capacity':x['capacity']}
    if op=='fault':
        if not one(db,'SELECT 1 FROM links WHERE id=?',(x['link'],)) or x['start']>=x['ends'] or x['capacity']<0 or not x.get('receipt'):
            return {'decision':'fault_denied'}
        db.execute("INSERT INTO fault_windows VALUES(?,?,?,?,?,?,'active')",(x['id'],x['link'],x['start'],x['ends'],x['capacity'],x['receipt']))
        status=reconcile(db,x['link'],x['start'],x['ends'])
        return {'decision':'fault_capacity_reduced','reservation_status':status,'effective_capacity':limit(db,x['link'],x['start'],x['ends'])}
    if op=='restore':
        fault=one(db,'SELECT * FROM fault_windows WHERE id=?',(x['fault'],))
        if not fault or fault['status']!='active' or x['at']<fault['ends'] or not x.get('receipt'):
            return {'decision':'restore_denied'}
        db.execute("UPDATE fault_windows SET status='restored' WHERE id=?",(fault['id'],))
        status=reconcile(db,fault['link'],fault['start'],fault['ends'])
        return {'decision':'capacity_restored','reservation_status':status}
    if op=='reserve':
        if x['start']>=x['ends'] or x['amount']<=0:return {'decision':'invalid_reservation'}
        spare=available(db,x['link'],x['start'],x['ends'])
        if spare is None:return {'decision':'unknown_link'}
        if x['amount']>spare:
            return {'decision':'reservation_denied','available':max(0,spare)}
        spare_with_loans=available(db,x['link'],x['start'],x['ends'],include_loans=True)
        db.execute("INSERT INTO reservations VALUES(?,?,?,?,?,?,'active')",(x['id'],x['link'],x['tenant'],x['start'],x['ends'],x['amount']))
        if spare_with_loans is not None and x['amount']>spare_with_loans:
            db.execute("UPDATE burst_loans SET status='review' WHERE link=? AND status='active' AND start<? AND ends>?",(x['link'],x['ends'],x['start']))
            db.execute("UPDATE flow_admissions SET status='review' WHERE link=? AND loan IN (SELECT id FROM burst_loans WHERE link=? AND status='review') AND status='accepted' AND at>=? AND at<?",(x['link'],x['link'],x['start'],x['ends']))
        return {'decision':'reservation_active','available':spare-x['amount']}
    if op=='release':
        reservation=one(db,'SELECT * FROM reservations WHERE id=?',(x['reservation'],))
        if not reservation or reservation['status'] not in ('active','review') or x['at']<reservation['ends']:
            return {'decision':'release_denied'}
        db.execute("UPDATE reservations SET status='released' WHERE id=?",(reservation['id'],))
        return {'decision':'reservation_released'}
    return {'decision':'unknown_operation'}
