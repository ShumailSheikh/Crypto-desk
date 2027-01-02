"""Early-pool rug rules and smart-money boost windows."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine.roles.smart_money import aggregate_flags  # noqa: E402


class BoostWindowTest(unittest.TestCase):
    def test_three_wallets_in_24h_flag(self):
        now = datetime.now(timezone.utc)
        buys = []
        for i, wallet in enumerate(("w1", "w2", "w3")):
            buys.append({
                "wallet": wallet,
                "handle": wallet,
                "mint": "mint-a",
                "symbol": "AAA",
                "usd": 10,
                "boughtAt": (now - timedelta(hours=3 + i)).isoformat(),
            })
        flags = aggregate_flags(buys, now_ts=now.timestamp())
        self.assertEqual(flags[0]["wallets"], 3)
        self.assertEqual(flags[0]["tier"], "flag")


if __name__ == "__main__":
    unittest.main()
