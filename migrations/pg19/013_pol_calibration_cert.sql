-- Domain pol_: stratum calibration certificates, Mondrian Cluster-LTT metadata,
-- verifier invalidation, and e-CUSUM drift transitions (Green/Amber narrowing_only/Red fail-closed).
-- Append-only migration; published 001..012 remain immutable.

CREATE TABLE fs.pol_stratum_certificate (
    cert_id uuid NOT NULL DEFAULT uuidv7() PRIMARY KEY,
    modality ident NOT NULL CHECK (modality ~ '^[a-z0-9_-]+$'),
    criticality text NOT NULL CHECK (criticality IN ('critical_numeric', 'non_critical_text')),
    pol_version digest NOT NULL REFERENCES fs.pol_version(spec),
    gate_epoch bigint NOT NULL CHECK (gate_epoch >= 1),
    verifier_sha digest NOT NULL,
    model_sha digest NOT NULL,
    calibrator_kind text NOT NULL CHECK (calibrator_kind IN ('beta', 'ivap', 'none')),
    method text NOT NULL CHECK (
        method IN (
            'cluster_ltt_hb',
            'cluster_ltt_cp',
            'cluster_ltt_wsr',
            'cluster_crc',
            'fail_closed'
        )
    ),
    alpha numeric(10,6) NOT NULL CHECK (alpha > 0 AND alpha < 1),
    delta numeric(10,6) NOT NULL CHECK (delta > 0 AND delta < 1),
    bound numeric(10,6) NOT NULL DEFAULT 1.0 CHECK (bound > 0),
    threshold_lambda numeric(10,6) NOT NULL DEFAULT 1.0 CHECK (threshold_lambda >= 0 AND threshold_lambda <= 1),
    threshold_review numeric(10,6) NOT NULL DEFAULT 1.0 CHECK (threshold_review >= 0 AND threshold_review <= threshold_lambda),
    narrowing_lambda numeric(10,6) CHECK (
        narrowing_lambda IS NULL OR (narrowing_lambda >= threshold_lambda AND narrowing_lambda <= 1)
    ),
    marginal_risk_ucb numeric(10,6) NOT NULL CHECK (marginal_risk_ucb >= 0 AND marginal_risk_ucb <= bound),
    selected_risk_ucb numeric(10,6) NOT NULL CHECK (selected_risk_ucb >= 0 AND selected_risk_ucb <= bound),
    coverage numeric(10,6) NOT NULL CHECK (coverage >= 0 AND coverage <= 1),
    min_coverage numeric(10,6) NOT NULL DEFAULT 0.25 CHECK (min_coverage >= 0 AND min_coverage <= 1),
    family_count integer NOT NULL CHECK (family_count >= 0),
    min_family_count integer NOT NULL CHECK (min_family_count >= 1),
    krippendorff_alpha numeric(10,6) CHECK (
        krippendorff_alpha IS NULL OR (krippendorff_alpha >= -1 AND krippendorff_alpha <= 1)
    ),
    cohort_isolated boolean NOT NULL DEFAULT false,
    status text NOT NULL DEFAULT 'fail_closed' CHECK (status IN ('active', 'amber', 'fail_closed', 'revoked')),
    drift_stage text NOT NULL DEFAULT 'green' CHECK (drift_stage IN ('green', 'amber', 'red')),
    certificate jsonb NOT NULL CHECK (
        jsonb_typeof(certificate) = 'object'
        AND (certificate->>'v')::int = 1
        AND certificate->>'acceptance_rule' = 'strict_gt'
    ),
    created_by ident NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    revoked_at timestamptz,
    revocation_reason ident,
    CONSTRAINT pol_cert_fail_closed_size_chk CHECK (
        family_count >= min_family_count
        OR (threshold_lambda = 1.0 AND status IN ('fail_closed', 'revoked'))
    ),
    CONSTRAINT pol_cert_fail_closed_cohort_chk CHECK (
        (cohort_isolated AND (krippendorff_alpha IS NULL OR krippendorff_alpha >= 0.800))
        OR (threshold_lambda = 1.0 AND status IN ('fail_closed', 'revoked'))
    ),
    CONSTRAINT pol_cert_fail_closed_risk_chk CHECK (
        status <> 'active'
        OR (
            marginal_risk_ucb <= alpha
            AND selected_risk_ucb <= alpha
            AND coverage >= min_coverage
            AND cohort_isolated
            AND family_count >= min_family_count
        )
    ),
    CONSTRAINT pol_cert_red_drift_chk CHECK (
        drift_stage <> 'red'
        OR (threshold_lambda = 1.0 AND status IN ('fail_closed', 'revoked'))
    ),
    CONSTRAINT pol_cert_amber_narrowing_chk CHECK (
        drift_stage <> 'amber'
        OR (
            status IN ('amber', 'fail_closed', 'revoked')
            AND (narrowing_lambda IS NULL OR narrowing_lambda >= threshold_lambda)
        )
    ),
    CONSTRAINT pol_cert_revoked_chk CHECK (
        (status = 'revoked') = (revoked_at IS NOT NULL AND revocation_reason IS NOT NULL)
    )
) WITH (fillfactor = 90);

CREATE UNIQUE INDEX pol_stratum_cert_active_idx
    ON fs.pol_stratum_certificate (modality, criticality, pol_version, gate_epoch)
    WHERE status IN ('active', 'amber');
CREATE INDEX pol_stratum_cert_verifier_idx
    ON fs.pol_stratum_certificate (verifier_sha, status);
CREATE INDEX pol_stratum_cert_model_idx
    ON fs.pol_stratum_certificate (model_sha);

CREATE FUNCTION fs.invalidate_calibration_certificates(
    p_reason ident,
    p_actor ident DEFAULT 'drift_monitor',
    p_bump_epoch boolean DEFAULT false
) RETURNS integer
LANGUAGE plpgsql SET search_path = fs, pg_catalog, pg_temp AS $$
DECLARE
    v_count integer;
    v_epoch bigint;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    IF p_bump_epoch THEN
        UPDATE fs.lib_gate SET epoch = epoch + 1 WHERE singleton RETURNING epoch INTO v_epoch;
    ELSE
        SELECT epoch INTO STRICT v_epoch FROM fs.lib_gate WHERE singleton;
    END IF;
    UPDATE fs.pol_stratum_certificate
    SET status = 'revoked',
        drift_stage = 'red',
        threshold_lambda = 1.0,
        threshold_review = 1.0,
        narrowing_lambda = 1.0,
        revoked_at = clock_timestamp(),
        revocation_reason = p_reason
    WHERE status <> 'revoked';
    GET DIAGNOSTICS v_count = ROW_COUNT;
    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch)
    VALUES (p_actor, 'invalidate_cal_certs', p_reason, v_count::text, v_epoch);
    RETURN v_count;
END $$;

CREATE FUNCTION fs.invalidate_stale_verifier_certificates(
    p_active_verifier_sha digest,
    p_actor ident DEFAULT 'verifier_upgrade'
) RETURNS integer
LANGUAGE plpgsql SET search_path = fs, pg_catalog, pg_temp AS $$
DECLARE
    v_count integer;
    v_epoch bigint;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    SELECT epoch INTO STRICT v_epoch FROM fs.lib_gate WHERE singleton;
    UPDATE fs.pol_stratum_certificate
    SET status = 'revoked',
        drift_stage = 'red',
        threshold_lambda = 1.0,
        threshold_review = 1.0,
        narrowing_lambda = 1.0,
        revoked_at = clock_timestamp(),
        revocation_reason = 'verifier_changed'
    WHERE status IN ('active', 'amber')
      AND verifier_sha <> p_active_verifier_sha;
    GET DIAGNOSTICS v_count = ROW_COUNT;
    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch, proof)
    VALUES (p_actor, 'invalidate_verifier_certs', 'verifier_sha', v_count::text, v_epoch, p_active_verifier_sha);
    RETURN v_count;
END $$;

CREATE FUNCTION fs.apply_drift_stage(
    p_cert_id uuid,
    p_stage text,
    p_narrowing_lambda numeric DEFAULT NULL,
    p_actor ident DEFAULT 'drift_monitor'
) RETURNS void
LANGUAGE plpgsql SET search_path = fs, pg_catalog, pg_temp AS $$
DECLARE
    v_cert fs.pol_stratum_certificate;
    v_epoch bigint;
    v_new_narrow numeric(10,6);
BEGIN
    PERFORM fs.demand(p_stage IN ('green', 'amber', 'red'), 'bad drift stage');
    IF p_stage = 'red' THEN
        PERFORM fs.gate_lock_global_exclusive();
        SELECT * INTO STRICT v_cert FROM fs.pol_stratum_certificate WHERE cert_id = p_cert_id FOR UPDATE;
        UPDATE fs.lib_gate SET epoch = epoch + 1 WHERE singleton RETURNING epoch INTO v_epoch;
        UPDATE fs.pol_stratum_certificate
        SET status = CASE WHEN status = 'revoked' THEN 'revoked' ELSE 'fail_closed' END,
            drift_stage = 'red',
            threshold_lambda = 1.0,
            threshold_review = 1.0,
            narrowing_lambda = 1.0
        WHERE cert_id = p_cert_id;
        INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch)
        VALUES (p_actor, 'drift_red_halt', v_cert.modality || ':' || v_cert.criticality, 'fail_closed', v_epoch);
        RETURN;
    END IF;

    PERFORM fs.gate_lock_global_shared();
    SELECT epoch INTO STRICT v_epoch FROM fs.lib_gate WHERE singleton;
    SELECT * INTO STRICT v_cert FROM fs.pol_stratum_certificate WHERE cert_id = p_cert_id FOR UPDATE;
    PERFORM fs.demand(v_cert.status <> 'revoked' AND v_cert.drift_stage <> 'red', 'certificate requires recalibration');

    IF p_stage = 'amber' THEN
        PERFORM fs.demand(
            p_narrowing_lambda IS NULL OR (p_narrowing_lambda >= v_cert.threshold_lambda AND p_narrowing_lambda <= 1.0),
            'narrowing_only violation'
        );
        v_new_narrow := GREATEST(v_cert.threshold_lambda, COALESCE(p_narrowing_lambda, v_cert.threshold_lambda));
        UPDATE fs.pol_stratum_certificate
        SET status = 'amber',
            drift_stage = 'amber',
            narrowing_lambda = v_new_narrow
        WHERE cert_id = p_cert_id;
        INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch)
        VALUES (p_actor, 'drift_amber_narrow', v_cert.modality || ':' || v_cert.criticality, v_new_narrow::text, v_epoch);
        RETURN;
    END IF;

    -- Transitioning back to 'green' is only permitted when all fail-closed guarantees hold.
    IF v_cert.marginal_risk_ucb <= v_cert.alpha
       AND v_cert.selected_risk_ucb <= v_cert.alpha
       AND v_cert.coverage >= v_cert.min_coverage
       AND v_cert.cohort_isolated
       AND v_cert.family_count >= v_cert.min_family_count
       AND (v_cert.krippendorff_alpha IS NULL OR v_cert.krippendorff_alpha >= 0.800) THEN
        UPDATE fs.pol_stratum_certificate
        SET status = 'active',
            drift_stage = 'green',
            narrowing_lambda = NULL
        WHERE cert_id = p_cert_id;
    ELSE
        UPDATE fs.pol_stratum_certificate
        SET status = 'fail_closed',
            drift_stage = 'green',
            threshold_lambda = 1.0,
            threshold_review = 1.0,
            narrowing_lambda = 1.0
        WHERE cert_id = p_cert_id;
    END IF;
    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch)
    VALUES (p_actor, 'drift_green_reset', v_cert.modality || ':' || v_cert.criticality, 'ok', v_epoch);
END $$;

-- Least-privilege grants (coordinator only; ingress/binding have no write access).
GRANT SELECT, INSERT, UPDATE ON fs.pol_stratum_certificate TO fs_coordinator;
GRANT EXECUTE ON FUNCTION
    fs.invalidate_calibration_certificates(ident, ident, boolean),
    fs.invalidate_stale_verifier_certificates(digest, ident),
    fs.apply_drift_stage(uuid, text, numeric, ident)
TO fs_coordinator;
