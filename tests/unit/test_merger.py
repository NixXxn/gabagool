import time
from types import SimpleNamespace

from eth_account import Account
from eth_utils import keccak

from src.db import TradingDatabase
from src.gamma_client import GammaClient
from src.merger import (
    CONDITIONAL_TOKENS, CTF_ADAPTER, POSITION_MANAGER, ROUTER, PairMerger,
    RelayerQuotaError, approval_calldata, condition_bytes31, merge_call,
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
