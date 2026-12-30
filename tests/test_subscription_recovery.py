"""Check scheduled source backoff without contacting publishers."""
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

from collector.scheduler import _defer_rejected_feed


class SubscriptionBackoff(unittest.TestCase):
    def delay(self, source, reasons, interval=1800):
        last = datetime(2026, 12, 30, tzinfo=UTC)
        cur = MagicMock(rowcount=1)
        # In newest-first order. Non-index failures and successful runs yield NULL.
        cur.fetchall.return_value = [
            {"finished_at": last - timedelta(hours=i), "reason": reason}
            for i, reason in enumerate(reasons)
        ]
        if not _defer_rejected_feed(cur, source, interval):
            self.assertLessEqual(cur.execute.call_count, 1)
            return None
        self.assertEqual(cur.execute.call_count, 2)
        due, key, cutoff = cur.execute.call_args.args[1]
        self.assertEqual((key, cutoff), (source, due))
        return due - last

    def test_dawn_gateway_outage_needs_three_consecutive_failures(self):
        errors = ["scraper_http_504", "http_504", "scraper_http_504"]
        self.assertEqual(self.delay("dawn", errors), timedelta(hours=1))
        self.assertIsNone(self.delay("dawn", errors[:2]))
        self.assertIsNone(self.delay("dawn", [None, *errors[:2]]))
        self.assertIsNone(self.delay("other", errors))

    def test_repeated_refusals_extend_only_indian_express(self):
        refused = ["http_403"] * 6
        self.assertEqual(self.delay("indianexpress", refused), timedelta(hours=6))
        self.assertEqual(self.delay("indianexpress", refused[:5]), timedelta(hours=2))
        self.assertEqual(self.delay("indianexpress", [*refused[:3], None, *refused[:2]]),
                         timedelta(hours=2))
        self.assertIsNone(self.delay("indianexpress", [None, *refused[:5]]))
        self.assertEqual(self.delay("other", refused[:3]), timedelta(hours=2))
        self.assertEqual(self.delay("indianexpress", ["http_404"] * 6), timedelta(hours=2))
        self.assertIsNone(self.delay("indianexpress", refused, interval=21600))
