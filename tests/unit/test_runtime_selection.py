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

    def test_profile_tracks_verified_versions_and_artifacts_but_not_paths(self):
        from pathlib import Path

        from adapters.ocr.engines.model_loader import VerifiedModelBundle
        from adapters.ocr.service.model_runtime import model_fingerprint, ocr_method, pinned_models

        first = VerifiedModelBundle(Path("a"), 1, {"m": _entry(BASE)}, {"weights": BASE})
        same = VerifiedModelBundle(Path("b"), 2, {"m": _entry(BASE)}, {"weights": BASE})
        renamed = VerifiedModelBundle(Path("b"), 3, {"m-stable": _entry(BASE)}, {"weights": BASE})
        self.assertEqual(model_fingerprint(first), model_fingerprint(renamed))
        second = VerifiedModelBundle(Path("b"), 2, {"m": _entry(TUNED)}, {"weights": BASE})
        different = VerifiedModelBundle(Path("a"), 1, {"m": _entry(BASE)}, {"weights": TUNED})
        self.assertEqual(model_fingerprint(first), model_fingerprint(same))
        self.assertNotEqual(model_fingerprint(first), model_fingerprint(second))
        self.assertNotEqual(model_fingerprint(first), model_fingerprint(different))
        fingerprint = model_fingerprint(first)
        self.assertIs(pinned_models(same, fingerprint), same)
        for actual, expected in ((None, fingerprint), (first, ""), (second, fingerprint), (different, fingerprint)):
            with self.assertRaisesRegex(ValueError, "ocr_model_profile_changed"):
                pinned_models(actual, expected)
        self.assertEqual(ocr_method(TUNED, ""), TUNED)
        self.assertEqual(ocr_method(TUNED, BASE), "b75f13ea9c5eaab47a11fea76e46af09cdb4ed5abcc6c070db8e24408934f59a")
        for bad in (" ", "x" * 64, BASE.upper(), BASE[:32]):
            with self.assertRaises(ValueError):
                ocr_method(TUNED, bad)

    def test_listener_refuses_a_different_registry_version_before_sending_method(self):
        import json
        import os
        import socket
        from pathlib import Path
        from unittest.mock import patch

        from adapters.ocr.engines.critic_v2 import MultiTaskCellCriticV2Model
        from adapters.ocr.engines.model_loader import ModelBundleLoader
        from adapters.ocr.service import socket_server
        from adapters.ocr.service.model_runtime import model_fingerprint, ocr_method
        from ops.scratch import Scratch
        from tests.unit.test_host_readiness_e2e import _write_critic_version

        with Scratch() as tmp, patch.object(socket_server, "verify", return_value=BASE):
            root = Path(tmp)
            address = os.path.relpath(root / "model.sock")

            def deploy(epoch):
                model = MultiTaskCellCriticV2Model(temperature_a=epoch)
                version = _write_critic_version(root / "models", "multitask-critic", "critic_v2", model)
                catalog = {"local": dict(engine="multitask-critic", task="critic_v2", version=version)}
                state = dict(v=1, catalog_epoch=epoch, catalog=catalog, revoked_versions=[])
                (root / "state.json").write_text(json.dumps(state), encoding="utf-8")
                return model_fingerprint(ModelBundleLoader(root).load_bundle())

            def handshake():
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(4)
                    client.connect(address)
                    return client.recv(32, socket.MSG_WAITALL)

            profile = deploy(1)
            with patch.dict(os.environ, FS_OCR_MODEL_SHA=profile):
                with socket_server.serve(address, registry_root=root):
                    self.assertEqual(handshake().hex(), ocr_method(BASE, profile))
                    self.assertNotEqual(deploy(2), profile)
                    self.assertEqual(handshake(), b"")
                with (
                    self.assertRaisesRegex(ValueError, "ocr_model_profile_changed"),
                    socket_server.serve(address, registry_root=root),
                ):
                    self.fail("unexpected listener")
                self.assertFalse(Path(address).exists())

    def test_rollout_matches_version_even_with_legacy_alias(self):
        shadow = dict(stage="shadow", active_sha=None, candidate_sha=TUNED, stable_sha=None)
        alias = {"local": _entry(TUNED.upper())}
        self.assertEqual(_selected(shadow, alias), ())
        promoted = dict(shadow, stage="promoted", active_sha=TUNED)
        self.assertEqual(_selected(promoted, alias), ("local",))
        with self.assertRaisesRegex(ModelLoadError, "ambiguous_rollout"):
            _selected(shadow, {"other-stable": _entry(TUNED)})

    def test_revocation_is_case_independent_for_version_only(self):
        from adapters.ocr.engines.model_loader import _is_entry_revoked

        for ver, revoked in ((TUNED.upper(), TUNED), (TUNED, TUNED.upper())):
            for token in (revoked, "cal/calibrate/" + revoked, _entry(revoked)):
                for key in ("revoked_versions", "disabled_versions"):
                    self.assertTrue(_is_entry_revoked({key: [token]}, "local", _entry(ver)))
            self.assertFalse(_is_entry_revoked({"revoked": ["CAL/calibrate/" + revoked]}, "local", _entry(ver)))
