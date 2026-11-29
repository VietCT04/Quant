"""Discrete order-mark models with causal filtering and optional smoothing."""
from dataclasses import dataclass

import numpy as np
from scipy.optimize import minimize
from scipy.special import expit, logit


def pack(streams, pad=-1):
    result = np.full((len(streams), max(map(len, streams)), *np.shape(streams[0])[1:]), pad,
                     dtype=np.asarray(streams[0]).dtype)
    for i, stream in enumerate(streams):
        result[i, :len(stream)] = stream
    return result


def marks(side, notional, seconds):
    size = np.searchsorted([20., 100.], notional, side="right")
    gap = np.minimum(3, np.searchsorted([1., 5., 30.], seconds, side="right"))
    return ((np.asarray(side) > 0)*3+size)*4+gap


def normalize_rows(x):
    return x / x.sum(axis=-1, keepdims=True)


@dataclass
class States:
    transition: np.ndarray
    emission: np.ndarray
    initial: np.ndarray
    groups: np.ndarray
    allowed: np.ndarray

    def messages(self, z, change=None, backward=False):
        valid = z >= 0
        safe = np.maximum(z, 0)
        # Sequence starts emit no time-gap information. The unknown gap is marginalized.
        e = self.emission[self.groups][:, safe].transpose(1, 2, 0)
        e[:, 0] = self.emission[self.groups].reshape(len(self.groups), 6, 4).sum(2)[:, safe[:, 0]//4].T
        e = np.where(valid[:, :, None], e, 1.)
        shape = (*z.shape, len(self.groups))
        prior, alpha = np.empty(shape), np.empty(shape)
        scale = np.empty(z.shape)
        for j in range(z.shape[1]):
            if j == 0:
                prior[:, j] = self.initial
            elif change is None:
                prior[:, j] = alpha[:,j-1]@self.transition
            else:
                prior[:, j] = np.einsum("bi,bij->bj",alpha[:,j-1],change[:,j])
            x = prior[:, j]*e[:, j]
            scale[:, j] = x.sum(axis=1)
            alpha[:, j] = x/scale[:, j, None]
        if not backward:
            return prior, alpha, np.log(scale)
        beta = np.ones(shape)
        joint = np.zeros((*z.shape, len(self.groups), len(self.groups)))
        for j in range(z.shape[1]-1, 0, -1):
            nxt = e[:, j]*beta[:, j]/scale[:, j, None]
            a = self.transition if change is None else change[:, j]
            joint[:, j] = alpha[:, j-1, :, None] * a * nxt[:, None, :] * valid[:, j, None, None]
            beta[:, j-1] = nxt@a.T if change is None else np.einsum("bij,bj->bi",a,nxt)
        return alpha, normalize_rows(alpha*beta), joint, np.log(scale)

    def fit(self, z, iterations):
        length = (z>=0).sum(axis=1)
        batches=[]
        lower=0
        for upper in sorted(set([1,4,16,48,z.shape[1]])):
            batch=z[(length>lower)&(length<=upper),:upper]
            if len(batch):
                i,j=np.where(batch[:,1:]>=0)
                batches.append((batch,i,j+1))
            lower=upper
        for _ in range(iterations):
            transition = np.full_like(self.transition,.3)
            init = np.full_like(self.initial,.5)
            emission = np.full_like(self.emission,.35)
            for batch,i,j in batches:
                _, gamma, joint, _ = self.messages(batch,backward=True)
                transition += joint.sum(axis=(0,1))
                init += gamma[:,0].sum(axis=0)
                for k in range(len(emission)):
                    g=gamma[:,:,self.groups==k].sum(axis=2)
                    np.add.at(emission[k],batch[i,j],g[i,j])
                    # Starting observation contributes sign and size with gap marginalized.
                    for m in range(6):
                        s=slice(4*m,4*m+4)
                        emission[k,s] += g[batch[:,0]//4==m,0].sum()*normalize_rows(self.emission[k,s])
            self.transition = normalize_rows(np.where(self.allowed, transition, 0.))
            self.initial = np.where(self.initial > 0, init, 0.)
            self.initial /= self.initial.sum()
            self.emission = normalize_rows(emission)
        return self


def new_states(k, dwell=1, seed=719):
    rng = np.random.default_rng(seed)
    groups = np.repeat(np.arange(k), dwell)
    n = len(groups)
    allowed = np.zeros((n, n), dtype=bool)
    for i in range(n):
        if i % dwell < dwell-1:
            allowed[i, i+1] = True
        else:
            allowed[i, i] = True
            allowed[i, np.arange(k)*dwell] = True
            if dwell>1:
                allowed[i, i-dwell+1] = False
    a = (rng.uniform(.5, 1.5, (n,n))+4*np.eye(n))*allowed
    e = rng.gamma(2.,1.,(k,24))
    initial = np.where(np.arange(n)%dwell==0, 1./k, 0.)
    return States(normalize_rows(a), normalize_rows(e), initial, groups, allowed)


def fit_states(z, k, dwell=1, iterations=16, restarts=2):
    best, best_ll = None, -np.inf
    for seed in range(719,719+restarts):
        s=new_states(k,dwell,seed).fit(z,iterations)
        ll=s.messages(z)[2][z>=0].sum()
        if ll>best_ll:
            best,best_ll=s,ll
    return best


def posterior_groups(p, groups):
    return np.stack([p[...,groups==k].sum(axis=-1) for k in np.unique(groups)], axis=-1)


def markov_baseline(train, test):
    joint = np.full((24,24),.5)
    end = (train[:,1:]>=0)
    np.add.at(joint, (train[:,:-1][end],train[:,1:][end]), 1)
    a = normalize_rows(joint)
    return a[test[:,:-1].clip(0),test[:,1:].clip(0)]


def changepoint_scores(z, reference, hazard=.08, depth=64):
    """Truncated Dirichlet-categorical Bayesian online change-point detection."""
    base = np.bincount(reference[reference>=0],minlength=24)+1.
    prior = base/base.sum()*3.
    b, steps = z.shape
    post = np.zeros((b,depth))
    post[:,0] = 1.
    counts = np.zeros((b,depth,24))
    probs = np.ones(z.shape)
    reset = np.ones(z.shape)
    ii = np.arange(b)
    for j in range(steps):
        m = z[:,j].clip(0)
        like = (counts[ii,:,m]+prior[m,None])/(counts.sum(-1)+3)
        supplied = prior[m]/3
        new = np.empty_like(post)
        new[:,0] = supplied*(hazard+(1-hazard)*post[:,-1])
        new[:,1:] = post[:,:-1]*like[:,:-1]*(1-hazard)
        probs[:,j] = new.sum(1)
        post = new/probs[:,j,None]
        reset[:,j] = post[:,0]
        counts[:,1:] = counts[:,:-1]
        counts[:,0] = 0
        counts[ii,:,m] += 1
    return probs, reset


def component_change(base, beta, inputs):
    """A common covariate shift to each state's log odds of departing."""
    diag = np.diag(base).clip(1e-6,1-1e-6)
    stay = expit(logit(diag)-inputs@beta[...,None])
    off = (base-np.diag(np.diag(base)))/(1-diag[:,None])
    return (1-stay)[...,None]*off+stay[...,None]*np.eye(len(base))


def fit_covariate_change(base, expected, x):
    total = expected.sum(-1)
    exits = total-np.diagonal(expected,axis1=-2,axis2=-1)
    offset = logit(1-np.diag(base).clip(1e-6,1-1e-6))
    x = x.reshape(-1,x.shape[-1])
    total, exits = total.reshape(-1,len(base)),exits.reshape(-1,len(base))
    def objective(beta):
        z = x@beta
        eta = z[:,None]+offset
        err = (total*expit(eta)-exits).sum(axis=1)
        return (float(np.sum(total*np.logaddexp(0,eta)-exits*eta)+4*np.dot(beta,beta)),
                x.T@err+8*beta)
    return minimize(objective,np.zeros(x.shape[1]),jac=True,method="L-BFGS-B").x
