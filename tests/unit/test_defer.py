import unittest

from ops.batch import schedule


class Deferred(unittest.TestCase):
    def test_primary_before_trial(self):
        rows = [
            dict(signature=s, bytes=b)
            for s, b in [("pdf", 7), ("ole", 9), (None, None), ("pdf", 3), ("pdf", 3), ("zip", 2)]
        ]
        self.assertEqual(schedule(rows), [1, 2, 5, 3, 4, 0])

    def test_schedule_preserves_non_pdf_order_and_defers_pdfs(self):
        rows = [
            dict(signature="pdf", bytes=100),
            dict(signature="zip", bytes=50),
            dict(signature="pdf", bytes=20),
            dict(signature="ole", bytes=10),
            dict(signature=None, bytes=5),
            dict(signature="pdf", bytes=20),
        ]
        order = schedule(rows)
        self.assertEqual(order, [1, 3, 4, 2, 5, 0])
        self.assertEqual(len(order), len(rows))
        self.assertEqual(set(order), set(range(len(rows))))
