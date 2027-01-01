"""Dataset labels must never skip validation of individual training rows."""

from itertools import permutations
from unittest import TestCase

from tools.learning.cohort_guard import classify_dataset_admission, guard_reference_review


class LearningAdmissionTests(TestCase):
    def test_bad_rows_block_every_order_and_summary(self) -> None:
        silver = {"cohort": "development", "family_id": "a", "status": "silver"}
        for status, reason in (
            ("revoked", "disallowed_training_row_status:revoked"),
            ("pending", "unverified_training_row"),
            ("", "unverified_training_row"),
        ):
            invalid = {"cohort": "development", "family_id": "b", "status": status}
            for rows in permutations((silver, invalid)):
                for summary in ({}, {"silver_assisted": True}, {"visa_breakdown": {"model": 1}}):
                    with self.subTest(rows=rows, summary=summary), self.assertRaisesRegex(ValueError, reason):
                        classify_dataset_admission({"rows": rows, **summary})

    def test_pending_or_unknown_status_is_not_a_positive_decision(self) -> None:
        for status in ("pending", "draft", "unknown"):
            for evidence in ({"verifier_kind": "human"}, {"human_verified": True}, {"verifier_kind": "model"}):
                row = {"cohort": "development", "family_id": "a", "status": status, **evidence}
                with self.subTest(row=row), self.assertRaisesRegex(ValueError, "unverified_training_row"):
                    classify_dataset_admission({"rows": [row]})

    def test_synthetic_declaration_cannot_hide_real_or_unmarked_rows(self) -> None:
        for cohort in ("development", "train", "evaluation", "holdout"):
            row = {"cohort": cohort, "family_id": "a", "verifier_kind": "human"}
            with self.subTest(cohort=cohort), self.assertRaises(ValueError):
                classify_dataset_admission({"cohorts": ["synthetic"], "rows": [row]})
        with self.assertRaises(ValueError):
            classify_dataset_admission({"rows": [{"family_id": "a"}]})

    def test_synthetic_and_silver_summaries_do_not_skip_reference_sign_off(self) -> None:
        record = {"status": "gold_verified", "human_verified": True, "review_scope": "batch", "reviewer": "test"}
        for cohort in ("synthetic", "development"):
            row = {"family_id": "a", "cohort": cohort, **record}
            with self.subTest(cohort=cohort), self.assertRaisesRegex(ValueError, "individual_review_required"):
                classify_dataset_admission({"cohorts": [cohort], "rows": [row], "silver_assisted": True})

    def test_valid_tiers_are_order_independent(self) -> None:
        human = {"cohort": "development", "family_id": "a", "human_verified": True}
        dual = {"cohort": "development", "family_id": "b", "verifier_kind": "dual"}
        model = {"cohort": "development", "family_id": "c", "verifier_kind": "model"}
        for rows in permutations((human, dual, model)):
            self.assertEqual(classify_dataset_admission({"rows": rows}), "model-silver-shadow")
        for hint in ({"silver_assisted": True}, {"visa_breakdown": {"model": 1}}):
            self.assertEqual(classify_dataset_admission({"rows": [human, dual], **hint}), "model-silver-shadow")
        self.assertEqual(classify_dataset_admission({"rows": [human, dual]}), "reviewed-shadow")

    def test_synthetic_and_legacy_cohort_defaults(self) -> None:
        for rows in ([], [{"family_id": "s1"}], [{"cohort": "synthetic"}]):
            with self.subTest(rows=rows):
                admission = classify_dataset_admission({"cohorts": ["synthetic"], "rows": rows})
                self.assertEqual(admission, "synthetic-shadow")
        row = {"family": "a", "verifier_kind": "dual"}
        self.assertEqual(classify_dataset_admission({"cohorts": ["development"], "rows": [row]}), "reviewed-shadow")

    def test_external_sample_inventory_cannot_receive_trusted_admission(self) -> None:
        self.assertEqual(classify_dataset_admission({"samples_file": "samples.json"}), "synthetic-shadow")
        with self.assertRaises(ValueError):
            classify_dataset_admission({"cohorts": ["development"], "rows": []})

    def test_real_family_must_be_present_and_disjoint(self) -> None:
        human = {"cohort": "development", "human_verified": True}
        with self.assertRaisesRegex(ValueError, "missing_family_id"):
            classify_dataset_admission({"rows": [human]})
        with self.assertRaisesRegex(ValueError, "family_cohort_conflict"):
            classify_dataset_admission(
                {"rows": [dict(human, family_id="a"), {"family_id": "a", "cohort": "synthetic"}]}
            )
        with self.assertRaisesRegex(ValueError, "cohort_leak"):
            classify_dataset_admission({"rows": [dict(human, family_id="a", cohort="holdout")]})

    def test_authority_cannot_export_explicitly_unapproved_records(self) -> None:
        for status in ("pending", "revoked", "failed", "draft", 0):
            with self.subTest(status=status), self.assertRaises(ValueError):
                guard_reference_review({"status": status, "verifier_kind": "human"})

    def test_invalid_evidence_cannot_be_combined_with_positive_flags(self) -> None:
        for evidence in (
            {"human_verified": "false", "verifier_kind": "human"},
            {"human_verified": True, "verifier_kind": "unknown"},
            {"human_verified": True, "status": False},
        ):
            row = {"family_id": "a", "cohort": "development", **evidence}
            with self.subTest(evidence=evidence), self.assertRaisesRegex(ValueError, "unverified_training_row"):
                classify_dataset_admission({"rows": [row]})

    def test_synthetic_label_cannot_hide_model_evidence_among_human_rows(self) -> None:
        human = {"cohort": "development", "family_id": "a", "verifier_kind": "human"}
        for evidence in ({"verifier_kind": "model"}, {"status": "silver"}, {"human_verified": False}):
            row = {"family_id": "b", "cohort": "synthetic", **evidence}
            with self.subTest(evidence=evidence):
                self.assertEqual(classify_dataset_admission({"rows": [row, human]}), "model-silver-shadow")

    def test_invalid_summaries_do_not_silently_grant_human_tier(self) -> None:
        row = {"family_id": "a", "cohort": "development", "verifier_kind": "human"}
        for hint in ({"silver_assisted": "true"}, {"visa_breakdown": "model"}, {"visa_breakdown": {"model": -1}}):
            with self.subTest(hint=hint), self.assertRaises(ValueError):
                classify_dataset_admission({"rows": [row], **hint})

    def test_one_family_cannot_own_two_splits_in_the_same_cohort(self) -> None:
        row = {"family_id": "a", "cohort": "development", "human_verified": True}
        for train in (row, dict(row, split="train")):
            for rows in permutations((train, dict(row, split="validation"))):
                with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "family_split_conflict"):
                    classify_dataset_admission({"rows": rows})
        for split in ("holdout", "evaluation", "unknown", ""):
            with self.subTest(split=split), self.assertRaisesRegex(ValueError, "invalid_training_split"):
                classify_dataset_admission({"rows": [dict(row, split=split)]})

    def test_family_aliases_must_agree(self) -> None:
        row = {"family_id": "a", "family": "b", "cohort": "development", "human_verified": True}
        with self.assertRaisesRegex(ValueError, "family_alias_conflict"):
            classify_dataset_admission({"rows": [row]})
        self.assertEqual(classify_dataset_admission({"rows": [dict(row, family="a")]}), "human-gold-reviewed")
