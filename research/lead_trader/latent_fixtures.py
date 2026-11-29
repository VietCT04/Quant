"""Deterministic synthetic identification checks, independent of portfolio data."""
import numpy as np
from scipy.optimize import linear_sum_assignment

from .latent_policy import intensity_fit, mark_scores, target_profile
from .latent_states import changepoint_scores, component_change, fit_covariate_change, fit_states, markov_baseline


def run_fixtures():
    rng=np.random.default_rng(606)
    marks=np.empty((42,70),dtype=int)
    hidden=np.empty_like(marks)
    for i in range(len(marks)):
        state=i%3
        for j in range(marks.shape[1]):
            if rng.random()<.07:
                state=int(rng.integers(3))
            hidden[i,j]=state
            # Side and clip can overlap. Their combinations identify regimes.
            code=(1,12,20)[state] if rng.random()<.86 else int(rng.integers(24))
            marks[i,j]=code
    seq=fit_states(marks[:32],3,iterations=25,restarts=4)
    _, alpha, loss=seq.messages(marks[32:])
    cross=np.zeros((3,3),dtype=int)
    np.add.at(cross,(hidden[32:].ravel(),alpha.argmax(-1).ravel()),1)
    r,c=linear_sum_assignment(-cross)
    acc=float(cross[r,c].sum()/cross.sum())
    baseline=float(-np.log(markov_baseline(marks[:32],marks[32:])).mean())
    latent=float(-loss[:,1:].mean())

    # Known market shock on switch hazard with invariant emissions.
    change=np.array([[.95,.05],[.05,.95]])
    a=component_change(change,np.array([1.4]),np.array([[-1.],[1.]]))
    assert a[1,0,1]>a[0,0,1]*5
    transition_rng=np.random.default_rng(607)
    signal=transition_rng.choice([-1.,1.],size=(48,65,1))
    synthetic_transition=component_change(change,np.array([1.4]),signal)
    labels=np.empty((48,65),dtype=int)
    gamma=np.zeros_like(synthetic_transition)
    for j in range(65):
        if j==0:
            labels[:,j]=transition_rng.integers(2,size=48)
            continue
        old=labels[:,j-1]
        labels[:,j]=(transition_rng.random(48)<synthetic_transition[np.arange(48),j,old,1])
        gamma[np.arange(48),j,old,labels[:,j]]=1
    recovered_switch=float(fit_covariate_change(change,gamma,signal)[0])
    blocks=np.r_[np.repeat(2,24),np.repeat(17,24)][None,:]
    _,reset_probability=changepoint_scores(blocks,blocks)
    reset_ratio=float(reset_probability[0,24]/np.median(reset_probability[0,4:24]))
    # Identifiable latent target with independent driver (not obtained from future inventory).
    n=900
    x=rng.normal(size=(n,1))
    inv=np.empty(n)
    order=np.empty(n)
    reset=np.arange(n)%30==0
    target=position=0.
    for j in range(n):
        if reset[j]:
            target=position=0.
        target=.88*target+.65*x[j,0]+rng.normal(scale=.15)
        inv[j]=position
        order[j]=.2*(target-position)+rng.normal(scale=.04)
        position+=order[j]
    profiles=target_profile(inv[:660],order[:660],x[:660],reset[:660])
    chosen=min(profiles,key=lambda pair:pair[1])[0]
    pred=chosen.filter(inv[660:],order[660:],x[660:],reset[660:])
    scores=mark_scores(order[660:],pred[2],pred[3])

    # Exposure clock with known sign-specific intensities, exactly generated
    # by independent exponential waiting times inside one-second covariate cells.
    z=np.tile([0.,1.],6000)
    exposure=np.ones(len(z))
    signed=np.zeros(len(z),dtype=int)
    for j,state in enumerate(z):
        rates=np.exp([-4.,-4.+1.8*state])
        times=rng.exponential(1/rates)
        if times.min()<1:
            signed[j]=1 if times[1]<times[0] else -1
            exposure[j]=times.min()
    coef=intensity_fit(np.column_stack([np.ones(len(z)),z]),exposure,signed)
    # For any speed a response can be reconstructed by an unconstrained target.
    inverse_error=max(float(np.max(abs(k*(inv+order/k-inv)-order))) for k in (.025,.2,.8))
    return dict(hmm_accuracy=acc,hmm_nll=latent,markov_nll=baseline,known_target_speed=.2,
                recovered_target_speed=chosen.speed,target_heldout=scores,
                true_switch_log_odds_shift=1.4,fitted_switch_log_odds_shift=recovered_switch,
                changepoint_peak_to_prechange_median=reset_ratio,
                true_buy_log_rate_shift=1.8,fitted_buy_log_rate_shift=float(coef[1,1]),
                fitted_sell_log_rate_shift=float(coef[1,0]),unconstrained_target_error=inverse_error)
