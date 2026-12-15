import time
from types import SimpleNamespace

from eth_account import Account
from eth_utils import keccak

from src.db import TradingDatabase
from src.gamma_client import GammaClient
from src.merger import (
    CONDITIONAL_TOKENS, CTF_ADAPTER, POSITION_MANAGER, ROUTER, PairMerger,
    REDEEM_BATCH, REDEEM_MAX_WAIT, REDEEM_SETTLE_WAIT, REDEEM_TRIES,
    RelayerQuotaError, approval_calldata, condition_bytes31, merge_call, redeem_call,
    share_units, sign_wallet_batch,
)

CONDITION = "0x" + "ab" * 31 + "00"


def test_v2_merge_uses_the_router_and_31_bytes():
    call = merge_call(CONDITION, share_units(12.5), "v2")
    assert call["target"] == ROUTER and call["ledger"] == POSITION_MANAGER
    data = bytes.fromhex(call["data"][2:])
    assert data[:4] == keccak(text="merge(bytes31,uint256)")[:4]
    assert data[4:35] == bytes.fromhex("ab" * 31)
    assert int.from_bytes(data[36:68], "big") == 12_500_000


def test_ctf_merge_goes_through_the_adapter():
    call = merge_call("0x" + "cd" * 32, 5_000_000, "")
    assert call["target"] == CTF_ADAPTER and call["ledger"] == CONDITIONAL_TOKENS
    assert bytes.fromhex(call["data"][2:])[:4] == keccak(
        text="mergePositions(address,bytes32,bytes32,uint256[],uint256)"
    )[:4]


def test_condition_id_must_be_31_bytes():
    assert len(condition_bytes31(CONDITION)) == 31
    try:
        condition_bytes31("0x" + "ab" * 32)
    except ValueError:
        return
    raise AssertionError("a 32-byte id without padding is not a v2 id")


def test_approval_and_batch_signature():
    data = approval_calldata(ROUTER)
    assert data.startswith("0x" + keccak(text="setApprovalForAll(address,bool)")[:4].hex())
    wallet = Account.create()
    calls = [{"target": POSITION_MANAGER, "value": "0", "data": data}]
    sig = sign_wallet_batch(wallet, 137, "0x" + "11" * 20, 3, int(time.time()) + 60, calls)
    assert sig.startswith("0x") and len(sig) == 132


def test_quota_pauses_merging_until_reset():
    merger = PairMerger(SimpleNamespace(), dry_run=False)
    merger._warned = True  # skip the missing-keys log path in ready()
    # Force ready() True without env keys by stubbing it.
    merger.ready = lambda: True  # type: ignore
    assert merger.available() is True
    merger.note_quota(time.time() + 60, "0 units remaining")
    assert merger.available() is False
    merger._quota_until = time.time() - 1
    assert merger.available() is True
    err = RelayerQuotaError("429", time.time() + 100)
    assert err.reset_at > time.time()


def test_redeem_call_matches_what_the_polymarket_ui_sends():
    # One call of batch 0xd394cb71...081e67: five Down shares of a resolved window.
    condition = "0x015220244f1309f20e80f18e9fcd1b98d5" + "00" * 15
    call = redeem_call(condition, 1, share_units(5))
    assert call["target"] == ROUTER and call["value"] == "0"
    assert call["data"] == (
        "0xd217a3cc"
        "015220244f1309f20e80f18e9fcd1b98d5000000000000000000000000000000"
        "0000000000000000000000000000000000000000000000000000000000000001"
        "00000000000000000000000000000000000000000000000000000000004c4b40"
    )


class _Redeemer(PairMerger):
    """PairMerger with the relayer and the data API replaced by lists."""

    def __init__(self, db=None):
        super().__init__(SimpleNamespace(), dry_run=False, db=db)
        self.held = {}
        self.sent = []
        self.state = "STATE_CONFIRMED"

    def ready(self):
        return True

    def held_shares(self, condition_id, token_ids, timeout=10):
        return {token: self.held.get(token, 0.0) for token in token_ids}

    def _submit_batch(self, calls, metadata):
        self.sent.append((calls, metadata))
        return f"tx{len(self.sent)}"

    def _tx_state(self, tx_id):
        return {"state": self.state, "error": ""}


def _queue(merger, count, now=1000.0, held=5.0):
    for i in range(count):
        token = f"tok{i}"
        merger.held[token] = held
        assert merger.queue_redeem(f"btc-updown-5m-{i}", CONDITION, "v2", token, i % 2, now=now)


def test_lost_positions_go_out_ten_at_a_time_once_resolved():
    merger = _Redeemer()
    _queue(merger, 12)
    # The condition needs time to resolve on-chain.
    assert merger.sweep_redeems(now=1000.0 + REDEEM_SETTLE_WAIT - 1) == 0 and merger.sent == []
    now = 1000.0 + REDEEM_SETTLE_WAIT
    merger.sweep_redeems(now=now)
    calls, metadata = merger.sent[0]
    assert len(calls) == REDEEM_BATCH and metadata == "Redeem positions"
    assert calls[1] == redeem_call(CONDITION, 1, 5_000_000)
    # Nothing else is sent, and no merge starts, while the batch is in flight.
    assert merger.submit("m", CONDITION, "v2", False, 10) is None
    assert merger.sweep_redeems(now=now + 1) == 0 and len(merger.sent) == 1
    assert merger.sweep_redeems(now=now + 20) == REDEEM_BATCH
    assert len(merger.redeems) == 2 and merger.redeem_pending is None
    # Two are less than a batch: they wait, then go out anyway.
    merger.sweep_redeems(now=now + 30)
    assert len(merger.sent) == 1
    merger.sweep_redeems(now=now + REDEEM_MAX_WAIT)
    assert len(merger.sent) == 2 and len(merger.sent[1][0]) == 2


def test_redeem_skips_empty_balances_old_books_and_dry_run():
    merger = _Redeemer()
    assert merger.queue_redeem("s", "0x" + "cd" * 32, "", "old", 0) is False
    assert PairMerger(SimpleNamespace(), dry_run=True).queue_redeem("s", CONDITION, "v2", "t", 0) is False
    _queue(merger, REDEEM_BATCH)
    assert merger.queue_redeem("again", CONDITION, "v2", "tok0", 0) is False
    merger.held["tok0"] = 0.0          # merged or already redeemed
    merger.held["tok1"] = 10.6976      # the wallet holds more than the bot booked
    merger.sweep_redeems(now=1000.0 + REDEEM_SETTLE_WAIT)
    calls = merger.sent[0][0]
    assert len(calls) == REDEEM_BATCH - 1 and "tok0" not in merger.redeems
    assert calls[0] == redeem_call(CONDITION, 1, 10_697_600)


def test_redeem_waits_for_merges_and_quota():
    merger = _Redeemer()
    _queue(merger, REDEEM_BATCH)
    now = 1000.0 + REDEEM_SETTLE_WAIT
    merger.pending["m"] = {"tx_id": "x", "shares": 5.0, "since": now}
    merger.sweep_redeems(now=now)
    assert merger.sent == []
    merger.pending.clear()
    merger.note_quota(time.time() + 60)
    merger.sweep_redeems(now=now)
    assert merger.sent == []
    merger._quota_until = 0.0

    def no_quota(calls, metadata):
        raise RelayerQuotaError("429", time.time() + 100)

    merger._submit_batch = no_quota
    merger.sweep_redeems(now=now)
    assert merger.available() is False and len(merger.redeems) == REDEEM_BATCH


def test_failed_redeems_are_retried_then_given_up():
    merger = _Redeemer()
    _queue(merger, REDEEM_BATCH)
    merger.state = "STATE_FAILED"
    now = 1000.0 + REDEEM_SETTLE_WAIT
    for attempt in range(REDEEM_TRIES):
        merger.sweep_redeems(now=now)
        assert len(merger.sent) == attempt + 1
        assert merger.sweep_redeems(now=now + 20) == 0
        now += 20 + REDEEM_SETTLE_WAIT
    assert merger.redeems == {} and merger.redeem_pending is None


def test_redeem_queue_survives_a_restart(tmp_path):
    db = TradingDatabase(str(tmp_path / "t.db"))
    merger = _Redeemer(db=db)
    _queue(merger, 3)
    merger.flush_db()
    again = _Redeemer(db=db)
    assert sorted(again.redeems) == ["tok0", "tok1", "tok2"]
    assert again.redeems["tok1"]["outcome_index"] == 1
    again.held = dict(merger.held)
    now = 1000.0 + REDEEM_SETTLE_WAIT + REDEEM_MAX_WAIT
    again.sweep_redeems(now=now)
    again.sweep_redeems(now=now + 20)
    again.flush_db()
    assert _Redeemer(db=db).redeems == {}


def test_ledger_markouts(tmp_path):
    db = TradingDatabase(str(tmp_path / "t.db"))
    db.ledger_add("m", "btc-updown-15m-1", "15m", "YES", "tok", "BUY", "value", 0.5, 5, 0.56, 0.51, ts=1000.0)
    assert db.ledger_due_markouts(1005.0) == []
    due = [dict(row) for row in db.ledger_due_markouts(1011.0)]
    assert len(due) == 1
    db.ledger_set_markout(due[0]["id"], "mid_10", 0.53)
    rows = [dict(row) for row in db.ledger_due_markouts(1061.0)]
    assert rows[0]["mid_10"] == 0.53 and rows[0]["mid_60"] is None


def test_gamma_parses_window_fields():
    market = GammaClient().parse_market({
        "id": "1", "slug": "btc-updown-15m-1765000000", "question": "q",
        "outcomes": '["Up","Down"]', "clobTokenIds": '["a","b"]',
        "endDate": "2026-12-14T12:15:00Z", "eventStartTime": "2026-12-14T12:00:00Z",
        "conditionId": CONDITION, "version": "v2",
        "events": [{"eventMetadata": {"priceToBeat": 46872.63}}],
        "cryptoMarketConfig": {"twapEnabled": True, "twapLookbackSeconds": 60},
    })
    assert market.asset == "BTC" and market.timeframe == "15m"
    assert market.price_to_beat == 46872.63 and market.twap_lookback == 60
    assert market.start_date.timestamp() == market.end_date.timestamp() - 900
    assert market.condition_id == CONDITION and market.version == "v2"
    assert market.price_tick == 0.01


def test_gamma_reads_sub_penny_ticks():
    market = GammaClient().parse_market({
        "id": "2", "slug": "btc-updown-15m-1", "question": "q",
        "outcomes": '["Up","Down"]', "clobTokenIds": '["a","b"]',
        "endDate": "2026-12-14T12:15:00Z", "orderPriceMinTickSize": 0.001,
        "orderMinSize": 5,
    })
    assert market.price_tick == 0.001
