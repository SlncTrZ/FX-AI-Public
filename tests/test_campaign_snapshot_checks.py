import unittest
from types import SimpleNamespace as S
from datetime import datetime, timezone, timedelta
from research.snapshot_checks import audit_snapshots

class SnapshotChecks(unittest.TestCase):
    def snap(self, seconds=300, price=1.0, tf="M5"):
        t=datetime(2026,11,2,tzinfo=timezone.utc)
        bar=S(time_utc=t,open=price,high=price,low=price,close=price)
        return S(bid=1.,ask=1.1,captured_at_utc=t+timedelta(seconds=seconds),
                 timeframes={tf:S(closed_bars=[bar])})
    def test_boundary_closed(self):
        d=audit_snapshots([self.snap()])
        self.assertTrue(d["all_feature_bars_closed_at_decision"])
        self.assertIsNone(d["no_forward_looking_features"])
    def test_forming_bar(self):
        self.assertFalse(audit_snapshots([self.snap(299)])["all_feature_bars_closed_at_decision"])
    def test_nonfinite(self):
        self.assertFalse(audit_snapshots([self.snap(price=float("inf"))])["all_prices_positive_finite"])
    def test_unknown_anchor(self):
        self.assertIsNone(audit_snapshots([self.snap(tf="UNKNOWN_TF")])["all_feature_bars_closed_at_decision"])
    def test_empty(self):
        with self.assertRaises(ValueError): audit_snapshots([])
