"""Nightly qualification: green, or red only on registered, unexpired known flakes; fail closed otherwise."""
import datetime as dt
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).resolve().parents[1] / 'qualify_nightly.py'
spec = importlib.util.spec_from_file_location('qualify_nightly', MODULE_PATH)
qn = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qn)

TODAY = dt.date(2026, 11, 28)
EXPECTED = {'linux': ['linux'], 'python-shard': ['python-shard-1', 'python-shard-2'],
            'native': ['native-macos-26', 'native-windows-2025-vs2026']}
OWNER = '0420718e-8922-44eb-b6ac-02d0a92dcd75'
FLAKE = 'tests/gateway/test_owner_loop_claim_read.py::test_claim_pending_read_keeps_the_owner_loop_ticking'


def needs(**overrides):
    results = {'linux': 'success', 'python-shard': 'success', 'desktop-core': 'success', 'native': 'success'}
    results.update(overrides)
    return {name: {'result': result, 'outputs': {}} for name, result in results.items()}


class QualifyNightlyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.artifacts = self.root / 'outcomes'
        self.registry = self.root / 'known-flakes.json'
        self.write_registry([{'test_id': FLAKE, 'owner_task': OWNER, 'reason': 'load', 'expires': '2026-12-05'}])

    def write_registry(self, entries):
        self.registry.write_text(json.dumps(entries), encoding='utf-8')

    def artifact(self, suffix, *, ci='failure', post=(), exit_code=1, steps=None, passed=None):
        directory = self.artifacts / f'nightly-outcomes-{suffix}'
        directory.mkdir(parents=True)
        (directory / 'job.json').write_text(json.dumps({'ci': ci, 'post': list(post)}), encoding='utf-8')
        if exit_code is not None:
            (directory / 'exit.json').write_text(json.dumps({'exit': exit_code}), encoding='utf-8')
        if steps is not None:
            summary = {'passed': not steps if passed is None else passed, 'failed_steps': steps}
            (directory / 'summary.json').write_text(json.dumps(summary), encoding='utf-8')
        return directory

    def green_shards(self, *suffixes):
        for suffix in suffixes:
            self.artifact(suffix, ci='success', exit_code=0, steps=[])

    def qualify(self, job_needs):
        return qn.qualify(job_needs, EXPECTED, self.artifacts, self.registry, TODAY)

    def test_all_green_passes_without_artifacts(self):
        ok, _ = self.qualify(needs())
        self.assertTrue(ok)

    def test_registered_flakes_pass_and_warn(self):
        self.green_shards('python-shard-1')
        self.artifact('python-shard-2', steps=[{'name': 'python-shard', 'clean': True, 'failed_ids': [FLAKE]}])
        ok, lines = self.qualify(needs(**{'python-shard': 'failure'}))
        self.assertTrue(ok, lines)
        self.assertTrue(any(line.startswith('::warning::') and FLAKE in line for line in lines), lines)

    def test_windows_backslash_ids_match_registered_flakes(self):
        windows_id = FLAKE.replace('/', '\\')
        self.artifact('native-windows-2025-vs2026', post=['skipped', 'skipped'],
                      steps=[{'name': 'native-os', 'clean': True, 'failed_ids': [windows_id]}])
        self.artifact('native-macos-26', ci='success', post=['success', 'success'], exit_code=0, steps=[])
        ok, lines = self.qualify(needs(native='failure'))
        self.assertTrue(ok, lines)

    def test_expired_entry_is_red(self):
        self.write_registry([{'test_id': FLAKE, 'owner_task': OWNER, 'reason': 'load', 'expires': '2026-11-27'}])
        self.green_shards('python-shard-1')
        self.artifact('python-shard-2', steps=[{'name': 'python-shard', 'clean': True, 'failed_ids': [FLAKE]}])
        ok, lines = self.qualify(needs(**{'python-shard': 'failure'}))
        self.assertFalse(ok)
        self.assertTrue(any('expired' in line for line in lines), lines)

    def test_expiry_date_is_exclusive(self):
        self.green_shards('python-shard-1')
        self.artifact('python-shard-2', steps=[{'name': 'python-shard', 'clean': True, 'failed_ids': [FLAKE]}])
        for expires, tolerated in (('2026-11-28', False), ('2026-11-29', True)):
            with self.subTest(expires=expires):
                self.write_registry([{'test_id': FLAKE, 'owner_task': OWNER, 'reason': 'load', 'expires': expires}])
                self.assertEqual(self.qualify(needs(**{'python-shard': 'failure'}))[0], tolerated)

    def test_unregistered_id_is_red(self):
        self.green_shards('python-shard-1')
        self.artifact('python-shard-2', steps=[{'name': 'python-shard', 'clean': True,
                                                'failed_ids': [FLAKE, 'tests/new.py::test_regression']}])
        ok, lines = self.qualify(needs(**{'python-shard': 'failure'}))
        self.assertFalse(ok)
        self.assertTrue(any('tests/new.py::test_regression is not a registered' in line for line in lines), lines)

    def test_unclean_step_is_red(self):
        self.artifact('linux', steps=[{'name': 'python-shard', 'clean': True, 'failed_ids': [FLAKE]},
                                      {'name': 'rust', 'clean': False, 'failed_ids': []}])
        ok, lines = self.qualify(needs(linux='failure'))
        self.assertFalse(ok)
        self.assertTrue(any("'rust'" in line for line in lines), lines)

    def test_job_record_without_post_is_red(self):
        directory = self.artifact('linux', steps=[{'name': 'python-shard', 'clean': True, 'failed_ids': [FLAKE]}])
        (directory / 'job.json').write_text(json.dumps({'ci': 'failure'}), encoding='utf-8')
        ok, lines = self.qualify(needs(linux='failure'))
        self.assertFalse(ok)
        self.assertTrue(any('after ./bin/ci did not pass: None' in line for line in lines), lines)

    def test_missing_artifact_is_red(self):
        self.green_shards('python-shard-1')
        ok, lines = self.qualify(needs(**{'python-shard': 'failure'}))
        self.assertFalse(ok)
        self.assertTrue(any('python-shard-2: outcome artifact missing' in line for line in lines), lines)

    def test_cancelled_and_skipped_jobs_are_red(self):
        for result in ('cancelled', 'skipped'):
            with self.subTest(result=result):
                self.assertFalse(self.qualify(needs(linux=result))[0])

    def test_failed_job_without_flake_support_is_red(self):
        self.assertFalse(self.qualify(needs(**{'desktop-core': 'failure'}))[0])

    def test_missing_expected_job_is_red(self):
        job_needs = needs()
        del job_needs['native']
        self.assertFalse(self.qualify(job_needs)[0])
        self.assertFalse(qn.qualify({}, EXPECTED, self.artifacts, self.registry, TODAY)[0])

    def test_broken_registry_fails_closed(self):
        self.green_shards('python-shard-1')
        self.artifact('python-shard-2', steps=[{'name': 'python-shard', 'clean': True, 'failed_ids': [FLAKE]}])
        for broken in ('{not json', json.dumps({'test_id': FLAKE}),
                       json.dumps([{'test_id': FLAKE, 'owner_task': '', 'reason': 'x', 'expires': '2026-12-05'}]),
                       json.dumps([{'test_id': FLAKE, 'owner_task': OWNER, 'reason': 'x', 'expires': 'soon'}]),
                       json.dumps([{'test_id': FLAKE, 'owner_task': 'task-1', 'reason': 'x', 'expires': '2026-12-05'}]),
                       json.dumps([{'test_id': FLAKE, 'owner_task': OWNER.upper(), 'reason': 'x', 'expires': '2026-12-05'}]),
                       # a later duplicate must not silently replace an earlier (expired) entry
                       json.dumps([{'test_id': FLAKE, 'owner_task': OWNER, 'reason': 'x', 'expires': '2026-11-27'},
                                   {'test_id': FLAKE.replace('/', '\\'), 'owner_task': OWNER, 'reason': 'x',
                                    'expires': '2026-12-05'}])):
            with self.subTest(registry=broken):
                self.registry.write_text(broken, encoding='utf-8')
                ok, lines = self.qualify(needs(**{'python-shard': 'failure'}))
                self.assertFalse(ok)
                self.assertTrue(any(line.startswith('::error::Known-flake registry') for line in lines), lines)
        self.registry.unlink()
        self.assertFalse(self.qualify(needs(**{'python-shard': 'failure'}))[0])

    def test_incomplete_profile_or_failed_post_step_is_red(self):
        steps = [{'name': 'native-os', 'clean': True, 'failed_ids': [FLAKE]}]
        cases = {
            'profile died': dict(exit_code=None, steps=steps),
            'ci skipped': dict(ci='skipped', steps=steps),
            'post step failed': dict(post=['failure', 'success'], steps=steps),
            'no summary': dict(steps=None),
            'summary says passed': dict(steps=steps, passed=True),
        }
        for label, kwargs in cases.items():
            with self.subTest(case=label):
                self.artifacts = self.root / label
                self.artifact('native-macos-26', **kwargs)
                self.artifact('native-windows-2025-vs2026', ci='success', exit_code=0, steps=[])
                self.assertFalse(self.qualify(needs(native='failure'))[0], label)

    def test_main_reads_environment_and_reports(self):
        env = {'NEEDS_JSON': json.dumps(needs()), 'EXPECTED_ARTIFACTS': json.dumps(EXPECTED)}
        with patch.dict(os.environ, env):
            self.assertEqual(qn.main(['--artifacts', str(self.artifacts), '--registry', str(self.registry),
                                      '--today', '2026-11-28']), 0)
        with patch.dict(os.environ, {'NEEDS_JSON': 'nope', 'EXPECTED_ARTIFACTS': '{}'}):
            self.assertEqual(qn.main(['--artifacts', str(self.artifacts), '--registry', str(self.registry)]), 1)


if __name__ == '__main__':
    unittest.main()
