"""Inventory response and event-time intensity estimators for behavior, without P&L."""
from dataclasses import dataclass

import numpy as np
from scipy.optimize import minimize, minimize_scalar
from scipy.special import log_ndtr


@dataclass
class Target:
    speed: float
    retention: float
    drift: np.ndarray
    process_variance: float
    order_variance: float

    def filter(self, inventory, orders, drivers, reset):
        """Predict each order before its observation, then update the target."""
        n = len(inventory)
        prior, posterior, mean, variance, posterior_var = (np.empty(n) for _ in range(5))
        m = v = 0.
        for i in range(n):
            if reset[i]:
                m, v = 0., self.process_variance/(1-self.retention**2)
            a = self.retention*m+drivers[i]@self.drift
            p = self.retention**2*v+self.process_variance
            d = self.speed*(a-inventory[i])
            s = self.speed**2*p+self.order_variance
            k = p*self.speed/s
            m = a+k*(orders[i]-d)
            v = (1-k*self.speed)*p
            prior[i], posterior[i], mean[i], variance[i], posterior_var[i] = a,m,d,s,v
        return prior, posterior, mean, variance, posterior_var

    def smooth(self, prior, posterior, posterior_var, reset):
        estimate = posterior.copy()
        for i in range(len(estimate)-2,-1,-1):
            if not reset[i+1]:
                p = self.retention**2*posterior_var[i]+self.process_variance
                estimate[i] += posterior_var[i]*self.retention/p*(estimate[i+1]-prior[i+1])
        return estimate


def target_profile(inventory, orders, x, reset, speeds=(.025,.075,.2,.45,.8)):
    models = []
    noise = np.std(orders)
    # Normalize order scale outside this routine. Fix adjustment speed so
    # weak identification is visible across a profile, not hidden in one fit.
    for speed in speeds:
        def make(theta):
            return Target(speed,theta[0],theta[1:-2],np.exp(theta[-2]),np.exp(theta[-1]))
        def loss(theta):
            _,_,mu,var,_=make(theta).filter(inventory,orders,x,reset)
            return float(np.mean(.5*(np.log(2*np.pi*var)+(orders-mu)**2/var))+.002*np.sum(theta[1:-2]**2))
        start=np.r_[.92,np.zeros(x.shape[1]),np.log(max((noise/speed)**2*.2,1e-4)),np.log(max(noise**2*.67,1e-4))]
        bounds=[(.05,.999)]+[(-12,12)]*x.shape[1]+[(-15,13),(-15,8)]
        fit=minimize(loss,start,method="L-BFGS-B",bounds=bounds,options={"maxiter":45,"ftol":1e-6})
        models.append((make(fit.x),float(fit.fun)))
    return models


def ridge(x,y, penalty=2.):
    return np.linalg.solve(x.T@x+penalty*np.eye(x.shape[1]),x.T@y)


def mark_scores(y,mu,var):
    var=np.broadcast_to(np.maximum(var,1e-8),y.shape)
    return dict(n=len(y),sign_accuracy=float(np.mean((y>0)==(mu>0))),
                sign_logloss=float(-np.mean(log_ndtr(np.sign(y)*mu/np.sqrt(var)))),
                signed_mae=float(np.mean(abs(y-mu))),
                size_log_mae=float(np.mean(abs(np.log1p(abs(y))-np.log1p(abs(mu))))),
                gaussian_nll=float(np.mean(.5*(np.log(2*np.pi*var)+(y-mu)**2/var))))


def intensity_fit(x, dt, marks, cap=25000):
    """Two continuous-time piecewise intensities with elapsed-time offsets."""
    pos=np.flatnonzero(marks!=0)
    neg=np.flatnonzero(marks==0)
    weight=np.ones(len(dt))
    if len(neg)>cap:
        neg=np.random.default_rng(1109).choice(neg,cap,replace=False)
        weight[neg]=(len(dt)-len(pos))/cap
    idx=np.r_[pos,neg]
    x, exposure = x[idx],dt[idx]*weight[idx]
    estimates=[]
    for side in (-1,1):
        response=(marks[idx]==side).astype(float)
        def objective(beta):
            log_rate=x@beta
            rate=np.exp(log_rate)
            penalty=np.r_[0.,beta[1:]]
            return (float(np.dot(exposure,rate)-np.dot(response,log_rate)+2*np.dot(penalty,penalty)),
                    x.T@(exposure*rate-response)+4*penalty)
        guess=np.r_[np.log((response.sum()+.5)/exposure.sum()),np.zeros(x.shape[1]-1)]
        fit=minimize(objective,guess,jac=True,method="L-BFGS-B",
                     bounds=[(-18,1)]+[(-5,5)]*(x.shape[1]-1))
        estimates.append(fit.x)
    return np.stack(estimates,axis=1)


def intensity_score(x, dt, marks, betas):
    log_rate=x@betas
    event=marks!=0
    side=(marks[event]>0).astype(int)
    rate=np.exp(log_rate)
    n=int(event.sum())
    timing=np.logaddexp(*log_rate[event].T)
    event_log=log_rate[event,side]
    integrated=float(np.sum(rate.sum(axis=1)*dt))
    return dict(events=n,hours=float(dt.sum()/3600),expected_events=integrated,
                marked_nll_per_event=float((integrated-event_log.sum())/max(1,n)),
                clock_nll_per_event=float((integrated-timing.sum())/max(1,n)),
                side_nll=float((timing-event_log).sum()/max(1,n)))
