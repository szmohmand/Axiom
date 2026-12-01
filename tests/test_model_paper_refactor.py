"""New model-policy behavior under synthetic snapshots; no orders."""
import pytest

from app import axiom_brain as brain
from app.orderbook import normalize_orderbook
from app.paper_exits import evaluate_exit
from app.storage import Ledger

NOW=1_800_000_000.
TICKER="KXBTC15M-POLICY"


def market(seconds=450):
    return {"ticker":TICKER,"target":100.,"close_ts":NOW+seconds,
            "seconds_left":seconds}


def book(yes=".48",no=".51",size="5",age=0):
    return normalize_orderbook({"orderbook_fp":{
        "yes_dollars":[[yes,size]],"no_dollars":[[no,size]]}},TICKER,NOW-age)


def reference(spot=100.,age=0):
    return {"status":"STREAMING","authenticated_stream_verified":True,
            "latest_value_usd":spot,"source_ts_ms":int((NOW-age)*1000),
            "axiom_received_at_ms":int((NOW-age)*1000)}


class Tape:
    def __init__(self,jump):
        self.jump=jump
    def snapshot(self,*_):
        return {"mid_jump_20s":self.jump}


def model(monkeypatch, probability=.75, path_probability=.8,
          yes=.8,no=.2):
    monkeypatch.setattr(brain,"brti_settlement_forecast",lambda *_:{
        "available":True,"prob_above":probability,"method":"test_t"})
    monkeypatch.setattr(brain,"analyze_paths",lambda *_:{
        "available":True,"path_prob_above":path_probability,
        "hypothetical_policy_proceeds":{"YES":yes,"NO":no},
        "upper_hit_probability":.65,"lower_hit_probability":.45,
        "upper_barrier":101.,"lower_barrier":99.})
    monkeypatch.setattr(brain,"PAPER_MIN_REMAINING_SECONDS",0)
    monkeypatch.setattr(brain,"PAPER_MAX_REMAINING_SECONDS",900)
    monkeypatch.setattr(brain,"PAPER_NEWS_BLACKOUT_ENABLED",False)


def test_old_filters_cannot_veto_model_paper_decision(monkeypatch):
    model(monkeypatch,probability=.99,path_probability=.99,yes=.99,no=.01)
    monkeypatch.setattr(brain,"_et_windows",lambda *_:(True,True))
    flow={"available":True,"taker_buy_share_90s":.5,"cvd_90s_span":1,
          "trade_count_90s":1,"depth_depletion":{}}
    for seconds in (1,90,850,900):
        for b in (book(yes=".04",no=".95"),book(yes=".89",no=".10")):
            a=brain.decide(market(seconds),reference(),[],[],b,flow,NOW,tape=Tape(.35))
            z=brain.decide(market(seconds),reference(),[],[],b,flow,NOW,tape=Tape(-.35))
            assert a["action"]==z["action"]=="BUY_YES"
            assert a["setup_type"]=="MODEL_PATH_POLICY"
            assert a["take_profit"] is None
            assert a["regime"]=="WARMING"
            assert a["paper_net_edge"]==z["paper_net_edge"]
            assert a["invalidation_rule"]["type"]=="MODEL_FIRST_PASSAGE"
            assert a["legacy_setup_context"]["eligibility_role"]=="metadata_only"
            assert not a["order_placed"] and a["read_only"]


def test_policy_values_influence_paper_eligibility_at_same_probability(monkeypatch):
    model(monkeypatch,probability=.5,path_probability=.5,yes=.6,no=.4)
    f={"available":True}
    a=brain.decide(market(),reference(),[],[],book(),f,NOW)
    assert a["prob_above"]==.5 and a["action"]=="BUY_YES"
    assert a["paper_continuation_values"]["YES"]==pytest.approx(.55)
    assert a["paper_net_edge"]==pytest.approx(.55-.49-Ledger.paper_fee(.49))
    model(monkeypatch,probability=.5,path_probability=.5,yes=.4,no=.4)
    z=brain.decide(market(),reference(),[],[],book(),f,NOW)
    assert z["prob_above"]==a["prob_above"] and z["action"]=="WAIT"


def test_only_data_health_depth_optional_timing_and_net_value_gate(monkeypatch):
    model(monkeypatch)
    f={"available":True}
    for b,flow in ((book(age=16),f),(book(size=".25"),f),(book(),{})):
        assert brain.decide(market(),reference(),[],[],b,flow,NOW)["action"]=="WAIT"
    monkeypatch.setattr(brain,"PAPER_MIN_REMAINING_SECONDS",60)
    assert brain.decide(market(59),reference(),[],[],book(),f,NOW)["action"]=="WAIT"
    monkeypatch.setattr(brain,"PAPER_NEWS_BLACKOUT_ENABLED",True)
    monkeypatch.setattr(brain,"_et_windows",lambda *_:(True,False))
    assert brain.decide(market(),reference(),[],[],book(),f,NOW)["action"]=="WAIT"


def test_exit_uses_observed_bid_and_current_model_or_observed_barrier():
    f={"available":True}
    d={"forecast_available":True,"paper_continuation_values":{"YES":.55,"NO":.45}}
    p={"ticker":TICKER,"side":"YES","created":NOW-60,
       "take_profit":.1,"invalidation_rule":{"type":"MODEL_FIRST_PASSAGE",
           "side":"YES","barrier_usd":101.,"initial_passage_probability":.65}}
    b=book(yes=".60",no=".39")
    e=evaluate_exit(p,market(),reference(),[],b,f,NOW,decision=d)
    assert e["exit_reason"]=="MODEL_EDGE_DECAY" and e["exit_price"]==.6
    d["paper_continuation_values"]["YES"]=.9
    assert evaluate_exit(p,market(),reference(),[],b,f,NOW,decision=d) is None
    e=evaluate_exit(p,market(),reference(101.),[],b,f,NOW,decision=d)
    assert e["exit_reason"]=="FIRST_PASSAGE_TARGET"
    assert e["observed_barrier_reached"] and not e["order_placed"]
    for ref,bk,flow in ((reference(101.,age=6),b,f),(reference(101.),book(age=16),f),
                        (reference(101.),b,{})):
        assert evaluate_exit(p,market(),ref,[],bk,flow,NOW,decision=d) is None


def test_ledger_accepts_valid_subcent_and_final_seconds_paper_fills(tmp_path):
    ledger=Ledger(str(tmp_path/"model-paper.sqlite"))
    m={**market(.5),"yes_ask":.005}
    rule={"type":"MODEL_FIRST_PASSAGE","side":"YES","barrier_usd":101.,
          "initial_passage_probability":.65}
    try:
        entry=ledger.trade(m,"YES",NOW,.8,"AUTO_PAPER",invalidation_rule=rule)
        assert entry["entry"]==.005
        assert ledger.open_paper(TICKER)["invalidation_rule"]==rule
        closed=ledger.close_paper(TICKER,.2,"FIRST_PASSAGE_TARGET",NOW+.1)
        assert closed["exit_price"]==.2
        assert ledger.close_paper(TICKER,.3,"MODEL_EDGE_DECAY",NOW+.2) is None
    finally:
        ledger.conn.close()
