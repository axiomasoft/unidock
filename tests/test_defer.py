import json
from pathlib import Path
import unittest

from ops.batch import schedule


class Deferred(unittest.TestCase):
    def test_primary_before_trial(self):
        rows = [dict(signature=s, bytes=b) for s,b in
                [("pdf",7),("ole",9),(None,None),("pdf",3),("pdf",3),("zip",2)]]
        self.assertEqual(schedule(rows), [1,2,5,3,4,0])

    def test_no_lost_acceptances(self):
        from tools.progress import baseline
        control, groups = baseline()
        data = json.loads(Path("reports/18/defer16.json").read_bytes())["modes"]["code"]
        self.assertEqual(set(control), {r["code"] for r in data})
        for row in data:
            code = row["code"]
            if groups[code][1] != "pdf":
                for k in ("accepted","complete","items"):
                    self.assertEqual(row[k],control[code][k])
        self.assertEqual(sum(r["accepted"] for r in data), 64)
