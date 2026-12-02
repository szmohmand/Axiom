"""Isolated Phase 3 live worker state, ledger and warmup failure boundaries."""
from types import SimpleNamespace

import pytest

from app.orderbook import normalize_orderbook
from test_e2e_synthetic import env


def _stream(clock, provider, **replacements):
    data={"status":"STREAMING","authenticated_stream_verified":True,
          "latest_value_usd":"90325.",
          "source_ts_ms":int(clock.now*1000),
          "axiom_received_at_ms":int(clock.now*1000),
          "btc_1m_candles":provider.candles()[-36:],
          "btc_5m_candles":[],
          "brti_sigma_5s_3m":None,
          "candle_quality":{"status":"WARMING_BRTI_LIVE","bars_used":0}}
    return {**data,**replacements}


def _book(m,now):
    return normalize_orderbook({"orderbook_fp":{
        "yes_dollars":[[".33","20"]],"no_dollars":[[".65","20"]]}},
        m["ticker"],now)


def _decision(action="WAIT",**changes):
    side="YES" if action=="BUY_YES" else "NO" if action=="BUY_NO" else None
    base={"action":action,"side":side,
          "setup_type":"UNIFIED_FAIR_VALUE" if side else "NONE",
          "fair_prob":.92 if side else None,
          "prob_above":.92,"prob_below":.08,
          "forecast_available":True,"model_method":"test_authenticated_brti_t",
          "reason":"mock authenticated BRTI valuation",
          "entry_price":.35 if side else None,
          "take_profit":None,
          "fair_value":{"YES":.92,"NO":.08},"required_edge":{"YES":.01,"NO":.01},
          "forecast_direction":"ABOVE",
          "invalidation_rule":None,
          "kill_switch_triggered":False,"order_placed":False,"read_only":True,
          "exit_signal":None}
    return {**base,**changes}


@pytest.fixture
def live(env,monkeypatch):
    main,clock,provider,client,_=env
    main.DEMO=False
    main.AUTO_PAPER=False
    clock.now=provider.close-450
    monkeypatch.setattr(main.brti_tracker,"snapshot",
                        lambda now_ms=None:_stream(clock,provider))
    monkeypatch.setattr(main.flow_tracker,"snapshot",lambda now:{
        "available":False,"venues":[],"CVD_norm_60s":0.,
        "cvd_60_span":0,"cvd_90s_span":0,"cvd_5m_span":0})
    provider.orderbook=lambda market,now=None:_book(market,clock.now)
    monkeypatch.setattr(main,"axiom_decide",lambda *_a,**_k:_decision())
    return main,clock,provider,client


def test_live_api_stream_startup_and_unavailable_market(live,monkeypatch):
    main,clock,provider,client=live
    first=main.update_once()
    assert first["status"]=="LIVE"
    assert first["warmup"]["status"]=="WARMING"
    assert first["model"]["available"]
    assert first["trade_decision"]["order_placed"] is False
    assert first["paper_exit"] is None
    assert client.get("/api/state").json()["ledger_available"] is True
    monkeypatch.setattr(provider,"market",lambda *_:None)
    bad=main.update_once()
    assert bad["status"]=="DEGRADED" and "kalshi" in bad["errors"]
    assert bad["trade_decision"]["action"]=="WAIT"


def test_bad_stream_and_book_unavailability_fail_closed(live,monkeypatch):
    main,clock,provider,_=live
    monkeypatch.setattr(main.brti_tracker,"snapshot",
                        lambda now_ms=None:_stream(clock,provider,status="STALE"))
    bad=main.update_once()
    assert bad["status"]=="DEGRADED"
    assert "brti_stream" in bad["errors"]
    monkeypatch.setattr(main.brti_tracker,"snapshot",
                        lambda now_ms=None:_stream(clock,provider,latest_value_usd="nan"))
    bad=main.update_once()
    assert "brti_stream" in bad["errors"]
    attempts={"n":0}
    def raise_invalid(**_kw):
        attempts["n"]+=1
        if attempts["n"]==1:
            raise ValueError("bad BRTI snapshot")
        return _stream(clock,provider)
    monkeypatch.setattr(main.brti_tracker,"snapshot",raise_invalid)
    bad=main.update_once()
    assert "brti_stream" in bad["errors"]
    monkeypatch.setattr(main.brti_tracker,"snapshot",
                        lambda now_ms=None:_stream(clock,provider))
    def raise_market(*_a):
        raise ConnectionError("kalshi offline")
    monkeypatch.setattr(provider,"market",raise_market)
    bad=main.update_once()
    assert "kalshi" in bad["errors"]


def test_book_error_does_not_invent_liquidity_or_orders(live,monkeypatch):
    main,clock,provider,_=live
    def no_book(*_args,**_kwargs):
        raise TimeoutError("public depth unavailable")
    provider.orderbook=no_book
    state=main.update_once()
    assert state["orderbook"]["available"] is False
    assert state["execution_intelligence"]["order_placed"] is False
    assert main.ledger.data()["count"]["paper"]==0


def test_forecast_exception_and_paper_read_failure_do_not_crash(live,monkeypatch):
    main,clock,provider,_=live
    def fail_decision(*_args,**_kwargs):
        raise ValueError("invalid transient model")
    monkeypatch.setattr(main,"axiom_decide",fail_decision)
    bad=main.update_once()
    assert "forecast" in bad["errors"]
    monkeypatch.setattr(main,"axiom_decide",lambda *_a,**_k:_decision())
    def fail_position(*_):
        raise RuntimeError("ledger unavailable")
    monkeypatch.setattr(main.ledger,"open_paper",fail_position)
    bad=main.update_once()
    assert "ledger_read" in bad["errors"]


def test_one_contract_paper_auto_entry_and_early_close_during_warmup(live,monkeypatch):
    main,clock,provider,_=live
    main.AUTO_PAPER=True
    monkeypatch.setattr(main,"axiom_decide",lambda *_a,**_k:_decision("BUY_YES"))
    opened=main.update_once()
    assert opened["trade_decision"]["order_placed"] is False
    row=main.ledger.open_paper(provider.ticker)
    assert row is not None
    assert row["take_profit"] is None
    assert row["invalidation_rule"] is None
    assert main.ledger.data()["count"]["paper"]==1
    clock.now+=5
    provider.orderbook=lambda market,now=None: normalize_orderbook(
        {"orderbook_fp":{"yes_dollars":[[".80","10"]],
                         "no_dollars":[[".15","10"]]}},market["ticker"],clock.now)
    assert main.update_once()["paper_exit"] is None  # No exit on unhealthy flow.
    monkeypatch.setattr(main.flow_tracker,"snapshot",lambda now:{"available":True,"venues":[]})
    monkeypatch.setattr(main,"axiom_decide",lambda *_a,**_k:_decision("WAIT",prob_above=.6,prob_below=.4,fair_value={"YES":.6,"NO":.4}))
    closed=main.update_once()
    assert closed["paper_exit"]["exit_reason"]=="MODEL_EDGE_DECAY"
    assert closed["paper_exit"]["exit_price"]==.8
    assert closed["trade_decision"]["action"]=="WAIT"
    assert main.ledger.data()["count"]["paper"]==1
    assert main.ledger.open_paper(provider.ticker) is None


def test_ledger_write_failure_keeps_live_entry_disabled(live,monkeypatch):
    main,clock,provider,_=live
    monkeypatch.setattr(main,"axiom_decide",lambda *_a,**_k:_decision("BUY_YES"))
    def fail(*_args,**_kwargs):
        raise OSError("disk write failed")
    monkeypatch.setattr(main.ledger,"observed",fail)
    bad=main.update_once()
    assert "ledger_write" in bad["errors"]
    assert bad["trade_decision"]["action"]=="WAIT"
    assert main.ledger.data()["count"]["paper"]==0


def test_stale_state_and_worker_status_are_not_reported_healthy(live,monkeypatch):
    main,clock,provider,client=live
    first=main.update_once()
    with main.state_lock:
        main.state["last_attempt"]=clock.now-1000
        view=main._view_locked(clock.now)
    assert not view["ok"]
    assert "worker_stale" in view["errors"]
    assert view["trade_decision"]["action"]=="WAIT"
    with main.state_lock:
        main.state["errors"]["worker"]="worker disconnected"
        main._refresh_status_locked()
        assert main.state["status"]=="ERROR"
        main.state["errors"].pop("worker")


def test_existing_paper_without_exit_stays_open_and_validation_fault_isolated(live,monkeypatch):
    main,clock,provider,_=live
    m=provider.market(clock.now)
    main.ledger.trade(m,"YES",clock.now-8,take_profit=.95)
    waiting=main.update_once()
    assert waiting["paper_exit"] is None
    assert waiting["trade_decision"]["action"]=="WAIT"
    assert main.ledger.open_paper(m["ticker"]) is not None
    def invalid_open(*_args):
        raise ValueError("malformed stored paper position")
    monkeypatch.setattr(main.ledger,"open_paper",invalid_open)
    fault=main.update_once()
    assert "ledger_read" in fault["errors"]
    assert fault["trade_decision"]["action"]=="WAIT"


def test_duplicate_auto_paper_cannot_be_written(live,monkeypatch):
    main,clock,provider,_=live
    main.AUTO_PAPER=True
    monkeypatch.setattr(main,"axiom_decide",lambda *_a,**_k:_decision("BUY_YES"))
    def duplicate(*_args,**_kwargs):
        raise ValueError("Existing paper ticker")
    monkeypatch.setattr(main.ledger,"trade",duplicate)
    state=main.update_once()
    assert state["trade_decision"]["action"]=="BUY_YES"
    assert main.ledger.data()["count"]["paper"]==0


def test_persistent_settlement_fault_blocks_entries_and_marks_model_wait(live,monkeypatch):
    main,clock,provider,_=live
    monkeypatch.setattr(main,"axiom_decide",lambda *_a,**_k:_decision("BUY_YES"))
    with main.state_lock:
        main.state["errors"]["settlement"]="settlement temporarily offline"
    result=main.update_once()
    assert result["model"]["available"] is True
    assert result["model"]["side"]=="WAIT"
    assert result["engines"][0]["side"]=="WAIT"
    assert result["trade_decision"]["action"]=="WAIT"
    assert "settlement" in result["errors"]


def test_demo_market_failure_survives_without_calling_live_exchange(env):
    main,clock,provider,client,_=env
    provider.fail_market=True
    state=main.update_once()
    assert "kalshi" in state["errors"]
    assert state["trade_decision"]["order_placed"] is False



def test_constituent_worker_failure_exposed_in_health_and_state(live):
    main,clock,provider,client=live
    main.flow_tracker.connection_event(
        "coinbase", "BACKOFF", error=RuntimeError("WebSocket 1009 MESSAGE_TOO_BIG"),
        now=clock.now)
    result=main.update_once()
    assert result["status"]=="DEGRADED"
    assert "constituent_coinbase" in result["errors"]
    feed=result["constituent_feeds"]["coinbase"]
    assert feed["connection_status"]=="BACKOFF"
    assert "1009" in feed["last_error"]
    assert feed["last_valid_book_at"] is None
    assert result["trade_decision"]["order_placed"] is False
    assert result["trade_decision"]["read_only"] is True

    health=client.get("/health")
    assert health.status_code==503
    h=health.json()
    assert "constituent_coinbase" in h["errors"]
    assert h["constituent_feeds"]["coinbase"]["connection_status"]=="BACKOFF"
    state=client.get("/api/state")
    assert state.status_code==200
    assert "constituent_coinbase" in state.json()["errors"]
    assert state.json()["constituent_feeds"]["coinbase"]["health_error"]

    # Diagnostic worker faults are not inserted into persistent model error
    # state; a recovered connection can clear the health warning.
    assert "constituent_coinbase" not in main.state["errors"]
    main.flow_tracker.connection_event("coinbase", "CONNECTING", now=clock.now)
    main.flow_tracker.connection_event("coinbase", "SUBSCRIPTION_SENT", now=clock.now)
    recovered=main.update_once()
    assert "constituent_coinbase" not in recovered["errors"]
    assert recovered["trade_decision"]["order_placed"] is False


def test_subscription_without_valid_book_or_trade_surfaces_after_grace(live):
    main,clock,provider,client=live
    main.flow_tracker.connection_event("kraken", "SUBSCRIPTION_SENT", now=clock.now-40)
    diag=main.update_once()
    assert diag["errors"]["constituent_kraken"] == "No recent valid order book"
    main.flow_tracker._book("kraken", {90000.: 3.}, {90001.: 5.},
                           clock.now, snapshot=True)
    diag=main.update_once()
    assert diag["errors"]["constituent_kraken"] == "No recent accepted trades"
    main.flow_tracker._trade("kraken", "id-123", "buy", 1., clock.now)
    diag=main.update_once()
    assert "constituent_kraken" not in diag["errors"]
    assert diag["constituent_feeds"]["kraken"]["ready"] is True
    assert diag["execution_intelligence"]["order_placed"] is False


def test_optional_tape_failure_and_missing_book_reader_do_not_corrupt_forecast(live,monkeypatch):
    main,clock,provider,_=live
    def fail(*_a,**_k):
        raise RuntimeError("optional metadata unavailable")
    monkeypatch.setattr(main.market_tape,"observe",fail)
    monkeypatch.setattr(main.market_tape,"snapshot",fail)
    monkeypatch.setattr(provider,"orderbook",None)
    result=main.update_once()
    assert result["model"]["available"]
    assert not result["orderbook"]["available"]
    assert result["trade_decision"]["action"]=="WAIT"
    assert not result["trade_decision"]["order_placed"]


@pytest.mark.parametrize("kind,expected",[(ValueError,"paper_exit"),(RuntimeError,"ledger_write")])
def test_paper_exit_failures_are_isolated(live,monkeypatch,kind,expected):
    main,clock,provider,_=live
    market=provider.market(clock.now)
    main.ledger.trade(market,"YES",clock.now-10)
    def fail(*_a,**_k):
        raise kind("injected exit failure")
    monkeypatch.setattr(main,"evaluate_exit",fail)
    result=main.update_once()
    assert expected in result["errors"]
    assert result["trade_decision"]["action"]=="WAIT"
    assert main.ledger.open_paper(market["ticker"]) is not None


def test_manual_paper_closed_and_insufficient_depth_rejected(env):
    main,clock,provider,client,_=env
    clock.now=provider.close-600
    main.update_once()
    auth={"Authorization":"Bearer synthetic-local-testing-token"}
    with main.state_lock:
        main.state["market"]["close_ts"]=clock.now
    result=client.post("/api/paper",json={"side":"YES"},headers=auth)
    assert result.status_code==409 and result.json()["detail"]=="Contract closed"
    with main.state_lock:
        main.state["market"]["close_ts"]=provider.close
        main.state["orderbook"]=normalize_orderbook({"orderbook_fp":{
            "yes_dollars":[[".33","5"]],"no_dollars":[[".65",".1"]]}},
            provider.ticker,clock.now)
    result=client.post("/api/paper",json={"side":"YES"},headers=auth)
    assert result.status_code==409 and result.json()["detail"]=="No complete paper ask depth"
    assert main.ledger.data()["count"]["paper"]==0


def test_manual_live_paper_enforces_the_same_required_edge(live):
    main,clock,provider,client=live
    main.update_once()
    auth={"Authorization":"Bearer synthetic-local-testing-token"}
    denied=client.post("/api/paper",json={"side":"NO"},headers=auth)
    assert denied.status_code==409
    assert "required minimum" in denied.json()["detail"]
    accepted=client.post("/api/paper",json={"side":"YES"},headers=auth)
    assert accepted.status_code==200
    row=main.ledger.open_paper(provider.ticker)
    assert main.ledger.data()["trades"][0]["model_prob"]==.92
    assert row["invalidation_rule"] is None


def test_dashboard_rollup_preserves_ohlc_and_timestamp_units():
    from app.main import _rollup_candles
    assert _rollup_candles([],300)==[]
    rows=[{"t":300,"open":100,"high":103,"low":99,"close":102},
          {"ts":360,"open":102,"high":105,"low":98,"close":104},
          {"time":1_800_000_000_000,"open":104,"high":105,"low":103,"close":105},
          {"open":1,"high":2,"low":1,"close":2}]
    out=_rollup_candles(rows,300)
    assert out==[{"t":300,"open":100,"high":105,"low":98,"close":104},
                 {"t":1_800_000_000,"open":104,"high":105,"low":103,"close":105}]
