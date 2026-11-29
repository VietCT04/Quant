import numpy as np

from research.lead_trader.latent_data import coverage_id, interval_boundaries
from research.lead_trader.latent_fixtures import run_fixtures
from research.lead_trader.latent_states import new_states


def test_online_state_predictions_do_not_depend_on_future_marks():
    model=new_states(3)
    first=np.array([[2, 5, 3, 4]])
    second=first.copy()
    second[0, 2:]=[21, 18]
    p, q, _=model.messages(first)
    pp, qq, _=model.messages(second)
    np.testing.assert_array_equal(p[:, :3],pp[:, :3])
    np.testing.assert_array_equal(q[:, :2],qq[:, :2])
    tiled=np.broadcast_to(model.transition,(*first.shape,*model.transition.shape))
    np.testing.assert_allclose(model.messages(first,tiled)[0],p)
    np.testing.assert_allclose(model.messages(first,tiled,backward=True)[1],
                               model.messages(first,backward=True)[1])


def test_observation_support_is_half_open_and_clock_preserves_fills():
    assert coverage_id(np.array([[10, 20], [30, 40]]),np.array([9, 10, 19, 20, 30, 40])).tolist()==[-1,0,0,-1,1,-1]
    breaks=interval_boundaries(np.array([200, 5120, 10010]),100)
    assert {200, 1200, 5100, 5120, 5200, 10010}.issubset(set(breaks))
    assert np.diff(breaks).sum()==9810


def test_known_synthetic_policies_are_recovered():
    result=run_fixtures()
    assert result["hmm_accuracy"]>.80
    assert result["hmm_nll"]<result["markov_nll"]
    assert result["recovered_target_speed"]==.2
    assert result["target_heldout"]["sign_accuracy"]>.85
    np.testing.assert_allclose(result["fitted_switch_log_odds_shift"],1.4,atol=.35)
    assert result["changepoint_peak_to_prechange_median"]>5
    np.testing.assert_allclose(result["fitted_buy_log_rate_shift"],1.8,atol=.35)
    assert abs(result["fitted_sell_log_rate_shift"])<.35
    assert result["unconstrained_target_error"]<1e-12
