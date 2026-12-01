"""BRTI-only Phase 2 decision branches: real inputs, no orders."""
import math
from types import SimpleNamespace

import pytest

from app import axiom_brain as brain
from app.orderbook import normalize_orderbook


NOW=1_800_000_000.


def candles(n=65, last=100., direction=None):
    base=int(NOW//60)*60-n*60
    out=[]
    for i in range(n):
        p=100.0 + .002*math.sin(i)
        out.append({"t":base+i*60,"open":p,"close":p,
                    "high":p+.02,"low":p-.02,
                    "source":brain.BRTI_SOURCE,"volume":None})
    if direction=="UP":
        out[-1].update(open=100.,close=100.4,high=100.42,low=99.99)
    elif direction=="DOWN":
        out[-1].update(open=100.,close=99.6,low=99.58,high=100.01)
    return out


def fives(n=13):
    base=int(NOW//300)*300-n*300
    return [{"t":base+i*300,"open":100.,"close":100.,
             "high":100.1,"low":99.9,
             "source":brain.BRTI_SOURCE,"volume":None} for i in range(n)]


def market(seconds=450,target=100.48):
    return {"ticker":"KXBTC15M-COVER-BRAIN","target":target,
            "close_ts":NOW+seconds,"seconds_left":seconds}


def book(yes=".30",no=".68",t=NOW,size="5"):
    return normalize_orderbook({"orderbook_fp":{
        "yes_dollars":[[yes,size]],"no_dollars":[[no,size]]}},
        market()["ticker"],t)


def ref(spot=100.4, sigma=.0006):
    return {"status":"STREAMING","authenticated_stream_verified":True,
            "source_ts_ms":int(NOW*1000),
            "axiom_received_at_ms":int(NOW*1000),
            "latest_value_usd":str(spot),
            "brti_sigma_5s_3m":sigma}


def flow(direction="UP"):
    return {"available":True,"confirmed_direction":direction,
            "CVD_norm_90s":.5,"cvd_90s_span":85,
            "trade_count_90s":60,"taker_buy_share_90s":.8,
            "taker_sell_share_90s":.2,
            "delta_venue":None,"delta_venue_pct":None,"synthetic_price":None,
            "depth_depletion":{"coinbase":{
                "bid":{"ratio_to_normal":.8,"below_half_for_15s":False},
                "ask":{"ratio_to_normal":.7,"below_half_for_15s":False}}},
            "OBI_spot":.4,"D_spot":10}


class Tape:
    def __init__(self, **kwargs):
        self.data={"mid_jump_20s":None,
            "implied_sigma_quartile_24h":.002,
            "implied_history_ready":True}
        self.data.update(kwargs)
    def snapshot(self, *_):
        return self.data


@pytest.fixture
def brain_ready(monkeypatch):
    monkeypatch.setattr(brain,"brti_settlement_forecast",
                        lambda *args,**kwargs:{"available":True,"prob_above":.94,
                            "method":"test_brti_t","volatility_1m":.002,"sigma_eff":.002,
                            "drift_per_min":0.,"drift_horizon_min":2.})
    monkeypatch.setattr(brain,"_et_windows",lambda *_:(False,False))
    monkeypatch.setattr(brain,"PAPER_MIN_REMAINING_SECONDS",0)
    monkeypatch.setattr(brain,"PAPER_MAX_REMAINING_SECONDS",900)
    monkeypatch.setattr(brain,"PAPER_NEWS_BLACKOUT_ENABLED",False)
    return brain.decide


def test_wait_paths_from_bad_contract_fair_window_structure_book_and_flow(brain_ready,monkeypatch):
    call=brain_ready
    assert call(None,ref(),[],[],book(),flow(),NOW)["action"]=="WAIT"
    assert call(market(),ref(),[],[],book(t=NOW-60),flow(),NOW)["action"]=="WAIT"
    assert call(market(),ref(),[],[],book(),{},NOW)["action"]=="WAIT"
    monkeypatch.setattr(brain,"_et_windows",lambda *_:(True,False))
    for seconds in (1,90,800,900):
        assert call(market(seconds),ref(),[],[],book(),flow(),NOW)["action"]=="BUY_YES"
    monkeypatch.setattr(brain,"PAPER_NEWS_BLACKOUT_ENABLED",True)
    assert call(market(),ref(),[],[],book(),flow(),NOW)["action"]=="WAIT"
    monkeypatch.setattr(brain,"PAPER_NEWS_BLACKOUT_ENABLED",False)
    monkeypatch.setattr(brain,"brti_settlement_forecast",
                        lambda *args,**kwargs:{"available":False,"reason":"Incomplete authenticated source"})
    assert call(market(),ref(),[],[],book(),flow(),NOW)["reason"]=="Incomplete authenticated source"


def test_compression_breakout_iv_ceiling_ratio_and_direction_guards(brain_ready,monkeypatch):
    monkeypatch.setattr(brain,"_regime",lambda *_:"SQUEEZE")
    for updates in ({},{"depth_depletion":{}},{"cvd_90s_span":10},
                    {"trade_count_90s":1},{"taker_buy_share_90s":.5,
                     "taker_sell_share_90s":.5}):
        a=brain_ready(market(),ref(),candles(direction="UP"),fives(),book(),
                      {**flow(),**updates},NOW,tape=Tape(implied_history_ready=False))
        assert a["action"]=="BUY_YES"
        assert a["setup_type"]=="UNIFIED_FAIR_VALUE"
        assert a["take_profit"] is None
    assert brain_ready(market(),ref(),[],[],book(size=".3"),flow(),NOW)["action"]=="WAIT"


def test_twap_and_sweep_edge_candidate_filters(brain_ready,monkeypatch):
    monkeypatch.setattr(brain,"_et_windows",lambda *_:(False,True))
    a=brain_ready(market(),ref(),[],[],book(),flow(),NOW,tape=Tape(mid_jump_20s=.2))
    b=brain_ready(market(),ref(),[],[],book(),flow(),NOW,tape=Tape(mid_jump_20s=-.2))
    assert a["action"]==b["action"]=="BUY_YES"
    assert a["prob_above"]==b["prob_above"]
    assert a["paper_net_edge"]==b["paper_net_edge"]
    assert a["legacy_setup_context"]["sweep_fade_quote_jump_20s"]==.2
    assert b["legacy_setup_context"]["sweep_fade_quote_jump_20s"]==-.2
    monkeypatch.setattr(brain,"brti_settlement_forecast",
        lambda *a,**kwargs:{"available":True,"prob_above":.06,"method":"test_brti_t",
                              "volatility_1m":.002,"sigma_eff":.002,"drift_per_min":0.,"drift_horizon_min":2.})
    out=brain_ready(market(),ref(),[],[],book(yes=".70",no=".30"),flow(),NOW)
    assert out["action"]=="BUY_NO" and out["invalidation_rule"] is None


def test_short_history_invalid_bars_and_tape_fade_warmup(brain_ready,monkeypatch):
    class FaultyTape:
        def snapshot(self,*_): raise RuntimeError("metadata offline")
    a=brain_ready(market(),ref(),[],[],book(),flow(),NOW,tape=FaultyTape())
    assert a["action"]=="BUY_YES" and a["regime"]=="WARMING"
    assert not a["legacy_setup_context"]["available"]
    b=brain_ready(market(),ref(),[],[],book(),{},NOW)
    assert b["forecast_available"] and b["action"]=="WAIT"


def test_three_lever_inputs_are_bounded_and_use_existing_features():
    for invalid in (None, True, "1", float("nan"), float("inf")):
        assert brain._unit(invalid)==0
    assert brain._unit(3)==1 and brain._unit(-3)==-1
    flat=candles()
    for c in flat:
        c.update(open=100.,close=100.,high=100.02,low=99.98)
    base=brain._lever_inputs(ref(100),flat,[],{},NOW)
    assert base["momentum"]==0 and base["drift_score"]==0
    assert base["vol_multiplier"]==1
    depth={"available":True,"OBI_spot":.6,"CVD_norm_60s":.3,
           "depth_depletion":{"coinbase":{"bid":{"below_half_for_15s":True,
                                     "ratio_to_normal":.4}}}}
    depleted=brain._lever_inputs(ref(100),flat,[],depth,NOW)
    assert depleted["drift_score"]==pytest.approx(.3)
    assert depleted["vol_multiplier"]==pytest.approx(1.15)
    for ratio in (None,True,".1",float("nan"),-1):
        depth["depth_depletion"]["coinbase"]["bid"]["ratio_to_normal"]=ratio
        assert brain._lever_inputs(ref(100),flat,[],depth,NOW)["vol_multiplier"]==1
    depth["depth_depletion"]["coinbase"]["bid"]["ratio_to_normal"]=0
    assert brain._lever_inputs(ref(100),flat,[],depth,NOW)["vol_multiplier"]==1.25
    assert brain._lever_inputs(ref(),candles(direction="UP"),[],depth,NOW)["breakout"]
    assert brain._lever_inputs(ref(99.6),candles(direction="DOWN"),[],depth,NOW)["breakout"]
    assert not brain._lever_inputs(ref(100),candles(direction="UP"),[],depth,NOW)["breakout"]
    assert not brain._lever_inputs({},candles(direction="DOWN"),[],depth,NOW)["breakout"]
    assert brain._lever_inputs(None,[],[],None,NOW)["drift_score"]==0


def test_structure_and_nearby_barriers_change_only_entry_edge():
    inputs={"support":99.95,"resistance":100.05,"structure":0.}
    required=brain._required_edges(inputs,100.,.001)
    assert required["YES"]==pytest.approx(.02)
    assert required["NO"]==pytest.approx(.02)
    assert brain._required_edges({"support":None,"resistance":None,"structure":-1},100.,.001)=={"YES":.03,"NO":.01}
    assert brain._required_edges({"support":None,"resistance":None,"structure":1},100.,.001)=={"YES":.01,"NO":.03}
    assert brain._required_edges({"support":101.,"resistance":99.,"structure":0.},100.,.001)=={"YES":.01,"NO":.01}
    assert brain._required_edges(inputs,100.,0)=={"YES":.01,"NO":.01}
    five=fives()
    for i,c in enumerate(five):
        c.update(open=100.+i,close=100.+i,high=100.1+i,low=99.9+i)
    result=brain._lever_inputs(ref(100),candles(),five,{},NOW)
    assert result["structure"]==pytest.approx(1.)
    # A non-BRTI older candle must never enter higher-timeframe leverage.
    five[0]["source"]="exchange"
    assert brain._lever_inputs(ref(100),candles(),five,{},NOW)["structure"]==0.
