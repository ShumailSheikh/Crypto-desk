"""Fixture tests for smart-money buy detection and flag aggregation."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine.roles.smart_money import aggregate_flags, detect_buys, load_wallets, wallets_per_cycle  # noqa: E402

WALLET = "Wallet1111111111111111111111111111111111111"
TOKEN = "TokenMint111111111111111111111111111111111"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


def _token(owner: str, mint: str, amount: str, decimals: int = 6) -> dict:
    return {
        "owner": owner,
        "mint": mint,
        "uiTokenAmount": {"amount": amount, "decimals": decimals, "uiAmount": None},
    }


def _tx(*, pre_sol: int, post_sol: int, pre_tokens: list, post_tokens: list, fee: int = 5000) -> dict:
    return {
        "blockTime": 1798700000,
        "transaction": {
            "signatures": ["sig-fixture"],
            "message": {"accountKeys": [{"pubkey": WALLET, "signer": True}]},
        },
        "meta": {
            "err": None,
            "fee": fee,
            "preBalances": [pre_sol],
            "postBalances": [post_sol],
            "preTokenBalances": pre_tokens,
            "postTokenBalances": post_tokens,
        },
    }


class WalletSeedTest(unittest.TestCase):
    def test_unipcs_is_included_and_hourly_rotation_covers_every_wallet(self):
        wallets = load_wallets()
        handles = [row["handle"] for row in wallets]
        self.assertIn("unipcs", handles)
        unipcs = next(row for row in wallets if row["handle"] == "unipcs")
        self.assertEqual(unipcs["wallet"], "2heJbC32Tpfcb3nbUb5ER61K11FGZVfVGtVnDm6LDogF")
        self.assertGreaterEqual(len(wallets), 50)
        self.assertLessEqual(len(wallets), 180)
        # Fast cycles should cover the list within about 45 minutes.
        per_cycle = wallets_per_cycle(len(wallets))
        cycles_in_cover = 45 * 60 // 120
        self.assertGreaterEqual(per_cycle * cycles_in_cover, len(wallets))


class BuyDetectionTest(unittest.TestCase):
    def test_sol_spend_and_token_increase_is_a_buy(self):
        tx = _tx(
            pre_sol=2_000_000_000,
            post_sol=1_000_000_000,
            pre_tokens=[],
            post_tokens=[_token(WALLET, TOKEN, "1500000", 6)],
        )
        buys = detect_buys(tx, WALLET, sol_usd=100.0)
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["mint"], TOKEN)
        self.assertGreater(buys[0]["usd"], 90.0)

    def test_usdc_spend_and_token_increase_is_a_buy(self):
        tx = _tx(
            pre_sol=1_000_000_000,
            post_sol=999_995_000,
            pre_tokens=[_token(WALLET, USDC, "50000000")],
            post_tokens=[
                _token(WALLET, USDC, "20000000"),
                _token(WALLET, TOKEN, "9000000"),
            ],
        )
        buys = detect_buys(tx, WALLET, sol_usd=100.0)
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["mint"], TOKEN)
        self.assertAlmostEqual(buys[0]["usd"], 30.0, places=2)

    def test_sponsored_receipt_without_wallet_spend_is_not_a_buy(self):
        payer = "Payer11111111111111111111111111111111111111"
        tx = {
            "blockTime": 1798700000,
            "transaction": {
                "signatures": ["sig-sponsored"],
                "message": {
                    "accountKeys": [
                        {"pubkey": payer, "signer": True},
                        {"pubkey": WALLET, "signer": False},
                    ]
                },
            },
            "meta": {
                "err": None,
                "fee": 5000,
                "preBalances": [2_000_000_000, 1_000_000],
                "postBalances": [1_000_000_000, 1_000_000],
                "preTokenBalances": [],
                "postTokenBalances": [_token(WALLET, TOKEN, "1500000", 6)],
            },
        }
        self.assertEqual(detect_buys(tx, WALLET, sol_usd=100.0), [])

    def test_sponsored_fee_still_prices_the_wallet_usdc_spend(self):
        payer = "Payer11111111111111111111111111111111111111"
        tx = {
            "blockTime": 1798700000,
            "transaction": {
                "signatures": ["sig-usdc-sponsored"],
                "message": {
                    "accountKeys": [
                        {"pubkey": payer, "signer": True},
                        {"pubkey": WALLET, "signer": False},
                    ]
                },
            },
            "meta": {
                "err": None,
                "fee": 5000,
                "preBalances": [2_000_000_000, 1_000_000],
                "postBalances": [1_999_995_000, 1_000_000],
                "preTokenBalances": [_token(WALLET, USDC, "40000000")],
                "postTokenBalances": [
                    _token(WALLET, USDC, "15000000"),
                    _token(WALLET, TOKEN, "9000000"),
                ],
            },
        }
        buys = detect_buys(tx, WALLET, sol_usd=100.0)
        self.assertEqual(len(buys), 1)
        self.assertAlmostEqual(buys[0]["usd"], 25.0, places=2)

    def test_dust_sol_spend_is_ignored(self):
        tx = _tx(
            pre_sol=1_000_000_000,
            post_sol=950_000_000,
            pre_tokens=[],
            post_tokens=[_token(WALLET, TOKEN, "1500000", 6)],
        )
        # 0.05 SOL at $100 is $5, below the $10 floor.
        self.assertEqual(detect_buys(tx, WALLET, sol_usd=100.0), [])

    def test_token_transfer_without_spend_is_not_a_buy(self):
        tx = _tx(
            pre_sol=1_000_000_000,
            post_sol=999_995_000,
            pre_tokens=[],
            post_tokens=[_token(WALLET, TOKEN, "9000000")],
        )
        self.assertEqual(detect_buys(tx, WALLET, sol_usd=100.0), [])

    def test_failed_transaction_is_ignored(self):
        tx = _tx(
            pre_sol=2_000_000_000,
            post_sol=1_000_000_000,
            pre_tokens=[],
            post_tokens=[_token(WALLET, TOKEN, "1500000")],
        )
        tx["meta"]["err"] = {"InstructionError": [0, "Custom"]}
        self.assertEqual(detect_buys(tx, WALLET), [])


class FlagAggregationTest(unittest.TestCase):
    def _buy(self, wallet: str, handle: str, hours_ago: float, mint: str = TOKEN) -> dict:
        when = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
        return {
            "wallet": wallet,
            "handle": handle,
            "mint": mint,
            "symbol": "ABC",
            "usd": 25.0,
            "boughtAt": when.isoformat(),
        }

    def test_dust_receipts_do_not_create_a_flag(self):
        buys = [self._buy(f"w{i}", f"h{i}", 1) for i in range(3)]
        for buy in buys:
            buy["usd"] = 0.4
        self.assertEqual(aggregate_flags(buys), [])

    def test_three_wallets_flag_and_two_wallets_watch(self):
        buys = [
            self._buy("w1", "a", 1),
            self._buy("w2", "b", 2),
            self._buy("w3", "c", 3),
            self._buy("w1", "a", 1, mint="WatchMint111111111111111111111111111111"),
            self._buy("w2", "b", 2, mint="WatchMint111111111111111111111111111111"),
            self._buy("w9", "solo", 1, mint="SoloMint1111111111111111111111111111111"),
        ]
        flags = aggregate_flags(buys)
        by_mint = {row["mint"]: row for row in flags}
        self.assertEqual(by_mint[TOKEN]["wallets"], 3)
        self.assertEqual(by_mint[TOKEN]["tier"], "flag")
        self.assertEqual(by_mint[TOKEN]["handles"], ["a", "b", "c"])
        self.assertEqual(by_mint["WatchMint111111111111111111111111111111"]["tier"], "watch")
        self.assertNotIn("SoloMint1111111111111111111111111111111", by_mint)

    def test_buys_older_than_24h_are_ignored(self):
        buys = [
            self._buy("w1", "a", 1),
            self._buy("w2", "b", 2),
            self._buy("w3", "c", 30),
        ]
        flags = aggregate_flags(buys)
        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0]["wallets"], 2)
        self.assertEqual(flags[0]["tier"], "watch")
        self.assertEqual(flags[0]["handles"], ["a", "b"])

    def test_only_stale_buys_produce_no_flags(self):
        buys = [
            self._buy("w1", "a", 25),
            self._buy("w2", "b", 26),
            self._buy("w3", "c", 30),
        ]
        self.assertEqual(aggregate_flags(buys), [])


if __name__ == "__main__":
    unittest.main()
