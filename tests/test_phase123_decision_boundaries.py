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
                        lambda *args:{"available":True,"prob_above":.94,
                            "method":"test_brti_t","volatility_1m":.002})
    monkeypatch.setattr(brain,"analyze_paths",lambda *args:{
        "available":True,"path_prob_above":.94,
        "hypothetical_policy_proceeds":{"YES":.94,"NO":.06},
        "upper_hit_probability":.8,"lower_hit_probability":.2,
        "upper_barrier":101.,"lower_barrier":99.})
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
                        lambda *args:{"available":False,"reason":"Incomplete authenticated source"})
    assert call(market(),ref(),[],[],book(),flow(),NOW)["reason"]=="Incomplete authenticated source"


def test_compression_breakout_iv_ceiling_ratio_and_direction_guards(brain_ready,monkeypatch):
    monkeypatch.setattr(brain,"_regime",lambda *_:"SQUEEZE")
    for updates in ({},{"depth_depletion":{}},{"cvd_90s_span":10},
                    {"trade_count_90s":1},{"taker_buy_share_90s":.5,
                     "taker_sell_share_90s":.5}):
        a=brain_ready(market(),ref(),candles(direction="UP"),fives(),book(),
                      {**flow(),**updates},NOW,tape=Tape(implied_history_ready=False))
        assert a["action"]=="BUY_YES"
        assert a["setup_type"]=="MODEL_PATH_POLICY"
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
        lambda *a:{"available":True,"prob_above":.06,"method":"test_brti_t"})
    monkeypatch.setattr(brain,"analyze_paths",lambda *a:{
        "available":True,"path_prob_above":.06,
        "hypothetical_policy_proceeds":{"YES":.06,"NO":.94},
        "upper_hit_probability":.2,"lower_hit_probability":.8,
        "upper_barrier":101.,"lower_barrier":99.})
    out=brain_ready(market(),ref(),[],[],book(yes=".70",no=".30"),flow(),NOW)
    assert out["action"]=="BUY_NO" and out["invalidation_rule"]["side"]=="NO"


def test_short_history_invalid_bars_and_tape_fade_warmup(brain_ready,monkeypatch):
    class FaultyTape:
        def snapshot(self,*_): raise RuntimeError("metadata offline")
    a=brain_ready(market(),ref(),[],[],book(),flow(),NOW,tape=FaultyTape())
    assert a["action"]=="BUY_YES" and a["regime"]=="WARMING"
    assert not a["legacy_setup_context"]["available"]
    monkeypatch.setattr(brain,"analyze_paths",lambda *a:{"available":False})
    b=brain_ready(market(),ref(),[],[],book(),flow(),NOW)
    assert b["forecast_available"] and b["action"]=="WAIT"
