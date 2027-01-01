"""A personal sign-off and every edit must refer to the displayed snapshot."""

import hashlib
import json
import shutil
import subprocess
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

from adapters.host.review import SnapshotArchiveReviewStore, create_review_server
from adapters.host.review.ui_html import render_review_ui_html
from ops.scratch import Scratch
from tests.unit.test_review_api import _sample_snap
from tests.unit.test_review_security import _raw_http
from tools.eval.snapshots import save_snapshot, verify_sha256sums

_PATH = "/v1/review/documents/DOC-1"
_GOLD = {"status": "gold_verified", "reviewer": "expert", "review_scope": "individual"}
_EDIT = {"reviewer": "editor", "edits": [{"page": 1, "block_id": "p1:b1", "field": "text", "value": "Changed"}]}


class ReviewRevisionTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(Scratch()))
        self.store = SnapshotArchiveReviewStore(root / "snapshots", root / "originals")
        self.original = self.store.unpacked_dir / "DOC-1.txt"
        self.original.parent.mkdir()
        self.original.write_bytes(b"fixture")
        snap = dict(_sample_snap(), source_sha=hashlib.sha256(self.original.read_bytes()).hexdigest())
        self.path = save_snapshot(self.store.snapshots_dir, snap, compressed=True, update_manifest=True)
        srv = create_review_server(self.store, host="127.0.0.1", port=0)
        assert isinstance(srv, ThreadingHTTPServer)
        self.port = srv.server_port
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(th.join, 5)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

    def get_tag(self) -> str:
        code, headers, _ = _raw_http(self.port, "GET", _PATH, {})
        self.assertEqual(code, 200)
        return headers.get("etag", "")

    def post(self, action: str, body: dict, tag: str | None = None) -> int:
        headers = {"Content-Type": "application/json"}
        if tag is not None:
            headers["If-Match"] = tag
        code, _, _ = _raw_http(self.port, "POST", f"{_PATH}/{action}", headers, json.dumps(body).encode())
        return code

    def test_replaced_source_cannot_be_viewed_or_confirmed(self) -> None:
        tag = self.get_tag()
        self.assertEqual(self.store.read_original("DOC-1")[0], b"fixture")
        before = self.path.read_bytes()
        self.original.write_bytes(b"changed")
        for path in ("", "/original", "/pages/1/render", "/hidden-rows?part=sheet1&row_start=0&row_end=1"):
            with self.subTest(path=path):
                code, _, data = _raw_http(self.port, "GET", _PATH + path, {})
                self.assertEqual(code, 412)
                self.assertEqual(json.loads(data)["error"], "review_source_changed")
        self.assertEqual(self.post("status", _GOLD, tag), 412)
        self.original.unlink()
        self.assertEqual(self.post("status", _GOLD, tag), 404)
        self.assertEqual(self.path.read_bytes(), before)

    def test_second_tab_cannot_confirm_or_overwrite_a_new_edit(self) -> None:
        first_tab = self.get_tag()
        self.assertEqual(self.post("amendments", _EDIT, self.get_tag()), 200)
        changed = self.path.read_bytes()
        self.assertEqual(self.post("status", _GOLD, first_tab), 412)
        self.assertEqual(self.post("amendments", _EDIT, first_tab), 412)
        self.assertEqual(self.path.read_bytes(), changed)
        self.assertEqual(self.store.list_documents()["approved"], 0)
        current = self.get_tag()
        self.assertNotEqual(first_tab, current)
        self.assertEqual(self.post("status", _GOLD, current), 200)
        self.assertEqual(self.post("amendments", _EDIT, current), 412)
        self.assertEqual(self.store.list_documents()["approved"], 1)
        self.assertEqual(verify_sha256sums(self.store.snapshots_dir, recursive=True), 1)

    def test_edits_and_personal_signoff_require_exact_revision(self) -> None:
        tag = self.get_tag()
        for action, body in (("status", _GOLD), ("amendments", _EDIT)):
            self.assertEqual(self.post(action, body), 428)
            for stale in ("*", "", "W/" + tag, tag + ", " + tag):
                self.assertEqual(self.post(action, body, stale), 412)
        self.assertRegex(tag, r'^"[0-9a-f]{64}"$')
        self.assertEqual(self.post("status", {"reviewer": "bob", "status": "disputed"}), 200)
        self.assertEqual(self.post("status", _GOLD, tag), 412)
        self.assertEqual(self.post("status", {"reviewer": "bob", "status": "silver"}), 200)

    def test_only_one_writer_can_commit_the_same_revision(self) -> None:
        tag = self.get_tag()
        with ThreadPoolExecutor(max_workers=2) as pool:
            writes = [pool.submit(self.post, "status", _GOLD, tag), pool.submit(self.post, "amendments", _EDIT, tag)]
            self.assertEqual(sorted(f.result() for f in writes), [200, 412])


class ReviewEditorTests(unittest.TestCase):
    def test_unsaved_edits_block_status_change_in_the_actual_web_handler(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        script = render_review_ui_html().split("<script>", 1)[1].split("</script>", 1)[0]
        harness = """
const assert = require('node:assert/strict');
const elements = new Map();
const document = {querySelector:()=>null, getElementById(id) {
  if(!elements.has(id)) elements.set(id,{value:'expert'});
  return elements.get(id);
}};
"""
        checks = """
(async()=>{
  const requests = [];
  api = async(url, opts)=>{ requests.push(opts); return {}; };
  openDoc = async()=>{ state.cur.revision = '"updated"'; };
  state.cur = {doc_id:'DOC-1', revision:'"test"'};
  recordEdit({page:1, block_id:'b', field:'cell_text', row:0, col:0, value:'changed'});
  await $('btnApprove').onclick();
  await $('btnDispute').onclick();
  assert.equal(requests.length,0);
  assert.equal(state.edits.length,1);
  await $('btnSave').onclick();
  assert.equal(requests.length,1);
  assert.equal(requests[0].headers['If-Match'],'"test"');
  await $('btnApprove').onclick();
  assert.equal(requests[1].headers['If-Match'],'"updated"');
})().catch(err=>{console.error(err); process.exitCode=1;});
"""
        code = harness + script.rsplit("loadList();", 1)[0] + checks
        proc = subprocess.run([node, "-"], text=True, input=code, capture_output=True, timeout=10)  # noqa: S603
        self.assertEqual(proc.returncode, 0, proc.stderr)
