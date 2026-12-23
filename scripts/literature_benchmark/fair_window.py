"""Common-scenario rolling exchanges on a pressure0 witness. No future trace inputs."""
from collections import Counter
from itertools import combinations
from care_flow import rearrange,VARIANTS
from care_model import CARE,Config
from exact import _assign_beds
from evaluation import state_rows,check_assignment
from multistage_policy import visible_features
from multistage_policy_v2 import legacy_waiting_cost
from clinical_los_policy import clinical_paths
from dual_policy import factory

ARMS=('full','one_price','no_fair','no_debt','short','no_return')
GROUPS=('high','low','prot','ordinary')
def groups(r):
    h=r['score']>=4
    return ('high' if h else 'low','prot' if h or r['initial_score']>=4 else 'ordinary')

def period(rows,z,prev,plan,debt,moves):
    """Add one increment per observation; debt and moves are local to this path."""
    v=Counter()
    for r in rows:
        i=r['pid'];h=r['score']>=4;p=h or r['initial_score']>=4
        if i not in plan:
            v['wait']+=r['W'];v['wait_h']+=int(h);v['wait_initial']+=int(r['initial_score']>=4)
            v['tail']+=int(r['initial_score']<4 and r['wait_steps']>=6)
            v['queue']+=1
            continue
        bad=z[plan[i]]!=r['zone']
        if bad:
            v['D']+=1;v['Dhigh' if h else 'Dlow']+=1;v['Dprot' if p else 'Dordinary']+=1
            step=1+min(6,debt[i])
            v['F']+=step
            if p:v['Fprot']+=step
            debt[i]+=1
        if i in prev and prev[i]!=plan[i]:
            v['R']+=1;v['Mhigh' if h else 'Mlow']+=1;v['Mprot' if p else 'Mordinary']+=1
            v['cross' if bad else 'back']+=1
            v['repeat']+=int(moves[i]>0);moves[i]+=1
    return v
def mark(rows,z,prev,plan):return period(rows,z,prev,plan,Counter(),Counter())
def rank(v,name):
    return (v['R'],0 if name=='one_price' else v['cross']+2*v['repeat'],v['D'],
            0 if name=='no_debt' else v['Fprot'],0 if name=='no_debt' else v['F'],v['wait'])
def blocks(v,b,name):
    keys=['wait','wait_h','wait_initial','tail','queue','R','D','Dhigh','Dlow','Dprot','Dordinary']
    if name!='no_fair':keys.extend('M'+g for g in GROUPS)
    if name!='no_debt':keys.extend(('F','Fprot'))
    return [k for k in keys if v[k]>b[k]]
def valid(rows,z,prev,base,a):
    if a.keys()!=base.keys() or len(set(a.values()))!=len(a) or not set(a.values())<=z.keys():return False
    for r in rows:
        i=r['pid']
        if i not in a:continue
        if i in prev and z[a[i]]==z[prev[i]] and a[i]!=prev[i]:return False
        if z[base[i]]==r['zone'] and z[a[i]]!=r['zone']:
            if 'prot' in groups(r) or (i in prev and z[prev[i]]==r['zone']):return False
    return mark(rows,z,prev,base)==mark(rows,z,prev,a)
def alternatives(rows,z,prev,base,debt,moves,pressure):
    """One canonical candidate per mechanism, keeping the original as a witness."""
    by={r['pid']:r for r in rows};ward={i:z[b] for i,b in base.items()}
    old={i:z[b] for i,b in prev.items()};pref={i:by[i]['zone'] for i in base}
    gr={i:groups(by[i]) for i in base}
    movable=sorted(i for i in base if ward[i]!=pref[i] and ward[i]!=old.get(i))
    unused=sorted({z[b] for b in z.keys()-set(base.values())})
    def dur(i):return by[i]['remaining_est_steps']
    def cost(i):return (1+min(3,moves[i])+int(i in prev))*dur(i)
    def press(g):return pressure.get(g,0)
    best={}
    def offer(kind,key,i,g,j=None):
        if kind in best and key<=best[kind][0]:return
        dest={i:g}
        if j is not None:dest[j]=ward[i]
        best[kind]=(key,dest)
    for i in movable:
        for g in unused:
            if g not in (old.get(i),pref[i],ward[i]):
                offer('empty',((press(ward[i])-press(g))*cost(i),cost(i)),i,g)
    for i,j in combinations(movable,2):
        if ward[i]==ward[j] or ward[i] in (old.get(j),pref[j]) or ward[j] in (old.get(i),pref[i]):continue
        offer('swap',((press(ward[i])-press(ward[j]))*(cost(i)-cost(j)),abs(cost(i)-cost(j))),i,ward[j],j)
    stays=sorted(i for i in prev if old[i]==ward[i]!=pref[i])
    for i in sorted(prev):
        if old[i]==ward[i] or old[i]==pref[i]:continue
        for j in stays:
            if old[j]!=old[i] or gr[i]!=gr[j]:continue
            fewer=int(moves[i]>0)-int(moves[j]>0)
            if ward[i]==pref[i]:
                if pref[j]==pref[i] and 'ordinary' in gr[i]:
                    offer('return',(fewer,debt[j]-debt[i],dur(j)-dur(i)),i,old[i],j)
            elif ward[i]!=pref[j]:
                offer('mover',(fewer,moves[i]-moves[j],dur(i)-dur(j)),i,old[i],j)
    new=sorted(i for i in base.keys()-prev.keys() if 'ordinary' in gr[i])
    for i in new:
        if ward[i]==pref[i]:continue
        for j in new:
            if pref[i]==pref[j]==ward[j]:
                offer('first',(abs(dur(i)-dur(j)),dur(i)),i,ward[j],j)
    ans=[]
    for k,(_,dest) in sorted(best.items()):
        a=_assign_beds(ward|dest,z,prev)
        assert valid(rows,z,prev,base,a),k
        ans.append((k,a))
    return ans

def root_info(rows,z,prev,plan,debt,moves):
    d=debt.copy();m=moves.copy()
    return period(rows,z,prev,plan,d,m),d,m

class FairPolicy(CARE):
    def __init__(self,*args,variant,**kwargs):
        assert variant in ARMS+('disabled',)
        super().__init__(*args,care=Config(),**kwargs)
        self.variant=variant;self.decisions=[]
    def value(self,state,worlds,candidate,initial,H):
        z,M,ad,t,arr=state
        c0,d0,m0=initial
        total=Counter()
        for w in worlds:
            d=d0.copy();m=m0.copy();plan=candidate
            patients=w['patients'];history=list(arr)
            a=dict(ad);a.update({i:t for i in plan if i not in a})
            # The anchor has already charged t; every candidate has its same R,D,roster.
            policy=factory(Counter(),terminal=False)(self.pressure,self.total_occupied,self.total_regret,
                                                    self.total_low_admitted,self.total_score_loss)
            total.update(c0)
            for h in range(t+1,t+H+1):
                prev={i:b for i,b in plan.items() if a[i]+patients[i]['service_steps']>h}
                rows=state_rows(w,h,prev,a);visible_features(rows,patients,self.design,a,prev,h)
                history.append(sum(r['arrival']==h and r['pid'] not in prev for r in rows))
                legacy_waiting_cost(rows,prev,a,h,self.prior_forecast,z,history)
                plan=policy(rows,z,prev,M)
                total.update(period(rows,z,prev,plan,d,m))
                a.update({i:h for i in plan.keys()-prev.keys()})
        return total
    def decide(self,rows,zones,prev,M,admitted,tick,arrivals):
        z=zones;t=tick;before=self.move_counts.copy();debt=self.debt.copy()
        base=super().decide(rows,z,prev,M,admitted,tick,arrivals)
        stats=self.opportunities;record={'kind':'keep'};self.decisions.append(record)
        if self.variant=='disabled' or t==59:return base
        opts=alternatives(rows,z,prev,base,debt,before,self.pressure)
        if self.variant=='no_return':opts=[v for v in opts if v[0]!='return']
        for name in ('neutral','route'):
            r,_=rearrange(rows,z,prev,base,admitted,t,arrivals,self.forecast,self.design,self.knots,debt,before,VARIANTS[name])
            if r!=base:opts.append((name,r))
        unique={'keep':base};seen={tuple(sorted((i,z[b]) for i,b in base.items()))}
        for k,a in opts:
            key=tuple(sorted((i,z[b]) for i,b in a.items()))
            if key in seen:continue
            assert valid(rows,z,prev,base,a)
            seen.add(key);unique[k]=a;stats['option_'+k]+=1
        if len(unique)==1:return base
        stats['screened']+=1;stats['alternatives']+=len(unique)-1
        state=(z,M,admitted,t,arrivals);start=(self.seed*1000003+t*9176+291083)%2**32
        roots={k:root_info(rows,z,prev,a,debt,before) for k,a in unique.items()}
        assert roots['keep'][1]==self.debt and roots['keep'][2]==self.move_counts
        def draw(h,n,offset):
            return clinical_paths(rows,prev,admitted,t,arrivals,h,n,(start+offset)%2**32,self.forecast,self.knots,'clinical',beds=len(z))
        config=self.variant;h=min(3,59-t);worlds=draw(h,4,0)
        ref=self.value(state,worlds,base,roots['keep'],h)
        finalists=[]
        for k,a in unique.items():
            if k=='keep':continue
            v=self.value(state,worlds,a,roots[k],h)
            if v!=ref:stats['distinguishable']+=1
            bad=blocks(v,ref,config)
            if bad:
                stats.update('first_reject_'+item for item in bad);continue
            if rank(v,config)<=rank(ref,config):
                finalists.append((rank(v,config),k))
        if not finalists:return base
        _,k=min(finalists);a=unique[k];stats['confirmed']+=1
        H=min(3 if config=='short' else 6,59-t);worlds=draw(H,6,1730845297)
        ref=self.value(state,worlds,base,roots['keep'],H)
        v=self.value(state,worlds,a,roots[k],H)
        bad=blocks(v,ref,config)
        if bad:stats.update('check_reject_'+item for item in bad)
        if bad or rank(v,config)>=rank(ref,config):
            stats['rejected']+=1;return base
        assert check_assignment(rows,z,prev,M,a)[1:2]==check_assignment(rows,z,prev,M,base)[1:2]
        assert valid(rows,z,prev,base,a)
        stats['changed']+=1;stats['action_'+k]+=1
        for metric in ('R','cross','back','repeat','Mhigh','Mlow','Mprot','Mordinary','D','F','Fprot','wait','tail'):
            stats['gain_'+metric]+=ref[metric]-v[metric]
        self.debt=roots[k][1];self.move_counts=roots[k][2]
        record.update(kind=k,delta={j:v[j]-ref[j] for j in set(ref)|set(v)})
        by={r['pid']:r for r in rows}
        exposure=sum(max(1,by[i]['remaining_est_steps'])*(100+self.pressure.get(z[b],0)) for i,b in a.items() if z[b]!=by[i]['zone'])
        self.last_audit.update(pre_window_cost=self.last_audit['forecast_cost'],forecast_cost=exposure,candidate_path='fair_'+k)
        return a
