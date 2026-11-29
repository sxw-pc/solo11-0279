"""Shared-rate sheets: one fair integer vector per tick, committed atomically.

A sheet covers a single maintenance tick.  Every tenant must deliver the same
actual integer rate on each of its fixed branches, never above its contracted
ceiling and never below the requested common minimum.  The vector is always
solved from the current ledger snapshot and redeemed with native reservations
and admissions in one all-or-nothing commit: if any real operation refuses,
nothing lands.  If link evidence or existing obligations have been superseded,
the caller must recompute from the current snapshot instead of consuming the
original sheet.
"""
import hashlib
import json

from . import capacity, contract
from .store import one, rows

SCHEMA='''
CREATE TABLE IF NOT EXISTS shared_sheets(id TEXT PRIMARY KEY,at INTEGER NOT NULL,policy TEXT NOT NULL,minimum INTEGER NOT NULL,vector TEXT NOT NULL,snapshot TEXT NOT NULL,status TEXT NOT NULL);
'''

POLICIES=('uniform','joint','local')
MAX_TENANTS=12
MAX_LINKS=8
MIN_RATE=1
MAX_RATE=16


def members_of(tenants):
    links=sorted({link for t in tenants for link in t['links']})
    return links,{link:sorted(t['tenant'] for t in tenants if link in t['links']) for link in links}


def uniform_vector(tenants,budget):
    """Highest integer rate every tenant can redeem on all of its branches."""
    links,members=members_of(tenants)
    level=min(t['cap'] for t in tenants)
    for link in links:level=min(level,budget[link]//len(members[link]))
    return {t['tenant']:level for t in tenants}


def local_vector(tenants,budget):
    """Per-link integer water-filling (ties by tenant id), then per-tenant min."""
    links,members=members_of(tenants)
    cap={t['tenant']:t['cap'] for t in tenants}
    earned={}
    for link in links:
        group=members[link]
        level=0
        top=max(cap[t] for t in group)
        while level<top and sum(min(level+1,cap[t]) for t in group)<=budget[link]:level+=1
        alloc={t:min(level,cap[t]) for t in group}
        spare=budget[link]-sum(alloc.values())
        for t in group:
            if not spare:break
            if alloc[t]<cap[t]:alloc[t]+=1;spare-=1
        for t in group:earned.setdefault(t,[]).append(alloc[t])
    return {t['tenant']:min(earned[t['tenant']]) for t in tenants}


def joint_vector(tenants,budget,minimum):
    """Lexicographically largest sorted rate vector; ties favour smaller ids.

    Rates are integers, so after the common water level stalls some tenants
    can still rise individually.  Whoever sits on a tight link may have to
    stay behind; each candidate hold-out is solved recursively and the best
    sorted vector wins, so integer slack on every link is redistributed
    jointly instead of independently per link.
    """
    links,_=members_of(tenants)
    cap={t['tenant']:t['cap'] for t in tenants}
    route={t['tenant']:tuple(t['links']) for t in tenants}
    order=sorted(route)
    memo={}

    def better(candidate,incumbent):
        if incumbent is None:return True
        left,right=sorted(candidate.values()),sorted(incumbent.values())
        if left!=right:return left>right
        return tuple(candidate[t] for t in order)>tuple(incumbent[t] for t in order)

    def solve(frozen,free,level):
        key=(tuple(sorted(frozen.items())),tuple(sorted(free)),level)
        if key in memo:return memo[key]
        frozen=dict(frozen);free=set(free)
        while free:
            def remaining():
                return {link:budget[link]-sum(rate for t,rate in frozen.items() if link in route[t])
                        -level*sum(1 for t in free if link in route[t]) for link in links}
            rem=remaining()
            common=min(cap[t] for t in free)
            for link in links:
                count=sum(1 for t in free if link in route[t])
                if count:common=min(common,level+rem[link]//count)
            level=common
            rem=remaining()
            raisable={t for t in free if cap[t]>level and all(rem[link]>=1 for link in route[t])}
            if len(raisable)<len(free):
                for t in free-raisable:frozen[t]=level
                free=raisable
                continue
            tight={link for link in links if 0<rem[link]<sum(1 for t in free if link in route[t])}
            candidates=sorted({t for t in free if any(link in tight for link in route[t])})
            best=None
            for t in candidates:
                result=solve({**frozen,t:level},free-{t},level)
                if better(result,best):best=result
            memo[key]=best
            return best
        memo[key]=frozen
        return frozen

    return solve({},frozenset(order),minimum)


def snapshot(db,at,tenants):
    """Fingerprint of the link evidence and obligations the sheet consumes."""
    links=sorted({link for t in tenants for link in t['links']})
    tids=sorted({t['tenant'] for t in tenants})
    link_slots=','.join('?'*len(links))
    tenant_slots=','.join('?'*len(tids))
    evidence={
        'links':rows(db,f'SELECT * FROM links WHERE id IN ({link_slots}) ORDER BY id',links),
        'faults':rows(db,f"SELECT * FROM fault_windows WHERE link IN ({link_slots}) AND status='active' AND start<? AND ends>? ORDER BY id",(*links,at+1,at)),
        'reservations':rows(db,f"SELECT * FROM reservations WHERE link IN ({link_slots}) AND status IN ('active','review') AND start<? AND ends>? ORDER BY id",(*links,at+1,at)),
        'contracts':rows(db,f"SELECT * FROM tenant_contracts WHERE link IN ({link_slots}) AND tenant IN ({tenant_slots}) AND status='active' AND start<=? AND ends>? ORDER BY id",(*links,*tids,at,at)),
        'admissions':rows(db,f"SELECT * FROM flow_admissions WHERE link IN ({link_slots}) AND at=? AND status='accepted' ORDER BY id",(*links,at)),
    }
    raw=json.dumps(evidence,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]


def _validate(x):
    if not isinstance(x.get('at'),int) or isinstance(x.get('at'),bool) or x['at']<0:return 'at'
    if x.get('policy') not in POLICIES:return 'policy'
    minimum=x.get('minimum')
    if not isinstance(minimum,int) or isinstance(minimum,bool) or not MIN_RATE<=minimum<=MAX_RATE:return 'minimum'
    tenants=x.get('tenants')
    if not isinstance(tenants,list) or not 1<=len(tenants)<=MAX_TENANTS:return 'tenants'
    seen,links=set(),set()
    for t in tenants:
        if not isinstance(t,dict):return 'tenant'
        tid,tlinks,tcap=t.get('tenant'),t.get('links'),t.get('cap')
        if not isinstance(tid,str) or not tid or tid in seen:return 'tenant'
        if not isinstance(tlinks,list) or not tlinks or len(set(tlinks))!=len(tlinks):return 'links'
        if any(not isinstance(link,str) or not link for link in tlinks):return 'links'
        if not isinstance(tcap,int) or isinstance(tcap,bool) or not MIN_RATE<=tcap<=MAX_RATE:return 'cap'
        seen.add(tid);links.update(tlinks)
    if len(links)>MAX_LINKS:return 'links'
    return None


def handle(db,x):
    if x.get('op')!='file':return {'decision':'unknown_operation'}
    problem=_validate(x)
    if problem:return {'decision':'sheet_invalid','reason':problem}
    at,tenants=x['at'],x['tenants']
    contracts={}
    for t in tenants:
        for link in t['links']:
            if capacity.limit(db,link,at,at+1) is None:
                return {'decision':'sheet_branch_conflict','reason':'unknown_link','tenant':t['tenant'],'link':link}
            bound=contract.active_contract(db,t['tenant'],link,at)
            if not bound:
                return {'decision':'sheet_branch_conflict','reason':'missing_contract','tenant':t['tenant'],'link':link}
            if t['cap']>bound['guarantee']:
                return {'decision':'sheet_branch_conflict','reason':'cap_exceeds_guarantee','tenant':t['tenant'],'link':link,'guarantee':bound['guarantee']}
            contracts[(t['tenant'],link)]=bound['id']
    snap=snapshot(db,at,tenants)
    if x.get('snapshot') is not None and x['snapshot']!=snap:
        return {'decision':'sheet_snapshot_stale','snapshot':snap}
    links,members=members_of(tenants)
    budget={}
    for link in links:
        admitted=one(db,"SELECT SUM(amount) n FROM flow_admissions WHERE link=? AND at=? AND status='accepted'",(link,at))['n'] or 0
        budget[link]=max(0,min(capacity.available(db,link,at,at+1),capacity.limit(db,link,at,at+1)-admitted))
    minimum=x['minimum']
    if any(minimum>t['cap'] for t in tenants) or any(minimum*len(members[link])>budget[link] for link in links):
        return {'decision':'sheet_infeasible','snapshot':snap}
    if x['policy']=='uniform':vector=uniform_vector(tenants,budget)
    elif x['policy']=='local':vector=local_vector(tenants,budget)
    else:vector=joint_vector(tenants,budget,minimum)
    if any(rate<minimum for rate in vector.values()):
        return {'decision':'sheet_infeasible','snapshot':snap}
    sheet_id=x.get('id') or x['event_id']
    routes={t['tenant']:sorted(t['links']) for t in tenants}
    sequence=[(tid,link) for tid in sorted(routes) for link in routes[tid]]
    db.execute('SAVEPOINT shared_sheet_commit')
    receipts=[]
    refused=None
    for tid,link in sequence:
        result=capacity.handle(db,{'op':'reserve','id':f'{sheet_id}:reserve:{tid}:{link}','link':link,'tenant':tid,
                                   'start':at,'ends':at+1,'amount':vector[tid]})
        receipts.append({'tenant':tid,'link':link,'amount':vector[tid],'reservation':result['decision']})
        if result['decision']!='reservation_active':refused=result;break
    if refused is None:
        for step,(tid,link) in enumerate(sequence):
            result=contract.handle(db,{'op':'admit','id':f'{sheet_id}:admit:{tid}:{link}','contract':contracts[(tid,link)],
                                       'at':at,'amount':vector[tid]})
            receipts[step]['admission']=result['decision']
            if result['decision']!='flow_admitted':refused=result;break
    if refused is not None:
        db.execute('ROLLBACK TO shared_sheet_commit')
        db.execute('RELEASE shared_sheet_commit')
        return {'decision':'sheet_commit_refused','refused':refused,'snapshot':snap}
    db.execute('RELEASE shared_sheet_commit')
    db.execute('INSERT INTO shared_sheets VALUES(?,?,?,?,?,?,?)',
               (sheet_id,at,x['policy'],minimum,json.dumps(vector,sort_keys=True),snap,'filed'))
    return {'decision':'sheet_filed','policy':x['policy'],'vector':vector,'sorted':sorted(vector.values()),
            'snapshot':snap,'receipts':receipts}
