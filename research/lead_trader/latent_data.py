"""Build distinct captured-order and coverage-certified event-time risk sets."""
from contextlib import closing
import sqlite3

import numpy as np
import polars as pl
import quant as q

from . import align
from .action_evidence import DAY, MarketTape
from .collector_store import coverage
from .decision_evidence import grouped_frames

FEATURES=("ret_1m","ret_5m","flow_1m","activity_1m","vol_5m","btc_relative_5m")
GAP_EDGES=(1.,5.,30.,120.,600.)


def certified(source):
    with closing(sqlite3.connect((source/"archive.sqlite").resolve().as_uri()+"?mode=ro",uri=True)) as db:
        return np.asarray(coverage(db),dtype=np.int64)


def coverage_id(windows,t):
    idx=np.searchsorted(windows[:,0],t,side="right")-1
    return np.where((idx>=0)&(t<windows[idx,1]),idx,-1)


def market_at(tape, t, btc=None):
    if not np.any((tape.status<=q.data.EMPTY)&np.isfinite(tape.values["close"])):
        return np.full((len(t),len(FEATURES)+1),np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        values=align.completed_features(t,tape.start,tape.status,tape.values,tape.lag)
    base=values["ret_5m"]-(np.nan if btc is None else btc)
    return np.column_stack([values[k] for k in FEATURES[:-1]]+[base,values["observable_close"]])


def interval_boundaries(times, lag, grid=True):
    lo,hi=times[[0,-1]]
    knots=(times[:-1,None]+(1000*np.array(GAP_EDGES,dtype=np.int64))[None,:]).ravel()
    market=np.arange((lo-lag)//5000*5000+lag,hi,5000,dtype=np.int64) if grid else []
    u=np.unique(np.concatenate((times,knots,market)).astype(np.int64))
    return u[(u>=lo)&(u<=hi)]


def build(source, focus, market, out, write_clock=True):
    windows=certified(source)
    _, orders, legs, paths=grouped_frames(source)
    fills=pl.read_parquet(focus/"executions.parquet")
    inventory={r["order_id"]: r["qty"] for r in fills.select("order_id","qty").iter_rows(named=True)}
    source_ds=q.data.open(market,universe=None)
    all_t=np.array([o["orderUpdateTime"] for seq in orders.values() for o in seq])
    btc=MarketTape("BTCUSDT",source_ds,focus/"five-second",int(all_t.min()),int(all_t.max()))
    minute_grid=np.arange((all_t.min()//5000-1)*5000+btc.lag,all_t.max()+5000,5000)
    btc_grid=market_at(btc,minute_grid)[:,1]
    raw_parts, clock_parts, path_meta=[],[],[]
    stream=0
    for symbol, seq in sorted(orders.items()):
        seq.sort(key=lambda r:(r["orderUpdateTime"],r["id"]))
        raw_by_id={r["id"]:r for r in seq}
        book=np.array([r["orderUpdateTime"] for r in seq],dtype=np.int64)
        decision=np.minimum(book,np.array([r["orderTime"] for r in seq],dtype=np.int64))
        book_gap=np.diff(book,prepend=book[0])
        cert=coverage_id(windows,book)
        cut=np.r_[True,(book[1:]//DAY!=book[:-1]//DAY)|(book_gap[1:]>1800000)|(cert[1:]!=cert[:-1])]
        # Millisecond ties have no public within-batch order. Preserve the
        # marks but isolate those observations and restart the next stream.
        duplicate=np.r_[False,book_gap[1:]==0]
        tied=duplicate|np.r_[duplicate[1:],False]
        cut|=tied|np.r_[False,tied[:-1]]
        for st,en in zip(np.flatnonzero(cut),np.r_[np.flatnonzero(cut)[1:],len(seq)]):
            cut[st:en:128]=True
        streams=np.cumsum(cut)+stream
        stream=int(streams[-1])
        tape=MarketTape(symbol,source_ds,focus/"five-second",int(book.min()),int(book.max()))
        def features(times):
            return market_at(tape,times,btc_grid[np.clip(np.searchsorted(minute_grid,times,side="right")-1,0,len(btc_grid)-1)])
        v=features(decision)
        side=np.array([1 if r["side"]=="BUY" else -1 for r in seq])
        raw_parts.append(pl.DataFrame(dict(symbol=[symbol]*len(seq),ms=book,decision=decision,
            stream=streams,gap=np.where(cut,0.,book_gap/1000),covered=cert>=0,order_id=[r["id"] for r in seq],
            side=side,cash=[r["clip"] for r in seq],price=[r["avgPrice"] for r in seq],
            inventory=np.array([inventory.get(r["id"],np.nan) for r in seq])*v[:,-1],
            **{name:v[:,j] for j,name in enumerate((*FEATURES,"mark"))})))
        if not write_clock:
            continue
        for path in paths[symbol]:
            ident=path["life_id"]
            p=legs[ident]
            stamp=np.array([r["ms"] for r in p],dtype=np.int64)
            i=coverage_id(windows,stamp[[0,-1]])
            if i[0]<0 or i[0]!=i[1] or np.any(np.diff(stamp)<=0):
                continue
            # The earlier opening anchors inventory. The closing order is the final marked event.
            boundaries=interval_boundaries(stamp,tape.lag)
            lo, hi=boundaries[:-1],boundaries[1:]
            prev=np.searchsorted(stamp,lo,side="right")-1
            nxt=prev+1
            booked=hi==stamp[nxt]
            x=features(lo)
            is_buy=np.array([raw_by_id[r["id"]]["side"]=="BUY" for r in p])
            size=np.array([raw_by_id[r["id"]]["clip"] for r in p])
            price=np.array([r["price"] for r in p])
            after=np.array([r["after"] for r in p])
            sign_qty=np.array([abs(raw_by_id[r["id"]]["executedQty"]) for r in p])*np.where(is_buy,1,-1)
            clock_parts.append(pl.DataFrame(dict(symbol=[symbol]*len(lo),life_id=[ident]*len(lo),
                ms=lo,end=hi,dt=(hi-lo)/1000,age=(lo-stamp[prev])/1000,
                last_side=np.where(is_buy[prev],1,-1),last_cash=size[prev],last_price=price[prev],
                inventory=after[prev],held=np.sign(after[prev]),mark_event=np.where(booked,np.where(is_buy[nxt],1,-1),0),
                event_cash=np.where(booked,size[nxt],0.),event_px=np.where(booked,price[nxt],np.nan),
                event_qty=np.where(booked,sign_qty[nxt],0.),event_id=np.where(booked,np.array([r["id"] for r in p])[nxt],""),
                **{name:x[:,j] for j,name in enumerate((*FEATURES,"mark"))})))
            path_meta.append(dict(symbol=symbol,life_id=ident,start=int(stamp[0]),end=int(stamp[-1]),
                                  opening_side=1 if is_buy[0] else -1,initial_qty=after[0],
                                  opening_price=price[0],opening_cash=size[0],events=len(p)-1))
    pl.concat(raw_parts).write_parquet(out/"raw-panel.parquet")
    if write_clock:
        pl.concat(clock_parts).write_parquet(out/"clock-panel.parquet")
        pl.DataFrame(path_meta).write_parquet(out/"paths.parquet")
    return windows.tolist()
