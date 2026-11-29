"""Render frozen state and inventory results into standalone scientific figures."""
import argparse
import html
from pathlib import Path

import numpy as np
import polars as pl

COLORS=("#4386bc","#d26756","#4e9b81","#af68a6","#c2a044","#678ca5")


def svg(width,height,items):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}" role="img"><rect width="100%" height="100%" fill="#fcfdff"/>'
            '<g font-family="system-ui,sans-serif" fill="#1d2d42">'+''.join(items)+'</g></svg>')


def label(x,y,s,size=13,align="start"):
    return f'<text x="{x}" y="{y}" text-anchor="{align}" font-size="{size}">{html.escape(str(s))}</text>'


def line(x,y,a,b,stroke="#d5dee9",width=1):
    return f'<line x1="{x}" y1="{y}" x2="{a}" y2="{b}" stroke="{stroke}" stroke-width="{width}"/>'


def state_figure(out):
    t=pl.read_parquet(out/"state-timelines.parquet")
    lead=t.group_by("stream").agg(pl.len()).filter(pl.col("len")>=60).sort("len","stream",descending=[True,False])[0,"stream"]
    s=t.filter(pl.col("stream")==lead).sort("ms").head(100)
    if s.is_empty():
        return
    width, x0 = 1000, 155
    w=(width-x0-30)/s.height
    items=[label(28,36,f"{s['symbol'][0]} · inferred states on a held-out order stream",21),
           label(28,61,"Each column represents one captured order. Spacing follows order index.")]
    for field,y,description in (("predictive_state",86,"Before the order"),("online_state",119,"After observing order"),
                                ("offline_state",152,"Full sequence")):
        items.append(label(25,y+19,description))
        for i,k in enumerate(s[field]):
            items.append(f'<rect x="{x0+i*w:.2f}" y="{y}" width="{w+.1:.2f}" height="23" fill="{COLORS[k]}"/>')
    items.append(label(25,211,"Reported order side"))
    for i,k in enumerate(s["side"]):
        items.append(f'<rect x="{x0+i*w:.2f}" y="192" width="{w+.1:.2f}" height="23" fill="{("#247d63" if k>0 else "#b9424d")}"/>')
    for i in range(0,s.height,10):
        items.append(label(x0+(i+.5)*w,234,i+1,11,"middle"))
    items.append(label(25,255,"Green order = BUY. Red order = SELL."))
    profiles=pl.read_csv(out/"state-profiles.csv").sort("state")
    for i,r in enumerate(profiles.iter_rows(named=True)):
        x,y=25+i%3*326,281+i//3*22
        items.append(line(x,y-5,x+18,y-5,COLORS[i],7))
        text=f"State {i} · BUY {r['modeled_buy_probability']:.0%} · ≥$100 {r['modeled_large_probability']:.0%} · <5s {r['modeled_lt5s_probability']:.0%}"
        items.append(label(x+25,y,text,12))
    (out/"latent-states.svg").write_text(svg(width,319,items),encoding="utf-8")


def aggregate_rollouts(out):
    t=pl.read_csv(out/"rollout-metrics.csv")
    stats=t.group_by("fold","model").agg(
        pl.len().alias("draws"),pl.col("life_id").n_unique().alias("paths"),
        pl.col("capped").sum().alias("capped"),pl.col("events").mean().alias("mean_events"),
        (pl.col("flips")>0).mean().alias("flip_path_share"),
        pl.col("first_exit_age").is_not_null().mean().alias("exit_share"),
        pl.col("first_exit_age").median().alias("median_exit_seconds_conditional"),
        pl.col("max_inventory").median().alias("median_peak_usdt"),
        pl.col("average_inventory").median().alias("median_time_weighted_inventory_usdt"),
        pl.col("inventory_mae").median().alias("median_path_error_usdt"),
        pl.col("turnover").median().alias("median_turnover"),
        pl.col("clip_median").median().alias("median_of_clip_median"),
        pl.col("gap_median").median().alias("median_of_gap_median"),
        pl.col("gap_under5").sum().truediv(pl.col("events").sum()).alias("event_gap_under5_share"),
        pl.col("clips_ge100").sum().truediv(pl.col("events").sum()).alias("big_clip_share"),
        pl.col("adds_before_exit").mean().alias("mean_adds_before_exit"),
        pl.col("trims_before_exit").mean().alias("mean_trims_before_exit"),
    ).sort("fold","model")
    stats.write_csv(out/"rollout-summary.csv")
    return t


def inventory_figures(out,t):
    joint="history_inventory_market"
    actual=t.filter((pl.col("fold")=="date")&(pl.col("model")=="actual")).select("life_id",pl.col("events").alias("actual_n"))
    candidates=t.filter((pl.col("fold")=="date")&(pl.col("model")==joint)&(pl.col("replicate")==0)).join(
        actual,on="life_id").filter((pl.col("actual_n")>=3)&(pl.col("events")>=1)).sort("inventory_mae")
    if candidates.height<2:
        candidates=t.filter((pl.col("fold")=="date")&(pl.col("model")==joint)&(pl.col("replicate")==0)).sort("inventory_mae")
    traces=pl.read_parquet(out/"rollout-inventory.parquet")
    selected=[]
    for name,r in (("closer",candidates.row(0,named=True)),("miss",candidates.row(-1,named=True))):
        d=traces.filter((pl.col("fold")=="date")&(pl.col("life_id")==r["life_id"]))
        chosen=("actual",joint,"latent_target","persistence")
        data=d.filter(pl.col("model").is_in(chosen))
        l,h=data["inventory"].min(),data["inventory"].max()
        lo,hi=min(l,0),max(h,0)
        span=max(hi-lo,1.)
        lo-=span*.06
        hi+=span*.06
        duration=max(d.filter(pl.col("model")=="actual")["t"].max(),.01)
        x=lambda ts:85+float(ts)/duration*855
        y=lambda inv:395-(float(inv)-lo)/(hi-lo)*300
        items=[label(35,37,f"{r['symbol']} · {'closer example' if name=='closer' else 'missed trajectory'}",22),
               label(35,61,f"Chronological holdout · {r['life_id']} · one seeded draw per model")]
        for inv in np.linspace(lo,hi,6):
            items.extend((line(85,y(inv),940,y(inv)),label(77,y(inv)+4,f"{inv:,.0f}",12,"end")))
        items.append(line(85,y(0),940,y(0),"#7891a9"))
        for n,variant in enumerate(chosen):
            s=data.filter(pl.col("model")==variant).sort("t")
            if s.is_empty():
                continue
            stamp, val=s["t"],s["inventory"]
            command=f"M {x(stamp[0]):.1f},{y(val[0]):.1f}"
            for k in range(1,s.height):
                command+=f" H {x(stamp[k]):.1f} V {y(val[k]):.1f}"
            command+=f" H {x(duration):.1f}"
            color=("#182a3c",COLORS[0],COLORS[1],COLORS[2])[n]
            items.append(f'<path d="{command}" fill="none" stroke="{color}" stroke-width="{2.8 if n==0 else 1.8}"/>')
            items.append(line(35+n*232,465,56+n*232,465,color,3))
            items.append(label(61+n*232,469,variant.replace("_"," "),12))
        for m in np.linspace(0,duration,5):
            items.append(label(x(m),417,f"{m/60:.1f} min",12,"middle"))
        items.append(label(85,86,"Signed base inventory valued at opening price (USDT)",12))
        (out/("inventory-"+name+".svg")).write_text(svg(980,490,items),encoding="utf-8")
        selected.append(r|{"figure":"inventory-"+name+".svg"})
    pl.from_dicts(selected,infer_schema_length=None).write_csv(out/"trajectory-examples.csv")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("out",type=Path)
    a=p.parse_args()
    state_figure(a.out)
    inventory_figures(a.out,aggregate_rollouts(a.out))


if __name__=="__main__":
    main()
