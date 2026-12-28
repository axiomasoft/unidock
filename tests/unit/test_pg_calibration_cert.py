"""PG 19 integration tests for migration 013 `fs.pol_stratum_certificate`."""

from __future__ import annotations

import json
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
class PgCalibrationCertTests(unittest.TestCase):
    def test_pol_stratum_certificate_constraints_drift_and_invalidation(self) -> None:
        socket = Path(os.environ["FS_SOCKET"])
        self.assertTrue(isolated(socket))

        db_name = "cal_cert_test"
        _sql(socket, f"CREATE DATABASE {db_name} TEMPLATE fs_seed;", db="postgres")
        try:
            cert_json = json.dumps({"v": 1, "acceptance_rule": "strict_gt"})
            # Seed pol_version and lib_gate singleton row
            _sql(
                socket,
                """
                INSERT INTO fs.pol_version(spec, config_sha, manifest, activated_by)
                VALUES (decode(repeat('aa', 32), 'hex'), decode(repeat('bb', 32), 'hex'), '{}'::jsonb, 'test')
                ON CONFLICT DO NOTHING;
                INSERT INTO fs.lib_gate(singleton, space, epoch, ready, watermark, policy_sha)
                VALUES (true, uuidv7(), 1, true, 'w0', decode(repeat('aa', 32), 'hex'))
                ON CONFLICT (singleton) DO UPDATE SET policy_sha = EXCLUDED.policy_sha;
            """,
                db=db_name,
            )

            # 1. Fail-closed CHECK rejects active certificate when family_count < min_family_count.
            _sql(
                socket,
                f"""
                INSERT INTO fs.pol_stratum_certificate(
                    modality, criticality, pol_version, gate_epoch, verifier_sha, model_sha,
                    calibrator_kind, method, alpha, delta, threshold_lambda, threshold_review,
                    marginal_risk_ucb, selected_risk_ucb, coverage, family_count, min_family_count,
                    cohort_isolated, status, drift_stage, certificate, created_by
                ) VALUES (
                    'pdf_scan', 'critical_numeric', decode(repeat('aa', 32), 'hex'), 1,
                    decode(repeat('11', 32), 'hex'), decode(repeat('22', 32), 'hex'),
                    'beta', 'cluster_ltt_hb', 0.02, 0.05, 0.80, 0.80,
                    0.01, 0.01, 0.50, 60, 149, true, 'active', 'green', '{cert_json}'::jsonb, 'test'
                );
            """,  # noqa: S608  # test SQL with hardcoded test values
                db=db_name,
                expect_error="pol_cert_fail_closed_risk_chk",
            )
            # Also verify pol_cert_fail_closed_size_chk directly with status='fail_closed' and lambda < 1.0.
            _sql(
                socket,
                f"""
                INSERT INTO fs.pol_stratum_certificate(
                    modality, criticality, pol_version, gate_epoch, verifier_sha, model_sha,
                    calibrator_kind, method, alpha, delta, threshold_lambda, threshold_review,
                    marginal_risk_ucb, selected_risk_ucb, coverage, family_count, min_family_count,
                    cohort_isolated, status, drift_stage, certificate, created_by
                ) VALUES (
                    'pdf_scan', 'critical_numeric', decode(repeat('aa', 32), 'hex'), 1,
                    decode(repeat('11', 32), 'hex'), decode(repeat('22', 32), 'hex'),
                    'beta', 'cluster_ltt_hb', 0.02, 0.05, 0.80, 0.80,
                    0.01, 0.01, 0.50, 60, 149, true, 'fail_closed', 'green', '{cert_json}'::jsonb, 'test'
                );
            """,  # noqa: S608  # test SQL with hardcoded test values
                db=db_name,
                expect_error="pol_cert_fail_closed_size_chk",
            )

            # 2. Fail-closed CHECK rejects Krippendorff < 0.800 on active certificate.
            _sql(
                socket,
                f"""
                INSERT INTO fs.pol_stratum_certificate(
                    modality, criticality, pol_version, gate_epoch, verifier_sha, model_sha,
                    calibrator_kind, method, alpha, delta, threshold_lambda, threshold_review,
                    marginal_risk_ucb, selected_risk_ucb, coverage, family_count, min_family_count,
                    krippendorff_alpha, cohort_isolated, status, drift_stage, certificate, created_by
                ) VALUES (
                    'pdf_scan', 'critical_numeric', decode(repeat('aa', 32), 'hex'), 1,
                    decode(repeat('11', 32), 'hex'), decode(repeat('22', 32), 'hex'),
                    'beta', 'cluster_ltt_hb', 0.02, 0.05, 0.80, 0.80,
                    0.01, 0.01, 0.50, 160, 149, 0.72, true, 'active', 'green', '{cert_json}'::jsonb, 'test'
                );
            """,  # noqa: S608  # test SQL with hardcoded test values
                db=db_name,
                expect_error="pol_cert_fail_closed_cohort_chk",
            )

            # 3. Valid active certificate inserted as fs_coordinator.
            cert_id = (
                _sql(
                    socket,
                    f"""
                SET ROLE fs_coordinator;
                INSERT INTO fs.pol_stratum_certificate(
                    modality, criticality, pol_version, gate_epoch, verifier_sha, model_sha,
                    calibrator_kind, method, alpha, delta, threshold_lambda, threshold_review,
                    marginal_risk_ucb, selected_risk_ucb, coverage, family_count, min_family_count,
                    krippendorff_alpha, cohort_isolated, status, drift_stage, certificate, created_by
                ) VALUES (
                    'pdf_scan', 'critical_numeric', decode(repeat('aa', 32), 'hex'), 1,
                    decode(repeat('11', 32), 'hex'), decode(repeat('22', 32), 'hex'),
                    'beta', 'cluster_ltt_hb', 0.02, 0.05, 0.80, 0.70,
                    0.015, 0.018, 0.60, 160, 149, 0.89, true, 'active', 'green', '{cert_json}'::jsonb, 'coord'
                ) RETURNING cert_id;
            """,  # noqa: S608  # test SQL with hardcoded test values
                    db=db_name,
                )
                .splitlines()[0]
                .strip()
            )
            self.assertTrue(cert_id)

            # 4. Amber drift rejects loosening (narrowing_lambda < threshold_lambda) and accepts tightening.
            _sql(
                socket,
                f"SET ROLE fs_coordinator; SELECT fs.apply_drift_stage('{cert_id}'::uuid, 'amber', 0.50);",
                db=db_name,
                expect_error="narrowing_only violation",
            )
            _sql(
                socket,
                f"SET ROLE fs_coordinator; SELECT fs.apply_drift_stage('{cert_id}'::uuid, 'amber', 0.91);",
                db=db_name,
            )
            row = _sql(
                socket,
                f"SELECT status || ':' || drift_stage || ':' || narrowing_lambda FROM fs.pol_stratum_certificate WHERE cert_id='{cert_id}'::uuid;",  # noqa: S608
                db=db_name,
            )
            self.assertEqual(row, "amber:amber:0.910000")

            # 5. Stale verifier invalidation revokes active/amber certificate.
            revoked_cnt = _sql(
                socket,
                "SET ROLE fs_coordinator; SELECT fs.invalidate_stale_verifier_certificates(decode(repeat('ff', 32), 'hex'));",
                db=db_name,
            )
            self.assertEqual(revoked_cnt, "1")
            st = _sql(
                socket,
                f"SELECT status || ':' || threshold_lambda || ':' || revocation_reason FROM fs.pol_stratum_certificate WHERE cert_id='{cert_id}'::uuid;",  # noqa: S608
                db=db_name,
            )
            self.assertEqual(st, "revoked:1.000000:verifier_changed")

            # 6. Insert another active certificate and test Red drift -> fail-closed + lib_gate.epoch++.
            ep_before = int(_sql(socket, "SELECT epoch FROM fs.lib_gate WHERE singleton;", db=db_name))
            cert_id2 = (
                _sql(
                    socket,
                    f"""
                SET ROLE fs_coordinator;
                INSERT INTO fs.pol_stratum_certificate(
                    modality, criticality, pol_version, gate_epoch, verifier_sha, model_sha,
                    calibrator_kind, method, alpha, delta, threshold_lambda, threshold_review,
                    marginal_risk_ucb, selected_risk_ucb, coverage, family_count, min_family_count,
                    krippendorff_alpha, cohort_isolated, status, drift_stage, certificate, created_by
                ) VALUES (
                    'pdf_scan', 'non_critical_text', decode(repeat('aa', 32), 'hex'), {ep_before},
                    decode(repeat('ff', 32), 'hex'), decode(repeat('22', 32), 'hex'),
                    'ivap', 'cluster_ltt_wsr', 0.05, 0.05, 0.75, 0.65,
                    0.02, 0.03, 0.70, 520, 149, 0.90, true, 'active', 'green', '{cert_json}'::jsonb, 'coord'
                ) RETURNING cert_id;
            """,  # noqa: S608  # test SQL with hardcoded test values
                    db=db_name,
                )
                .splitlines()[0]
                .strip()
            )
            _sql(
                socket, f"SET ROLE fs_coordinator; SELECT fs.apply_drift_stage('{cert_id2}'::uuid, 'red');", db=db_name
            )
            ep_after = int(_sql(socket, "SELECT epoch FROM fs.lib_gate WHERE singleton;", db=db_name))
            self.assertEqual(ep_after, ep_before + 1)
            row2 = _sql(
                socket,
                f"SELECT status || ':' || drift_stage || ':' || threshold_lambda FROM fs.pol_stratum_certificate WHERE cert_id='{cert_id2}'::uuid;",  # noqa: S608
                db=db_name,
            )
            self.assertEqual(row2, "fail_closed:red:1.000000")

            # 7. fs_binding must NOT have SELECT/INSERT privilege on pol_stratum_certificate.
            _sql(
                socket,
                "SET ROLE fs_binding; SELECT count(*) FROM fs.pol_stratum_certificate;",
                db=db_name,
                expect_error="permission denied",
            )
        finally:
            _sql(socket, f"DROP DATABASE IF EXISTS {db_name};", db="postgres")


if __name__ == "__main__":
    unittest.main()
