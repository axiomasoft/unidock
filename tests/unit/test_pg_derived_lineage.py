"""PG 19 integration & adversarial tests for migration 014 `fs.pol_derived_lineage`."""

from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path

from tests.cluster import isolated


def _sql(socket: Path, statement: str, *, db: str = "fs", expect_error: str | None = None) -> str:
    psql_bin = shutil.which("psql")
    if psql_bin is None:
        raise FileNotFoundError("psql executable not found on PATH")
    res = subprocess.run(  # noqa: S603
        [psql_bin, "-XAtq", "-v", "ON_ERROR_STOP=1", "-h", str(socket), "-U", "postgres", "-d", db, "-f", "-"],
        input=statement,
        text=True,
        capture_output=True,
    )
    if expect_error is None:
        if res.returncode != 0:
            raise AssertionError(f"SQL failed: {res.stderr}")
    else:
        if res.returncode == 0 or expect_error not in res.stderr:
            raise AssertionError(f"Expected error {expect_error!r}, got rc={res.returncode}: {res.stderr}")
    return res.stdout.strip()


@unittest.skipUnless(os.environ.get("FS_SOCKET"), "requires isolated PG19 cluster (run via tests/cluster.sh)")
class PgDerivedLineageTests(unittest.TestCase):
    def test_force_rls_scope_transitive_revocation_and_epoch_cascade(self) -> None:
        socket = Path(os.environ["FS_SOCKET"])
        self.assertTrue(isolated(socket))

        db_name = "derived_lineage_test"
        _sql(socket, f"CREATE DATABASE {db_name} TEMPLATE fs_seed;", db="postgres")
        try:
            _sql(
                socket,
                """
                INSERT INTO fs.pol_version(spec, config_sha, manifest, activated_by)
                VALUES
                    (decode(repeat('aa', 32), 'hex'), decode(repeat('bb', 32), 'hex'), '{}'::jsonb, 'test'),
                    (decode(repeat('cc', 32), 'hex'), decode(repeat('dd', 32), 'hex'), '{}'::jsonb, 'test')
                ON CONFLICT DO NOTHING;
                INSERT INTO fs.lib_gate(singleton, space, epoch, ready, watermark, policy_sha)
                VALUES (true, uuidv7(), 1, true, 'w0', decode(repeat('aa', 32), 'hex'))
                ON CONFLICT (singleton) DO UPDATE SET ready = true, epoch = 1, policy_sha = EXCLUDED.policy_sha;
                INSERT INTO fs.lib_blob(sha, bytes)
                VALUES
                    (decode(repeat('11', 32), 'hex'), 100),
                    (decode(repeat('22', 32), 'hex'), 100),
                    (decode(repeat('33', 32), 'hex'), 100)
                ON CONFLICT DO NOTHING;
                INSERT INTO fs.lib_document(doc) VALUES ('doc_lsr'), ('doc_tz'), ('doc_other') ON CONFLICT DO NOTHING;
                INSERT INTO fs.lib_revision(rev, doc, version_no, depth, acl, sha, availability, retain_to)
                VALUES
                    ('rev_lsr', 'doc_lsr', 1, 0, 'open', decode(repeat('11', 32), 'hex'), 'held', clock_timestamp() + interval '1 day'),
                    ('rev_tz', 'doc_tz', 1, 0, 'open', decode(repeat('22', 32), 'hex'), 'held', clock_timestamp() + interval '1 day'),
                    ('rev_other', 'doc_other', 1, 0, 'open', decode(repeat('33', 32), 'hex'), 'held', clock_timestamp() + interval '1 day')
                ON CONFLICT DO NOTHING;
            """,
                db=db_name,
            )

            # 1. coverage_balanced = false MUST be rejected by CHECK constraint.
            _sql(
                socket,
                """
                SET ROLE fs_coordinator;
                INSERT INTO fs.pol_derived_artifact(
                    tenant, module_family, module_version, task_id, gate_epoch,
                    dag_merkle_sha256, coverage_balanced, payload
                ) VALUES (
                    'tenant_a', 'mod_a', '2', 't1', 1,
                    decode(repeat('aa', 32), 'hex'), false, '{}'::jsonb
                );
            """,
                db=db_name,
                expect_error="pol_derived_artifact_coverage_balanced_check",
            )

            # 2. Insert base artifacts for rev_lsr and rev_tz + composite summary LSR<->TZ under tenant_a.
            ids = _sql(
                socket,
                """
                BEGIN;
                SET LOCAL ROLE fs_coordinator;
                SET LOCAL app.tenant_id = 'tenant_a';
                SET LOCAL app.allowed_revs = 'rev_lsr,rev_tz';
                SET LOCAL app.require_rev_scope = 'on';
                INSERT INTO fs.pol_derived_artifact(
                    tenant, module_family, module_version, task_id, gate_epoch,
                    dag_merkle_sha256, coverage_balanced, payload
                ) VALUES (
                    'tenant_a', 'mod_lsr', '2', 'task_1', 1,
                    decode(repeat('10', 32), 'hex'), true, '{"kind":"lsr"}'::jsonb
                ) RETURNING 'LSR:' || artifact_id;
                INSERT INTO fs.pol_derived_artifact(
                    tenant, module_family, module_version, task_id, gate_epoch,
                    dag_merkle_sha256, coverage_balanced, payload
                ) VALUES (
                    'tenant_a', 'mod_tz', '2', 'task_1', 1,
                    decode(repeat('20', 32), 'hex'), true, '{"kind":"tz"}'::jsonb
                ) RETURNING 'TZ:' || artifact_id;
                INSERT INTO fs.pol_derived_artifact(
                    tenant, module_family, module_version, task_id, gate_epoch,
                    dag_merkle_sha256, coverage_balanced, payload
                ) VALUES (
                    'tenant_a', 'reconcile', '2', 'task_1', 1,
                    decode(repeat('30', 32), 'hex'), true, '{"kind":"summary"}'::jsonb
                ) RETURNING 'SUM:' || artifact_id;
                COMMIT;
            """,
                db=db_name,
            )
            parsed = dict(line.split(":", 1) for line in ids.splitlines() if ":" in line)
            art_lsr, art_tz, art_sum = parsed["LSR"], parsed["TZ"], parsed["SUM"]

            _sql(
                socket,
                f"""
                BEGIN;
                SET LOCAL ROLE fs_coordinator;
                SET LOCAL app.tenant_id = 'tenant_a';
                SET LOCAL app.allowed_revs = 'rev_lsr,rev_tz';
                SET LOCAL app.require_rev_scope = 'on';
                INSERT INTO fs.pol_derived_lineage(artifact_id, tenant, source_rev, prov_role, source_address, recorded_epoch)
                VALUES
                    ('{art_lsr}'::uuid, 'tenant_a', 'rev_lsr', 'primary_value', '{{"part":"p1","ref":"r1"}}'::jsonb, 1),
                    ('{art_tz}'::uuid, 'tenant_a', 'rev_tz', 'primary_value', '{{"part":"p1","ref":"r2"}}'::jsonb, 1);
                INSERT INTO fs.pol_derived_lineage(artifact_id, tenant, parent_artifact_id, prov_role, source_address, recorded_epoch)
                VALUES
                    ('{art_sum}'::uuid, 'tenant_a', '{art_lsr}'::uuid, 'reconciliation_input', '{{}}'::jsonb, 1),
                    ('{art_sum}'::uuid, 'tenant_a', '{art_tz}'::uuid, 'reconciliation_input', '{{}}'::jsonb, 1);
                COMMIT;
            """,  # noqa: S608  # test SQL with locally returned uuids
                db=db_name,
            )

            # 3. Adversarial tenant spoofing: tenant_b MUST see 0 rows and MUST fail INSERT as tenant_a.
            seen_b = _sql(
                socket,
                """
                BEGIN;
                SET LOCAL ROLE fs_coordinator;
                SET LOCAL app.tenant_id = 'tenant_b';
                SET LOCAL app.allowed_revs = 'rev_lsr,rev_tz';
                SET LOCAL app.require_rev_scope = 'on';
                SELECT count(*) FROM fs.v_valid_artifacts;
                COMMIT;
            """,
                db=db_name,
            )
            self.assertEqual(seen_b, "0")

            _sql(
                socket,
                """
                BEGIN;
                SET LOCAL ROLE fs_coordinator;
                SET LOCAL app.tenant_id = 'tenant_b';
                SET LOCAL app.require_rev_scope = 'on';
                INSERT INTO fs.pol_derived_artifact(
                    tenant, module_family, module_version, task_id, gate_epoch,
                    dag_merkle_sha256, coverage_balanced, payload
                ) VALUES (
                    'tenant_a', 'spoof', '2', 't_spoof', 1,
                    decode(repeat('ff', 32), 'hex'), true, '{}'::jsonb
                );
                COMMIT;
            """,
                db=db_name,
                expect_error="row-level security policy",
            )

            # 4. Narrow allowed_revs = 'rev_lsr' MUST hide art_tz AND composite art_sum (contains rev_tz ancestor).
            seen_narrow = _sql(
                socket,
                """
                BEGIN;
                SET LOCAL ROLE fs_coordinator;
                SET LOCAL app.tenant_id = 'tenant_a';
                SET LOCAL app.allowed_revs = 'rev_lsr';
                SET LOCAL app.require_rev_scope = 'on';
                SELECT count(*) FROM fs.v_valid_artifacts;
                COMMIT;
            """,
                db=db_name,
            )
            self.assertEqual(seen_narrow, "1")

            # 5. Full scope sees all 3 before revocation.
            seen_all = _sql(
                socket,
                """
                BEGIN;
                SET LOCAL ROLE fs_coordinator;
                SET LOCAL app.tenant_id = 'tenant_a';
                SET LOCAL app.allowed_revs = 'rev_lsr,rev_tz';
                SET LOCAL app.require_rev_scope = 'on';
                SELECT count(*) FROM fs.v_valid_artifacts;
                COMMIT;
            """,
                db=db_name,
            )
            self.assertEqual(seen_all, "3")

            # 6. Revoking rev_tz cascades prov:wasInvalidatedBy to art_tz AND composite art_sum immediately.
            _sql(
                socket,
                """
                BEGIN;
                SET LOCAL ROLE fs_coordinator;
                SET LOCAL search_path = fs, pg_catalog, pg_temp;
                SELECT fs.revoke_path(1, 'rev_tz', 'operator', 'w_rev_tz', decode(repeat('99', 32), 'hex'));
                COMMIT;
            """,
                db=db_name,
            )
            valid_after_rev = _sql(
                socket,
                """
                BEGIN;
                SET LOCAL ROLE fs_coordinator;
                SET LOCAL app.tenant_id = 'tenant_a';
                SET LOCAL app.allowed_revs = 'rev_lsr,rev_tz';
                SET LOCAL app.require_rev_scope = 'on';
                SELECT count(*) FROM fs.v_valid_artifacts;
                COMMIT;
            """,
                db=db_name,
            )
            self.assertEqual(valid_after_rev, "0")
            inv_sum = _sql(
                socket,
                f"""
                SELECT invalidated_by_epoch || ':' || invalidation_reason
                FROM fs.pol_derived_artifact WHERE artifact_id = '{art_sum}'::uuid;
            """,  # noqa: S608  # test SQL with locally returned uuid
                db=db_name,
            )
            self.assertEqual(inv_sum, "2:rev_revoked")

            # 7. TRUNCATE/DELETE denied to fs_coordinator; SELECT denied to fs_binding.
            _sql(
                socket,
                "SET ROLE fs_coordinator; TRUNCATE fs.pol_derived_lineage;",
                db=db_name,
                expect_error="permission denied",
            )
            _sql(
                socket,
                "SET ROLE fs_coordinator; DELETE FROM fs.pol_derived_artifact;",
                db=db_name,
                expect_error="permission denied",
            )
            _sql(
                socket,
                "SET ROLE fs_binding; SELECT count(*) FROM fs.pol_derived_artifact;",
                db=db_name,
                expect_error="permission denied",
            )
        finally:
            _sql(socket, f"DROP DATABASE IF EXISTS {db_name};", db="postgres")


if __name__ == "__main__":
    unittest.main()
