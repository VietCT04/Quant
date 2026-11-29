"""Run black-box identification on the frozen public lead-trader tape."""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
from time import perf_counter

import numpy as np
import polars as pl

from .latent_data import FEATURES, GAP_EDGES, build
from .latent_fixtures import run_fixtures
from .latent_policy import intensity_fit, intensity_score, mark_scores, ridge, target_profile
from .decision_fit import model as fit_logit
from .latent_states import (changepoint_scores, component_change, fit_covariate_change, fit_states,
                            markov_baseline, marks, pack, posterior_groups)
from scipy.special import expit

DAY=86400000
STATE_MODELS=(("hmm_2",2,1),("hmm_4",4,1),("hmm_6",6,1),("hsmm_4_min3",4,3))


def save(out, name, records):
    pl.from_dicts(records, infer_schema_length=None).write_csv(out/(name+".csv"))


def folds(symbol, starts, ends=None):
    d=np.asarray(starts)//DAY
    u=np.unique(d)
    cut=u[min(len(u)-1,max(1,int(len(u)*.67)))]*DAY
    upper=starts if ends is None else ends
    yield "date", np.flatnonzero(upper<cut), np.flatnonzero(starts>=cut)
    bins=np.array([int.from_bytes(sha256(s.encode()).digest()[:4],"big")%3 for s in symbol])
    for i in range(3):
        yield f"symbol_{i}", np.flatnonzero(bins!=i),np.flatnonzero(bins==i)


def raw_inputs(frame):
    x=frame.select(FEATURES).to_numpy().copy()
    x[:,3]=np.log(np.maximum(x[:,3],1e-5))
    x=x/np.array([.01,.02,.3,.7,.01,.02])[None,:]
    context=frame["inventory"].to_numpy()/100.
    return np.nan_to_num(np.column_stack([x, np.arcsinh(context), np.isfinite(context)]),
                         nan=0, posinf=5, neginf=-5).clip(-5,5)


def state_study(panel, focus, out):
    streams=panel.partition_by("stream",maintain_order=True)
    symbols=[t["symbol"][0] for t in streams]
    starts=np.array([t["ms"][0] for t in streams])
    codes=pack([marks(t["side"].to_numpy(),t["cash"].to_numpy(),t["gap"].to_numpy()) for t in streams])
    cov=pack([raw_inputs(t) for t in streams],0.)
    valid_market=pack([t["mark"].is_finite().to_numpy() for t in streams],False)
    covered=pack([t["covered"].to_numpy() for t in streams],False)
    trading=pl.read_parquet(focus/"executions.parquet").select("order_id","action","peak_fraction","held_side")
    metrics, coefficients, summaries = [], [], []
    timeline=None
    for fold,tr,ts in folds(symbols,starts):
        reference=codes[tr]
        test=codes[ts]
        keep=test[:,1:]>=0
        scopes=(("all",keep),("certified_pairs",keep&covered[ts,1:]&covered[ts,:-1]))
        fitted={}
        for label,k,dwell in STATE_MODELS:
            s=fit_states(reference,k,dwell)
            score=s.messages(test)[2]
            for scope,mask in scopes:
                metrics.append(dict(fold=fold,model=label,scope=scope,n=int(mask.sum()),nll=float(-score[:,1:][mask].mean())))
            fitted[label]=s
        base=markov_baseline(reference,test)
        for label,prob in (("markov",base),("changepoint_08",changepoint_scores(test,reference)[0][:,1:]),
                           ("changepoint_20",changepoint_scores(test,reference,hazard=.2)[0][:,1:])):
            for scope,mask in scopes:
                metrics.append(dict(fold=fold,model=label,scope=scope,n=int(mask.sum()),
                                    nll=float(-np.log(prob[mask]).mean())))
        # Choose the state count by a penalized training likelihood, excluding
        # the explicit-duration variant which has a different exit topology.
        def train_objective(item):
            name,s=item
            k=len(s.groups)
            ll=s.messages(reference)[2][reference>=0].sum()
            return -ll+.5*(k*(k-1)+23*k+k-1)*np.log(np.sum(reference>=0))
        name,s=min(((n,m) for n,m in fitted.items() if n.startswith("hmm_")),key=train_objective)
        _,_,expected,_=s.messages(reference,backward=True)
        train_valid=valid_market[tr][...,None,None]
        expected=expected*train_valid
        labels=("static","market","market_inventory")
        chosen={}
        confident=None
        for label, n in zip(labels,(0,6,8)):
            if n:
                beta=fit_covariate_change(s.transition,expected,cov[tr,:,:n])
                dynamic=component_change(s.transition,beta,cov[ts,:,:n])
                for k,b in zip((*FEATURES,"signed_inventory_asinh","inventory_known"),beta):
                    coefficients.append(dict(fold=fold,base=name,model=label,variable=k,exit_odds_ratio=float(np.exp(b))))
            else:
                dynamic=None
            prior,alpha,ll=s.messages(test,dynamic)
            eval_scope=keep&valid_market[ts,1:]
            switch=np.sign(test[:,1:]//12-.5)!=np.sign(test[:,:-1]//12-.5)
            buy=prior[:,1:]@s.emission[:,12:].sum(1)
            side_buy=test[:,1:]>=12
            side_loss=-np.log(np.where(side_buy,buy,1-buy))
            if label=="static":
                confident=alpha[:,:-1].max(-1)>=.75
            for scope, mask in (("market_matched",eval_scope),("observed_side_switch_given_previous_confident",eval_scope&confident&switch)):
                if mask.any():
                    metrics.append(dict(fold=fold,model=f"io_{label}",scope=scope,n=int(mask.sum()),
                                        nll=float(-ll[:,1:][mask].mean()),side_nll=float(side_loss[mask].mean()),base=name))
            chosen[label]=(prior,alpha,ll)
        if fold=="date":
            p,online,_=chosen["static"]
            _, smooth, _, _=s.messages(test,backward=True)
            p,online,smooth=[posterior_groups(a,s.groups) for a in (p,online,smooth)]
            change=changepoint_scores(test,reference)[1]
            entries=[]
            for k,idx in enumerate(ts):
                t=streams[int(idx)]
                n=t.height
                entries.append(t.with_columns(
                    pl.Series("predictive_state",p[k,:n].argmax(-1)),
                    pl.Series("online_state",online[k,:n].argmax(-1)),
                    pl.Series("offline_state",smooth[k,:n].argmax(-1)),
                    pl.Series("online_confidence",online[k,:n].max(-1)),
                    pl.Series("offline_confidence",smooth[k,:n].max(-1)),
                    pl.Series("changepoint_p",change[k,:n]),
                    *[pl.Series(f"online_p{j}",online[k,:n,j]) for j in range(len(s.emission))]))
            timeline=pl.concat(entries).join(trading,on="order_id",how="left")
            timeline.write_parquet(out/"state-timelines.parquet")
            for k,b in enumerate(s.emission):
                obs=timeline.filter(pl.col("online_state")==k)
                counts=obs["action"].value_counts().to_dicts()
                row=dict(state=k,orders=obs.height,coins=obs["symbol"].n_unique(),
                         modeled_buy_probability=float(b[12:].sum()), modeled_large_probability=float(b.reshape(2,3,4)[:,2,:].sum()),
                         modeled_lt5s_probability=float(b.reshape(6,4)[:,:2].sum()),stay_probability=float(s.transition[k,k]),
                         online_offline_agreement=float((obs["online_state"]==obs["offline_state"]).mean()))
                row.update({r["action"]:r["count"] for r in counts if r["action"] is not None})
                summaries.append(row)
    save(out,"state-validation",metrics)
    save(out,"transition-functions",coefficients)
    save(out,"state-profiles",summaries)
    return timeline


def market_inputs(x):
    x=np.array(x,dtype=float,copy=True)
    x[:,3]=np.log(np.maximum(x[:,3],1e-5))
    return np.nan_to_num(x/np.array([.01,.02,.3,.7,.01,.02]),nan=0,posinf=5,neginf=-5).clip(-5,5)


def make_clock(age, side, last_cash, qty, prev_px, mark, x, variant):
    age, side, last_cash, qty, prev_px, mark=np.broadcast_arrays(age,side,last_cash,qty,prev_px,mark)
    # Missing quotes can establish no market signal. The last booked price
    # remains available as a separate past inventory valuation proxy.
    p=np.where(np.isfinite(mark),mark,prev_px)
    inventory=np.arcsinh(qty*p/100).clip(-7,7)
    young=(age[:,None]<np.array(GAP_EDGES)).astype(float)
    h=np.column_stack([young,young*side[:,None],side,np.log1p(last_cash/20).clip(0,6)])
    grid=np.log(p/prev_px)*400
    g=np.column_stack([np.abs(grid).clip(0,6),grid.clip(-6,6)])
    cols=[np.ones(len(age))]
    if "history" in variant:
        cols.append(h)
    if "inventory" in variant:
        cols.append(inventory)
    if "market" in variant:
        cols.append(x)
    if variant=="grid":
        cols.append(g)
    return np.column_stack(cols)


def matrix_clock(t, variant):
    vals=[t[c].to_numpy() for c in ("age","last_side","last_cash","inventory","last_price","mark")]
    return make_clock(*vals,market_inputs(t.select(FEATURES).to_numpy()),variant)


def calibration(t, rates):
    life=t["life_id"].to_numpy()
    total=rates*t["dt"].to_numpy()
    events=np.flatnonzero(t["mark_event"].to_numpy())
    c=np.cumsum(total)
    path_start=np.r_[0,np.flatnonzero(life[1:]!=life[:-1])+1]
    prev_total=np.r_[0.,c[:-1]]
    first=path_start[np.searchsorted(path_start,events,side="right")-1]
    lower=np.maximum(first,np.r_[0,events[:-1]+1])
    increments=c[events]-prev_total[lower]
    # Time rescaling describes calibration on the observed support; missing
    # market intervals removed from scoring have no assigned hazard.
    return dict(rescaled_q50=float(np.median(increments)),rescaled_q90=float(np.quantile(increments,.9)),
                rescaled_under_p50=float(np.mean(increments<=np.log(2))))


def clock_study(tape, paths, out, rollout_count):
    records, curves, simulations, fitted = [], [], [], {}
    path_sym=paths["symbol"].to_list()
    life=paths["life_id"].to_numpy()
    stamps=paths["start"].to_numpy()
    ends=paths["end"].to_numpy()
    for fold,tr,ts in folds(path_sym,stamps,ends):
        ref=tape.filter(pl.col("life_id").is_in(life[tr].tolist()))
        tgt=tape.filter(pl.col("life_id").is_in(life[ts].tolist()))
        # Fit on the same market-ready support when comparing explanatory blocks.
        ready=pl.col("mark").is_finite()&pl.col("ret_1m").is_finite()
        marked_ref,marked_tgt=ref.filter(ready),tgt.filter(ready)
        for variant in ("constant","history","inventory","grid","market","history_inventory",
                        "history_market","history_inventory_market"):
            for scope in (("verified_clock","market_matched") if variant in ("constant","history","inventory","history_inventory") else ("market_matched",)):
                a,b=(ref,tgt) if scope=="verified_clock" else (marked_ref,marked_tgt)
                x=matrix_clock(a,variant)
                coef=intensity_fit(x,a["dt"].to_numpy(),a["mark_event"].to_numpy(),cap=18000)
                x=matrix_clock(b,variant)
                score=intensity_score(x,b["dt"].to_numpy(),b["mark_event"].to_numpy(),coef)
                score.update(calibration(b,np.exp(x@coef).sum(-1)))
                init=b["age"].to_numpy()>=30
                start=intensity_score(x[init],b["dt"].to_numpy()[init],b["mark_event"].to_numpy()[init],coef)
                score.update(start_events=start["events"],start_nll=start["marked_nll_per_event"])
                records.append(dict(fold=fold,scope=scope,variant=variant,**score))
                fitted[scope,variant]=coef
        targets=target_study_fold(ref,tgt,paths,fold,out)
        if fold in ("date","symbol_0","symbol_1","symbol_2"):
            paths_test=paths[ts]
            r, c = rollouts(ref,tgt,paths_test,fold,fitted,targets,rollout_count)
            simulations.extend(r)
            curves.extend(c)
        print("Clock",fold,len(records),"scores",len(simulations),"rollouts",flush=True)
    save(out,"clock-validation",records)
    save(out,"rollout-metrics",simulations)
    pl.from_dicts(curves,infer_schema_length=None).write_parquet(out/"rollout-inventory.parquet")


def target_inputs(t, paths):
    e=t.filter(pl.col("mark_event")!=0).sort("life_id","end").join(
        paths.select("life_id","opening_price"),on="life_id",how="left")
    x=market_inputs(e.select(FEATURES).to_numpy())[:,[0,1,2,4]]
    px=e["opening_price"].to_numpy()/100.
    inv=e["inventory"].to_numpy()*px
    order=e["event_qty"].to_numpy()*px
    prev=e["last_side"].to_numpy()*e["last_cash"].to_numpy()/100
    life=e["life_id"].to_numpy()
    reset=np.r_[True,life[1:]!=life[:-1]]
    return e,inv,order,x,prev,reset


def target_study_fold(ref,tgt,paths,fold,out):
    _,inv,order,x,prev,reset=target_inputs(ref,paths)
    e,i,y,z,last,ts=target_inputs(tgt,paths)
    # Marks remain observed (including uncovered bars), while market drivers
    # fall back to centered values when they are unavailable.
    a, b = np.column_stack([np.ones(len(x)),x]), np.column_stack([np.ones(len(z)),z])
    baselines=(("persistent_clip",np.column_stack([np.ones(len(x)),prev]),np.column_stack([np.ones(len(z)),last])),
               ("inventory_only",np.column_stack([np.ones(len(x)),inv]),np.column_stack([np.ones(len(z)),i])),
               ("inventory_and_market",np.column_stack([a,inv]),np.column_stack([b,i])))
    metrics=[]
    for name,d,f in baselines:
        coef=ridge(d,order)
        score=mark_scores(y,f@coef,np.mean((order-d@coef)**2))
        metrics.append(dict(fold=fold,model=name,**score))
    model=None
    for label,train_drivers,test_drivers in (("target_no_market",a[:,:1],b[:,:1]),("target_market",a,b)):
        profile=target_profile(inv,order,train_drivers,reset)
        best=min(profile,key=lambda pair:pair[1])[0]
        for fitted, cost in profile:
            prior, post, mu, var, pvar=fitted.filter(i,y,test_drivers,ts)
            score=mark_scores(y,mu,var)
            metrics.append(dict(fold=fold,model=label,speed=fitted.speed,selected=fitted is best,
                train_nll=cost,retention=fitted.retention,process_sd=np.sqrt(fitted.process_variance),
                order_sd=np.sqrt(fitted.order_variance),**score))
            if fold=="date" and fitted is best:
                retrospective=fitted.smooth(prior,post,pvar,ts)
                e.select("symbol","life_id","end","event_qty","inventory","event_id").with_columns(
                    pl.Series("target_prior_100usdt",prior),pl.Series("target_filtered_100usdt",post),
                    pl.Series("target_smoothed_100usdt",retrospective),pl.Series("predicted_order_100usdt",mu)
                ).write_parquet(out/(label+"-timeline.parquet"))
        if label=="target_market":
            model=best
    save(out,"target-validation-"+fold,metrics)
    driver_rows=[dict(feature=k,coefficient=float(v)) for k,v in zip(
        ("intercept","return_1m_per_100bp","return_5m_per_200bp","flow_per_0.3","vol_per_100bp"),model.drift)]
    save(out,"target-drivers-"+fold,driver_rows)
    return model


def regime_target_study(tape, paths, source, out):
    metrics, challengers=[],[]
    for fold,tr,ts in folds(paths["symbol"].to_list(),paths["start"].to_numpy(),paths["end"].to_numpy()):
        train=tape.filter(pl.col("life_id").is_in(paths[tr,"life_id"].to_list()))
        test=tape.filter(pl.col("life_id").is_in(paths[ts,"life_id"].to_list()))
        a,inv,order,x,_,reset=target_inputs(train,paths)
        b,i,y,z,_,first=target_inputs(test,paths)
        def code(t):
            seq=t.partition_by("life_id",maintain_order=True)
            return pack([marks(g["mark_event"].to_numpy(),g["event_cash"].to_numpy(),g["age"].to_numpy()+g["dt"].to_numpy()) for g in seq])
        za,zb=code(a),code(b)
        h=fit_states(za,3,iterations=16)
        buy=h.emission[:,12:].sum(1)
        large=h.emission.reshape(3,2,3,4)[:,:,2,:].sum(axis=(1,2))
        def context(raw):
            pre=h.messages(raw)[0][raw>=0]
            return pre@np.column_stack([buy-.5,large-.5])
        ref=pl.read_csv(out/("target-validation-"+fold+".csv"))
        speed=ref.filter((pl.col("model")=="target_market")&pl.col("selected"))["speed"].item()
        fit=target_profile(inv,order,np.column_stack([np.ones(len(inv)),x,context(za)]),reset,(speed,))[0][0]
        pred=fit.filter(i,y,np.column_stack([np.ones(len(i)),z,context(zb)]),first)
        metrics.append(dict(fold=fold,model="regime_dependent_target",speed=speed,**mark_scores(y,pred[2],pred[3])))
        future=y>0
        prior_side=a["last_side"].to_numpy()
        test_side=b["last_side"].to_numpy()
        rate=((order*prior_side>0).sum()+.5)/(len(order)+1)
        def score(label,p,size):
            p=np.clip(p,1e-6,1-1e-6)
            challengers.append(dict(fold=fold,model=label,n=len(y),
                sign_accuracy=float(np.mean((p>.5)==future)),
                sign_logloss=float(-np.log(np.where(future,p,1-p)).mean()),
                size_log_mae=float(np.abs(np.log1p(abs(y))-size).mean())))
        score("literal_persistence",np.where(test_side>0,rate,1-rate),np.median(np.log1p(abs(order))))
        def design(t, size, market, label):
            gap=t["age"].to_numpy()+t["dt"].to_numpy()
            prev=t["last_side"].to_numpy()
            if label=="inventory":
                return np.column_stack([np.ones(len(t)),np.arcsinh(size)])
            cov=np.column_stack([np.ones(len(t)),np.arcsinh(size),prev,
                                 np.log1p(gap).clip(0,14),prev*np.log1p(gap).clip(0,14),
                                 np.log1p(t["last_cash"].to_numpy()/100).clip(0,5)])
            return cov if label=="history_inventory" else np.column_stack([cov,market])
        for label in ("inventory","history_inventory","history_inventory_market"):
            d=design(a,inv,x,label)
            f=design(b,i,z,label)
            sign=expit(f@fit_logit(d,order>0,True))
            size=f@fit_logit(d,np.log1p(abs(order)),False)
            score(label,sign,np.maximum(size,0))
    save(out,"regime-target-validation",metrics)
    save(out,"mark-challengers",challengers)
    q=pl.read_parquet(source/"positions.parquet").filter(pl.col("closed").is_not_null())
    q=q.filter(pl.col("closed")>=pl.col("opened")).with_columns(
        pl.from_epoch("closed",time_unit="ms").dt.strftime("%Y-%m").alias("close_month"),
        ((pl.col("closed")-pl.col("opened"))/1000).alias("duration_s"))
    q.group_by("close_month","side").agg(pl.len().alias("published_position_rows"),pl.col("symbol").n_unique().alias("coins"),
        pl.col("duration_s").median().alias("duration_median_s"),pl.col("duration_s").quantile(.9).alias("duration_p90_s"),
        pl.col("peak_proxy").median().alias("median_price_times_peak_quantity")).sort("close_month","side").write_csv(out/"published-position-context.csv")


def draw_path(path, quotes, market, variant, size_pool, coef, target, rng):
    start, end = path["start"]/1000, path["end"]/1000
    quote_times=quotes["ms"].to_numpy()/1000
    px, external=quotes["mark"].to_numpy(),market
    prev_px=path["opening_price"]
    opening_px=prev_px
    inv=path["initial_qty"]
    cash=float(path["opening_cash"])
    side,last,time=path["opening_side"],start,start
    target_state=0.
    inv_path=[(start,inv,0.)]
    threshold=rng.exponential()
    cap=1000
    gap=np.array(GAP_EDGES)
    while time<end and len(inv_path)<=cap:
        lo=time
        hi=min(end,lo+180.)
        a,b=np.searchsorted(quote_times,[lo,hi],side="right")
        knots=last+gap
        t=np.unique(np.r_[lo,hi,quote_times[a:b],knots[(knots>lo)&(knots<hi)]])
        idx=np.searchsorted(quote_times,t[:-1],side="right")-1
        m=px[idx]
        x=make_clock(np.maximum(0,t[:-1]-last),side,cash,inv,prev_px,m,external[idx],variant)
        rates=np.exp(x@coef)
        total=rates.sum(axis=1)
        exposure=np.cumsum(total*np.diff(t))
        if threshold>exposure[-1]:
            threshold-=exposure[-1]
            time=hi
            continue
        j=np.searchsorted(exposure,threshold)
        before=0. if j==0 else exposure[j-1]
        time=float(t[j]+(threshold-before)/total[j])
        mark=m[j] if np.isfinite(m[j]) else prev_px
        sign=1 if rng.random() < rates[j,1]/total[j] else -1
        if target is not None:
            v=external[idx[j],[0,1,2,4]]
            target_state=target.retention*target_state+np.r_[1.,v]@target.drift+rng.normal(scale=np.sqrt(target.process_variance))
            order=target.speed*(target_state-inv*opening_px/100)+rng.normal(scale=np.sqrt(target.order_variance))
            dq=order*100/opening_px
            cash=abs(dq)*mark
            sign=1 if dq>0 else -1
        else:
            distribution=size_pool[sign,cash<20]
            cash=float(rng.choice(distribution))
            dq=sign*cash/mark
        inv+=dq
        inv_path.append((time,inv,cash))
        side,last,prev_px=sign,time,mark
        threshold=rng.exponential()
    return np.asarray(inv_path),len(inv_path)>cap


def trajectory_stats(events, reference, end, mark_at_open):
    stamp,qty,cash=events.T
    start=stamp[0]
    joined=np.unique(np.r_[stamp,reference[:,0],end])
    a=qty[np.searchsorted(stamp,joined[:-1],side="right")-1]
    b=reference[:,1][np.searchsorted(reference[:,0],joined[:-1],side="right")-1]
    denom=max(end-start,1e-6)
    signs=np.sign(qty)
    flip=(signs[:-1]*signs[1:])<0
    opened=np.flatnonzero(signs[1:]*signs[0]<=0)
    first=float(stamp[1+opened[0]]-start) if len(opened) else None
    favorable=np.sign(qty[0])*np.diff(qty)
    pos=favorable>0
    path_abs=float(np.sum(abs(a)*np.diff(joined))/denom)
    gaps=np.diff(stamp)
    return dict(events=len(stamp)-1,flips=int(flip.sum()),first_exit_age=first,
                adds_before_exit=int(pos[:opened[0] if len(opened) else len(pos)].sum()),
                trims_before_exit=int((~pos[:opened[0] if len(opened) else len(pos)]).sum()),
                max_inventory=float(np.max(abs(qty))*mark_at_open),
                average_inventory=float(path_abs*mark_at_open),
                inventory_mae=float(np.sum(abs(a-b)*np.diff(joined))/denom*mark_at_open),
                turnover=float(cash.sum()),clip_median=float(np.median(cash[1:])) if len(cash)>1 else None,
                gap_median=float(np.median(gaps)) if len(gaps) else None,
                gap_under5=int((gaps<5).sum()),clips_ge100=int((cash[1:]>=100).sum()))


def rollouts(ref, tgt, paths, fold, fitted, target, count):
    raw=ref.filter(pl.col("mark_event")!=0)
    pools={}
    for side in (-1,1):
        for small in (False,True):
            x=raw.filter((pl.col("mark_event")==side)&((pl.col("last_cash")<20)==small))
            pools[side,small]=x["event_cash"].to_numpy()
    midpoint=np.median(raw["event_cash"].to_numpy())
    fixed={(s,b):np.array([midpoint]) for s in (-1,1) for b in (False,True)}
    choices=(("fixed_clip","constant",fixed,None),("persistence","history",pools,None),
             ("inventory_only","inventory",pools,None),("grid","grid",fixed,None),
             ("history_inventory_market","history_inventory_market",pools,None),
             ("latent_target","history_inventory_market",pools,target))
    quality=tgt.group_by("life_id").agg(
        ((pl.col("dt")*pl.col("mark").is_finite()).sum()/pl.col("dt").sum()).alias("market_coverage"))
    elig=paths.join(quality,on="life_id",how="inner").filter(pl.col("market_coverage")>=.9)
    elig=elig.with_columns((pl.col("end")-pl.col("start")).alias("duration")).sort("duration","life_id")
    # Take a fixed empirical duration grid, retaining both short and long paths.
    if elig.height>count:
        elig=elig[np.linspace(0,elig.height-1,count).round().astype(int)]
    results, traces=[],[]
    for path in elig.iter_rows(named=True):
        ident=path["life_id"]
        t=tgt.filter(pl.col("life_id")==ident).sort("ms")
        e=t.filter(pl.col("mark_event")!=0)
        actual=np.array([[path["start"]/1000,path["initial_qty"],0.]]+
                        [[ts/1000,i+d,c] for ts,i,d,c in e.select("end","inventory","event_qty","event_cash").iter_rows()])
        end=path["end"]/1000
        px=path["opening_price"]
        info=dict(fold=fold,symbol=path["symbol"],life_id=ident,market_coverage=path["market_coverage"])
        results.append(info|dict(model="actual",replicate=0,capped=False)|trajectory_stats(actual,actual,end,px))
        quote=t.filter((pl.col("ms")==path["start"])|(pl.col("ms")%5000==100))
        x=market_inputs(quote.select(FEATURES).to_numpy())
        before=(actual[:,0]-actual[0,0]).clip(0)
        for j in range(len(actual)):
            traces.append(info|dict(model="actual",replicate=0,t=float(before[j]),inventory=float(actual[j,1]*px)))
        for label, name, pool, latent in choices:
            for draw in range(4):
                seed=int.from_bytes(sha256(f"{fold}:{ident}:{draw}".encode()).digest()[:8],"big")
                sim,capped=draw_path(path,quote,x,name,pool,fitted["market_matched",name],latent,np.random.default_rng(seed))
                results.append(info|dict(model=label,replicate=draw,capped=capped)|trajectory_stats(sim,actual,end,px))
                if draw==0:
                    for stamp,inv,_ in sim:
                        traces.append(info|dict(model=label,replicate=draw,t=float(stamp-sim[0,0]),inventory=float(inv*px)))
    return results,traces


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("out",type=Path)
    p.add_argument("--source",type=Path,default=Path("data/research/lead-trader/behavior-2026-11-28"))
    p.add_argument("--focus",type=Path,default=Path("data/research/lead-trader/action-focus-2026-11-29"))
    p.add_argument("--market",type=Path,default=Path("data/binance/um/bars_5s"))
    p.add_argument("--stage",choices=["all","states","clock","regime","synthetic"],default="all")
    p.add_argument("--reuse",action="store_true")
    p.add_argument("--rollout-count",type=int,default=16)
    a=p.parse_args()
    a.out.mkdir(exist_ok=True,parents=True)
    start=perf_counter()
    if a.stage in ("all","synthetic"):
        fixtures=run_fixtures()
        (a.out/"synthetic.json").write_text(json.dumps(fixtures,indent=2),encoding="utf-8")
    if a.stage=="all" and not a.reuse:
        build(a.source,a.focus,a.market,a.out)
    if a.stage in ("all","states"):
        state_study(pl.read_parquet(a.out/"raw-panel.parquet"),a.focus,a.out)
        print("State validation completed",flush=True)
    if a.stage in ("all","clock"):
        clock_study(pl.read_parquet(a.out/"clock-panel.parquet"),pl.read_parquet(a.out/"paths.parquet"),a.out,a.rollout_count)
    if a.stage in ("all","regime"):
        regime_target_study(pl.read_parquet(a.out/"clock-panel.parquet"),pl.read_parquet(a.out/"paths.parquet"),a.source,a.out)
    print("Total seconds",round(perf_counter()-start,2),flush=True)


if __name__=="__main__":
    main()
