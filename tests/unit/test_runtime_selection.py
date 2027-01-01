"""Automatic model selection must respect promotion even across legacy and partial writes."""

from unittest import TestCase

from adapters.ocr.engines.model_loader import ModelLoadError, _select_catalog_keys

BASE = "b" * 64
TUNED = "a" * 64


def _entry(version):
    return {"engine": "cal", "task": "calibrate", "version": version}


def _selected(rollout, catalog=None):
    state = {"catalog": catalog or {"calibration-tuned": _entry(TUNED)}}
    if rollout is not None:
        state["rollouts"] = {"calibration": rollout} if rollout else {}
    return _select_catalog_keys(state, None, resolve_rollout_active=True)


class RuntimeSelectionTests(TestCase):
    def test_interrupted_registration_never_selects_tuned_or_shadow(self):
        for rollout in (None, {}, {"active_sha": TUNED}):
            for key in ("calibration-tuned", "calibration-shadow"):
                with self.subTest(key=key, rollout=rollout):
                    self.assertEqual(_selected(rollout, {key: _entry(TUNED)}), ())

    def test_legacy_first_shadow_and_unpromoted_aliases_stay_inactive(self):
        for stage in ("shadow", "canary_5", "canary_20", "rolled_back", "unknown", None):
            with self.subTest(stage=stage):
                rollout = dict(stage=stage, active_sha=TUNED, candidate_sha=TUNED, stable_sha=TUNED)
                self.assertEqual(_selected(rollout), ())

    def test_rollout_must_bind_the_right_version_and_group(self):
        catalog = {"calibration-stable": _entry(BASE), "calibration-tuned": _entry(TUNED)}
        shadow = dict(stage="shadow", active_sha=BASE, stable_sha=BASE, candidate_sha=TUNED)
        self.assertEqual(_selected(shadow, catalog), ("calibration-stable",))
        self.assertEqual(_selected(dict(shadow, stage="promoted", active_sha=TUNED), catalog), ("calibration-tuned",))
        self.assertEqual(_selected(dict(shadow, active_sha=TUNED), catalog), ())
        self.assertEqual(_selected(dict(shadow, stage="promoted"), catalog), ())
        with self.assertRaises(ModelLoadError):
            _selected(shadow)

    def test_static_models_remain_selectable_without_rollout(self):
        self.assertEqual(_selected(None, {"preinstalled": _entry(BASE)}), ("preinstalled",))
