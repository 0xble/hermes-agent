"""Focused stdlib tests of the contributor-gate boundaries (no app dependencies)."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from threading import Barrier
import importlib.util
import json
import os
import ntpath
import re
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

MODULE_PATH = Path(__file__).resolve().parents[1] / 'portable.py'
spec = importlib.util.spec_from_file_location('portable_ci', MODULE_PATH)
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


def clean_git_env():
    """Keep temporary repositories independent of hook and personal Git state."""
    return ci.git_environment(root=None)


class PortableGateTests(unittest.TestCase):
    def test_every_nightly_selector_discovers_executable_coverage(self):
        from scripts.run_tests_parallel import _discover_files

        for relative in ci.NIGHTLY_ONLY_TESTS:
            with self.subTest(selector=relative):
                self.assertTrue(_discover_files([ci.ROOT / relative]),
                                f'nightly selector has no executable tests: {relative}')

    def test_node_gate_compares_the_whole_fork_delta(self):
        for base, release, common, expected in [
            ('fork', 'upstream', 'older', 'upstream'),
            ('fork', 'upstream', 'upstream', 'fork'),
            ('fork', None, None, 'fork'),
            ('head', 'upstream', 'upstream', None),
        ]:
            with (
                self.subTest(base=base, release=release, common=common),
                patch.object(ci, 'git', side_effect=[base, 'head', common]),
                patch.object(ci, 'python', return_value='py'),
                patch('scripts.ci.release_baseline.accepted_release_baseline', return_value=release),
            ):
                environment = ci.node_environment({'OXLINT_WARN_BASE': 'stale'})
                self.assertEqual(environment.get('OXLINT_WARN_BASE'), expected)

    def test_fork_history_email_scan_stays_on_first_parent(self):
        with patch.object(ci, 'git', return_value='fork@example.invalid\n') as git:
            self.assertEqual(ci.fork_commit_emails('base', 'release'), ['fork@example.invalid'])
        git.assert_called_once_with(
            'log', '--first-parent', 'base..HEAD', '^release', '--format=%ae', '--no-merges',
        )

    def test_shards_cover_every_ordinary_python_and_safe_e2e_file_once(self):
        from scripts.run_tests_parallel import _discover_files

        ordinary = {p.relative_to(ci.ROOT).as_posix()
                    for p in _discover_files([ci.ROOT / 'tests'])
                    if not ci.is_nightly_only(p)}
        e2e = {p.relative_to(ci.ROOT).as_posix()
               for p in _discover_files([ci.ROOT / 'tests/e2e'])
               if not ci.is_nightly_only(p)}
        expected = ordinary | e2e
        buckets = ci.shard_files(ci.ROOT, 10)
        self.assertEqual(set().union(*(set(bucket) for bucket in buckets)), expected)
        self.assertEqual(sum(map(len, buckets)), len(expected))
        self.assertEqual(buckets, ci.shard_files(ci.ROOT, 10))
        self.assertTrue(all(buckets))
        with self.assertRaisesRegex(ValueError, 'positive'):
            ci.shard_files(ci.ROOT, 0)

    def test_container_jobs_install_git_and_configure_safe_directory_before_checkout(self):
        import hermes_yaml as yaml

        workflows = Path(__file__).resolve().parents[3] / '.github' / 'workflows'
        for workflow_name in ('gate.yml', 'nightly.yml'):
            with self.subTest(workflow=workflow_name):
                document = yaml.safe_load((workflows / workflow_name).read_text(encoding='utf-8-sig'))
                for job_name, job in document['jobs'].items():
                    if 'container' not in job:
                        continue
                    steps = job['steps']
                    checkout_index = next(
                        index for index, step in enumerate(steps)
                        if str(step.get('uses', '')).startswith('actions/checkout@')
                    )
                    preceding = steps[:checkout_index]
                    self.assertTrue(
                        any(
                            'apt-get install' in step.get('run', '')
                            and 'git' in step.get('run', '')
                            and 'ca-certificates' in step.get('run', '')
                            for step in preceding
                        ),
                        f'{workflow_name}:{job_name} must install git and ca-certificates before checkout',
                    )
                    self.assertTrue(
                        any(
                            'git config --global --add safe.directory "$GITHUB_WORKSPACE"' in step.get('run', '')
                            for step in preceding
                        ),
                        f'{workflow_name}:{job_name} must configure Git safe.directory before checkout',
                    )

    def test_python_shards_install_tmux_for_classic_cli_pty_clients(self):
        import hermes_yaml as yaml

        workflows = Path(__file__).resolve().parents[3] / '.github' / 'workflows'
        for workflow_name in ('gate.yml', 'nightly.yml'):
            document = yaml.safe_load((workflows / workflow_name).read_text(encoding='utf-8-sig'))
            shard_jobs = [job for job in document['jobs'].values()
                          if any('--shard' in step.get('run', '') for step in job.get('steps', []))]
            self.assertTrue(shard_jobs, f'{workflow_name} must contain a Python shard job')
            for job in shard_jobs:
                profile_index = next(index for index, step in enumerate(job['steps'])
                                     if '--shard' in step.get('run', ''))
                preceding = '\n'.join(step.get('run', '') for step in job['steps'][:profile_index])
                self.assertRegex(preceding, r'\bapt-get install[^\n]*\btmux\b',
                                 f'{workflow_name} Python shards need tmux for classic CLI PTY tests')

    def test_nightly_reaps_orphans_and_runs_python_suite_as_nonroot(self):
        import hermes_yaml as yaml

        workflow = Path(__file__).resolve().parents[3] / '.github/workflows/nightly.yml'
        linux = yaml.safe_load(workflow.read_text(encoding='utf-8-sig'))['jobs']['linux']
        self.assertIn('--init', linux['container']['options'].split())
        install = next(step for step in linux['steps'] if step.get('name') == 'Install pinned Linux toolchain and platform libraries')
        self.assertIn(' ffmpeg ', install['run'])
        profile = next(step for step in linux['steps'] if step.get('name') == 'Broad exact-SHA source profile')
        self.assertIn('runuser -u ci -- env HOME="$HOME" ./bin/ci nightly', profile['run'])
        self.assertNotIn('GITHUB_ACTIONS=true', profile['run'])
        self.assertIn('chown -R ci:ci "$GITHUB_WORKSPACE" "$HOME"', profile['run'])

    def test_linux_desktop_builds_install_x11_headers(self):
        """The HUD modifier monitor compiles in the node lane and desktop core E2E.
        Without these headers the Linux helper is omitted and packaging continues."""
        workflows = Path(__file__).resolve().parents[3] / '.github' / 'workflows'
        for name in ('nightly.yml', 'gate.yml'):
            text = (workflows / name).read_text(encoding='utf-8-sig')
            # Python shards also install build-essential, and they install tmux.
            # The linux job is the one that compiles the desktop native monitor.
            installs = [line for line in text.splitlines()
                        if 'apt-get install' in line and 'build-essential' in line and 'tmux' not in line]
            self.assertEqual(len(installs), 1, name)
            for package in ('libx11-dev', 'libxi-dev'):
                self.assertIn(package, installs[0].split(), f'{name} linux job')
        desktop = (workflows / 'e2e-desktop-core.yml').read_text(encoding='utf-8-sig')
        install = desktop.split('apt-get install', 1)[1].split('- name:', 1)[0]
        for package in ('libx11-dev', 'libxi-dev'):
            self.assertIn(package, install.split(), 'e2e-desktop-core.yml')

    def test_local_toolchain_preserves_argv0_dispatching_node_shim(self):
        with tempfile.TemporaryDirectory() as directory:
            tools = Path(directory)
            uv = tools / 'uv'
            uv.write_text(
                f'#!{sys.executable}\n'
                'import sys\n'
                f'print("uv {ci.PINS["uv"]}")\n',
                encoding='utf-8',
            )
            uv.chmod(0o755)
            node_real = tools / 'node-real'
            node_real.write_text(
                f'#!{sys.executable}\n'
                'from pathlib import Path\n'
                'import sys\n'
                f'version = {ci.PINS["node"]!r} if Path(sys.argv[0]).name == "node" else "0.0.0"\n'
                'print(f"v{version}")\n',
                encoding='utf-8',
            )
            node_real.chmod(0o755)
            (tools / 'node').symlink_to(node_real)
            env = {'PATH': str(tools)}
            resolved = ci.resolve_local_toolchain(env)
            node = resolved['HERMES_CI_PINNED_NODE']
            self.assertEqual(
                subprocess.check_output([node, '--version'], env=resolved, text=True, encoding='utf-8').strip(),
                f'v{ci.PINS["node"]}',
            )

    def test_exact_checkout_rejects_malformed_wrong_and_mutated_sha(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = clean_git_env()
            subprocess.run(['git', 'init', '-q', str(root)], env=env, check=True)
            subprocess.run(['git', '-C', str(root), 'config', 'user.email', 'ci@example.invalid'], env=env, check=True)
            subprocess.run(['git', '-C', str(root), 'config', 'user.name', 'CI'], env=env, check=True)
            tracked = root / 'tracked.txt'
            tracked.write_text('original', encoding='utf-8')
            subprocess.run(['git', '-C', str(root), 'add', 'tracked.txt'], env=env, check=True)
            subprocess.run(['git', '-C', str(root), 'commit', '-qm', 'fixture'], env=env, check=True)
            with patch.object(ci, 'ROOT', root):
                sha = ci.git('rev-parse', 'HEAD').strip()
                ci.assert_exact_checkout(sha)
                with self.assertRaisesRegex(RuntimeError, 'full lowercase'):
                    ci.assert_exact_checkout('bad')
                with self.assertRaisesRegex(RuntimeError, 'SHA mismatch'):
                    ci.assert_exact_checkout('0' * 40 if sha != '0' * 40 else '1' * 40)
                tracked.write_text('changed during checks', encoding='utf-8')
                with self.assertRaisesRegex(RuntimeError, 'Tracked checkout'):
                    ci.assert_exact_checkout(sha)
                subprocess.run(['git', '-C', str(root), 'add', 'tracked.txt'], env=env, check=True)
                with self.assertRaisesRegex(RuntimeError, 'Tracked checkout'):
                    ci.assert_exact_checkout(sha)

    def test_git_commands_honor_the_current_module_root(self):
        original = ci.ROOT.resolve()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = clean_git_env()
            subprocess.run(['git', 'init', '-q', str(root)], env=env, check=True)
            subprocess.run(['git', '-C', str(root), 'config', 'user.email', 'ci@example.invalid'], env=env, check=True)
            subprocess.run(['git', '-C', str(root), 'config', 'user.name', 'CI'], env=env, check=True)
            (root / 'tracked.txt').write_text('fixture', encoding='utf-8')
            subprocess.run(['git', '-C', str(root), 'add', 'tracked.txt'], env=env, check=True)
            subprocess.run(['git', '-C', str(root), 'commit', '-qm', 'fixture'], env=env, check=True)
            expected = subprocess.check_output(
                ['git', '-C', str(root), 'rev-parse', 'HEAD'], env=env, text=True).strip()
            original_head = subprocess.check_output(
                ['git', '-C', str(original), 'rev-parse', 'HEAD'], env=env, text=True).strip()
            self.assertNotEqual(expected, original_head)
            probe = root / 'cwd.txt'
            with patch.object(ci, 'ROOT', root):
                actual = ci.git('rev-parse', 'HEAD').strip()
                self.assertEqual(
                    actual, expected,
                    f'git() ran against {actual}, the definition-time checkout {original_head}, not {expected}')
                self.assertIn('tracked.txt', ci.source_files())
                self.assertNotIn('scripts/ci/portable.py', ci.source_files())
                ci.run([
                    sys.executable, '-c',
                    f'from pathlib import Path; Path(r"{probe}").write_text(str(Path.cwd().resolve()))',
                ])
                config = root / 'gitconfig'
                bound = ci.git_environment(config_path=config)
                unbound = ci.git_environment(root=None, config_path=root / 'unbound')
            self.assertEqual(Path(probe.read_text(encoding='utf-8-sig')), root.resolve())
            self.assertIn(f'directory = {root.resolve().as_posix()}', config.read_text(encoding='utf-8-sig'))
            self.assertEqual(bound['GIT_CONFIG_GLOBAL'], config.resolve().as_posix())
            self.assertEqual(unbound['GIT_CONFIG_GLOBAL'], os.devnull)
            self.assertFalse((root / 'unbound').exists())

    def test_preflight_fixture_cannot_mutate_inherited_git_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            sentinel = Path(directory) / 'sentinel'
            sentinel.mkdir()
            env = clean_git_env()
            subprocess.run(['git', 'init', '-q', str(sentinel)], env=env, check=True)
            subprocess.run(['git', '-C', str(sentinel), '-c', 'user.name=Sentinel',
                            '-c', 'user.email=sentinel@example.invalid', 'commit',
                            '--allow-empty', '-qm', 'sentinel'], env=env, check=True)
            git_dir = sentinel / '.git'
            before = {name: (git_dir / name).read_bytes() for name in ('HEAD', 'index', 'config') if (git_dir / name).exists()}
            poisoned = dict(env, GIT_DIR=str(git_dir), GIT_PREFIX='sub/')
            result = subprocess.run(
                [sys.executable, '-m', 'unittest',
                 'scripts.ci.tests.test_portable.PortableGateTests.test_exact_checkout_rejects_malformed_wrong_and_mutated_sha'],
                cwd=ci.ROOT, env=poisoned, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            after = {name: (git_dir / name).read_bytes() for name in ('HEAD', 'index', 'config') if (git_dir / name).exists()}
            self.assertEqual(after, before, 'preflight fixture modified the inherited repository')

    def test_failures_do_not_hide_later_results(self):
        seen = []

        def fail():
            seen.append('failure')
            raise subprocess.CalledProcessError(7, ['broken-check'])

        self.assertFalse(ci.aggregate([('broken', fail), ('next', lambda: seen.append('next'))]))
        self.assertEqual(seen, ['failure', 'next'])

    def test_aggregate_attributes_failed_steps_to_named_test_failures(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'OUTCOME_FILE', Path(directory) / 'runner.jsonl'):
            outcome = ci.OUTCOME_FILE

            def runner(record):
                def action():
                    with outcome.open('a', encoding='utf-8') as handle:
                        handle.write(json.dumps(record) + '\n')
                    if record['rc']:
                        raise subprocess.CalledProcessError(record['rc'], ['run_tests.sh'])
                return action

            def flake(test):
                return {'rc': 1, 'failed_ids': [test], 'unattributed': [], 'no_tests': False}

            def cargo():
                raise subprocess.CalledProcessError(101, ['cargo', 'test'])

            summary = Path(directory) / 'summary.json'
            passed = ci.aggregate([
                ('green', runner({'rc': 0, 'failed_ids': [], 'unattributed': [], 'no_tests': False})),
                ('flaky', runner(flake('tests/x.py::test_y'))),
                ('timeout', runner({'rc': 1, 'failed_ids': [], 'unattributed': ['tests/slow.py'], 'no_tests': False})),
                ('mixed', runner({'rc': 1, 'failed_ids': ['tests/m.py::t'], 'unattributed': ['tests/n.py'],
                                  'no_tests': False})),
                ('rust', cargo),
                ('crashed', runner({'rc': 2, 'failed_ids': ['tests/z.py::t'], 'unattributed': [], 'no_tests': False})),
            ], summary=summary)

            self.assertFalse(passed)
            steps = {step['name']: step for step in json.loads(summary.read_text(encoding='utf-8-sig'))['failed_steps']}
            self.assertEqual(set(steps), {'flaky', 'timeout', 'mixed', 'rust', 'crashed'})
            self.assertEqual(steps['flaky'], {'name': 'flaky', 'clean': True, 'failed_ids': ['tests/x.py::test_y']})
            for name in ('timeout', 'mixed', 'rust', 'crashed'):
                self.assertFalse(steps[name]['clean'], name)

    def test_nested_unclean_failure_taints_the_enclosing_step(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'OUTCOME_FILE', Path(directory) / 'runner.jsonl'):
            def pytest_flake():
                with ci.OUTCOME_FILE.open('a', encoding='utf-8') as handle:
                    handle.write(json.dumps({'rc': 1, 'failed_ids': ['tests/a.py::t'], 'unattributed': [],
                                             'no_tests': False}) + '\n')
                raise subprocess.CalledProcessError(1, ['run_tests.sh'])

            def installer():
                raise subprocess.CalledProcessError(1, ['pwsh', 'installer'])

            def native_lane():
                if not ci.aggregate([('macos', pytest_flake), ('pwsh installer', installer)]):
                    raise RuntimeError('Native OS checks failed.')

            summary = Path(directory) / 'summary.json'
            self.assertFalse(ci.aggregate([('native-os', native_lane)], summary=summary))
            (step,) = json.loads(summary.read_text(encoding='utf-8-sig'))['failed_steps']
            self.assertFalse(step['clean'], 'an installer failure hid behind a pytest flake in the same lane')

    def test_python_tests_failing_before_the_runner_records_is_unclean(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'OUTCOME_FILE', Path(directory) / 'runner.jsonl'):
            with patch.object(ci, '_python_tests', side_effect=subprocess.CalledProcessError(1, ['playwright'])):
                with self.assertRaises(subprocess.CalledProcessError):
                    ci.python_tests({}, ['tests/x.py'], 1)
            records = ci.outcome_records()
            self.assertEqual(len(records), 1)
            self.assertFalse(ci.clean_test_failure(records))

    def test_clean_test_failure_requires_records_and_rejects_garbage(self):
        flake = {'rc': 1, 'failed_ids': ['tests/a.py::t'], 'unattributed': [], 'no_tests': False}
        self.assertTrue(ci.clean_test_failure([flake, {'rc': 0, 'failed_ids': [], 'unattributed': [], 'no_tests': False}]))
        self.assertFalse(ci.clean_test_failure([]))
        self.assertFalse(ci.clean_test_failure([flake, None]))
        self.assertFalse(ci.clean_test_failure([{**flake, 'no_tests': True}]))
        self.assertFalse(ci.clean_test_failure([{'rc': 0, 'failed_ids': [], 'unattributed': [], 'no_tests': False}]))
        for malformed in ({'rc': 1, 'failed_ids': ['tests/a.py::t']},
                          {**flake, 'extra': 1},
                          {**flake, 'rc': True},
                          {**flake, 'rc': '1'},
                          {**flake, 'no_tests': 0},
                          {**flake, 'failed_ids': 'tests/a.py::t'},
                          {**flake, 'failed_ids': [1]},
                          {**flake, 'unattributed': None}):
            with self.subTest(record=malformed):
                self.assertFalse(ci.clean_test_failure([malformed]))

    def test_clean_environment_blocks_credentials_personal_plugins_and_partial_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            poisoned = {
                'PATH': os.defpath,
                'HOME': str(state / 'personal'),
                'OPENAI_API_KEY': 'never-forward',
                'PYTEST_PLUGINS': 'personal_guard',
                'HERMES_TEST_PATHS': 'single-file.py',
                'HERMES_TEST_SLICE': '1/100',
                'NODE_OPTIONS': '--require=personal.js',
                'UV_PROJECT_ENVIRONMENT': '/unrelated/venv',
            }
            with patch.dict(os.environ, poisoned, clear=True), patch.object(ci, 'STATE', state):
                env = ci.environment(state / 'isolated')
                self.assertNotIn('RUSTUP_HOME', env)
                (state / 'rustup').mkdir()
                env_with_rustup = ci.environment(state / 'isolated-rust')
                self.assertEqual(env_with_rustup['RUSTUP_HOME'], str(state / 'rustup'))
            for key in ('OPENAI_API_KEY', 'PYTEST_PLUGINS', 'HERMES_TEST_PATHS', 'HERMES_TEST_SLICE', 'NODE_OPTIONS'):
                self.assertNotIn(key, env)
            self.assertEqual(env['HOME'], str(state / 'isolated'))
            self.assertEqual(env['CARGO_HOME'], str(state / 'cargo'))
            self.assertEqual(env['UV_PROJECT_ENVIRONMENT'], str(ci.ROOT / '.venv'))
            config = Path(env['GIT_CONFIG_GLOBAL'])
            self.assertEqual(config, (state / 'isolated' / 'gitconfig').resolve())
            self.assertEqual(config.read_text(encoding='utf-8-sig'),
                             f'[safe]\n\tdirectory = {ci.ROOT.resolve().as_posix()}\n')
            self.assertEqual(env['GIT_CONFIG_NOSYSTEM'], '1')
            directories = subprocess.check_output(
                ['git', 'config', '--global', '--get-all', 'safe.directory'],
                env=env, text=True,
            ).splitlines()
            self.assertEqual(directories, [ci.ROOT.resolve().as_posix()])

    def test_windows_appdata_stays_inside_isolated_home(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'isolated'
            result = ci.windows_appdata_environment(home)
            self.assertEqual(result, {
                'LOCALAPPDATA': str(home / 'AppData' / 'Local'),
                'APPDATA': str(home / 'AppData' / 'Roaming'),
                'PSModuleAnalysisCachePath': str(home / 'AppData' / 'Local' / 'Microsoft' / 'Windows' / 'PowerShell' / 'ModuleAnalysisCache'),
            })
            self.assertTrue(Path(result['LOCALAPPDATA']).is_dir())
            self.assertTrue(Path(result['APPDATA']).is_dir())

    def test_windows_system_locations_survive_isolation_in_either_casing(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            for casing in ('SystemDrive', 'SYSTEMDRIVE'):
                with self.subTest(casing=casing):
                    locations = {
                        casing: 'D:',
                        'SystemRoot' if casing[0].isupper() and casing[1].islower() else 'SYSTEMROOT': r'D:\Windows',
                        'ProgramData' if casing == 'SystemDrive' else 'PROGRAMDATA': r'D:\ProgramData',
                        'ALLUSERSPROFILE': r'D:\ProgramData',
                        'PATH': os.defpath,
                    }
                    with patch.dict(os.environ, locations, clear=True), patch.object(ci, 'STATE', state):
                        env = ci.environment(state / casing)
                    for key, value in locations.items():
                        if key == 'PATH':
                            continue
                        self.assertEqual(env.get(key.upper()), value, key)
                    with patch.dict(os.environ, {'SYSTEMDRIVE': env['SYSTEMDRIVE']}, clear=False):
                        expanded = ntpath.expandvars('%SYSTEMDRIVE%\\ProgramData')
                    self.assertEqual(expanded, r'D:\ProgramData')
                    self.assertNotIn('%SystemDrive%', expanded)
                    self.assertNotIn('OPENAI_API_KEY', env)

    def test_windows_location_variables_cross_the_test_runner_env_boundary(self):
        locations = {
            'SYSTEMDRIVE': r'D:',
            'SystemDrive': r'D:',
            'SYSTEMROOT': r'D:\Windows',
            'SystemRoot': r'D:\Windows',
            'PROGRAMDATA': r'D:\ProgramData',
            'ProgramData': r'D:\ProgramData',
            'ALLUSERSPROFILE': r'D:\ProgramData',
            'PSModuleAnalysisCachePath': r'D:\cache\ModuleAnalysisCache',
            'PSMODULEANALYSISCACHEPATH': r'D:\cache\ModuleAnalysisCache',
        }
        # Do not replace the real native Windows system paths when this
        # portable contract itself runs there.
        if os.name == 'nt':
            locations = {
                key: os.environ.get(key) or os.environ.get(key.upper()) or value
                for key, value in locations.items()
            }
        probe = (
            'import os, sys\n'
            'expected = {\n'
            + ''.join(f'    {key!r}: {value!r},\n' for key, value in locations.items())
            + '}\n'
            'missing = {key: os.environ.get(key) for key, value in expected.items() if os.environ.get(key) != value}\n'
            'assert not missing, missing\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            test_file = root / 'test_windows_location_boundary.py'
            test_file.write_text('def test_locations_survive():\n' + ''.join(f'    {line}\n' for line in probe.splitlines()), encoding='utf-8')
            env = dict(os.environ)
            env.update(locations)
            env['HERMES_PYTHON'] = sys.executable
            env['HERMES_HOME'] = str(root / 'hermes-home')
            subprocess.run(
                ['bash', 'scripts/run_tests.sh', '-j', '1', '--file-retries', '0', str(test_file)],
                cwd=ci.ROOT, env=env, check=True, timeout=300,
            )

    def test_windows_appdata_seeds_only_the_isolated_analysis_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            checkout = base / 'checkout'
            checkout.mkdir()
            home = base / 'isolated'
            source = checkout / 'prebuilt-analysis.cache'
            source.write_bytes(b'prebuilt cache')

            with patch.dict(os.environ, {'PSModuleAnalysisCachePath': str(source)}):
                result = ci.windows_appdata_environment(home)
            cache = Path(result['PSModuleAnalysisCachePath'])
            self.assertTrue(cache.is_relative_to(home))
            self.assertFalse(cache.is_relative_to(checkout))
            self.assertEqual(cache.read_bytes(), b'prebuilt cache')

            cache.write_bytes(b'existing isolated cache')
            source.write_bytes(b'changed prebuilt cache')
            with patch.dict(os.environ, {'PSModuleAnalysisCachePath': str(source)}):
                ci.windows_appdata_environment(home)
            self.assertEqual(cache.read_bytes(), b'existing isolated cache')

            missing = base / 'missing-analysis.cache'
            fallback_home = base / 'fallback'
            with patch.dict(os.environ, {'PSModuleAnalysisCachePath': str(missing)}):
                fallback = ci.windows_appdata_environment(fallback_home)
            fallback_cache = Path(fallback['PSModuleAnalysisCachePath'])
            self.assertTrue(fallback_cache.is_relative_to(fallback_home))
            self.assertFalse(fallback_cache.exists())

    def test_msvc_linker_environment_rejects_git_link_and_retains_sdk_libraries(self):
        with tempfile.TemporaryDirectory() as directory:
            tools = Path(directory) / 'VC/Tools/MSVC/14.51'
            linker = tools / 'bin/Hostx64/x64/link.exe'
            with self.assertRaisesRegex(RuntimeError, 'MSVC linker missing'):
                ci.msvc_linker_environment(tools, {'PATH': '/git/usr/bin', 'LIB': 'sdk'})
            linker.parent.mkdir(parents=True)
            linker.touch()
            env = ci.msvc_linker_environment(tools, {'PATH': '/git/usr/bin', 'LIB': 'sdk', 'INCLUDE': 'headers'})
            self.assertEqual(env, {'CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER': str(linker),
                                   'LIB': 'sdk', 'INCLUDE': 'headers'})

    def test_python_file_runner_preserves_only_isolated_git_config(self):
        # The shell runner clears its environment before spawning pytest. The
        # per-file process still needs the isolated checkout's safe.directory
        # when root runs against a runner-owned GitHub Actions workspace.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            test_file = root / 'test_runner_git_config.py'
            test_file.write_text(
                'import os, subprocess\n'
                'def test_isolated_checkout_config():\n'
                '    config = os.environ["GIT_CONFIG_GLOBAL"]\n'
                '    assert config.endswith("/gitconfig")\n'
                '    assert os.environ["GIT_CONFIG_NOSYSTEM"] == "1"\n'
                '    directories = subprocess.check_output(\n'
                '        ["git", "config", "--global", "--get-all", "safe.directory"], text=True\n'
                '    ).splitlines()\n'
                f'    assert directories == [{str(ci.ROOT.resolve())!r}]\n',
                encoding='utf-8',
            )
            env = ci.environment(root / 'isolated')
            env['HERMES_PYTHON'] = sys.executable
            env['HERMES_TEST_SCRATCH_ROOT'] = str(root / 'scratch')
            result = subprocess.run(
                ['bash', 'scripts/run_tests.sh', '-j', '1', '--file-retries', '0', str(test_file)],
                cwd=ci.ROOT, env=env, capture_output=True, text=True,
                encoding='utf-8', errors='replace', check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_external_fixture_has_no_git_or_node_dependency_ancestry(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            checkout = base / 'checkout'
            checkout.mkdir()
            subprocess.run(['git', 'init', '-q', str(checkout)], env=clean_git_env(), check=True)
            package = checkout / 'node_modules/ci-ancestry-probe'
            package.mkdir(parents=True)
            (package / 'index.js').write_text('module.exports = true', encoding='utf-8')
            contaminated = checkout / '.ci/home/tmp/plain'
            contaminated.mkdir(parents=True)
            script = """
const {createRequire} = require('node:module');
try {
  createRequire(process.cwd() + '/probe.cjs').resolve('ci-ancestry-probe');
  process.exitCode = 5;
} catch (error) {
  if (error.code !== 'MODULE_NOT_FOUND') throw error;
}
"""
            env = clean_git_env()
            old_git = subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=contaminated, env=env, capture_output=True, check=False)
            old_node = subprocess.run(['node', '-e', script], cwd=contaminated,
                                      env={k: v for k, v in env.items() if not k.startswith('NODE_')}, capture_output=True, check=False)
            self.assertEqual(old_git.returncode, 0)
            self.assertEqual(old_node.returncode, 5)
            with ci.external_temporary_directory('home-', parent=base) as home:
                child_env = ci.environment(home)
                fixture = Path(child_env['TMPDIR']) / 'plain'
                fixture.mkdir()
                clean_git = subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=fixture, env=child_env, capture_output=True, check=False)
                clean_node = subprocess.run(['node', '-e', script], cwd=fixture, env=child_env, capture_output=True, check=False)
                self.assertNotEqual(clean_git.returncode, 0)
                self.assertEqual(clean_node.returncode, 0, clean_node.stderr)
            self.assertFalse(home.exists())
            self.assertTrue(package.exists())

    def test_temporary_parent_with_git_or_node_ancestry_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for marker in ('.git', 'node_modules'):
                parent = base / marker.replace('.', 'dot')
                parent.mkdir()
                (parent / marker).mkdir()
                nested = parent / 'temporary'
                nested.mkdir()
                with self.assertRaisesRegex(RuntimeError, 'ancestry'):
                    with ci.external_temporary_directory('home-', parent=nested):
                        self.fail('unsafe ancestry admitted')

    def test_docs_build_can_resolve_and_write_dependencies_inside_snapshot(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory).resolve()
            package = Path('node_modules/next/package.json')
            original = root / 'apps/docs' / package
            original.parent.mkdir(parents=True)
            original.write_text('{}', encoding='utf-8')
            builds = []

            def invoke(command, *, cwd, env):
                if command == ['npm', 'run', 'build']:
                    self.assertTrue(env['NEXT_PUBLIC_ALGOLIA_APP_ID'])
                    self.assertTrue(env['NEXT_PUBLIC_ALGOLIA_SEARCH_KEY'])
                    dependency = (cwd / package).resolve(strict=True)
                    self.assertTrue(dependency.is_relative_to(cwd.resolve()))
                    dependency.write_text('changed in build', encoding='utf-8')
                    builds.append(cwd)

            stack.enter_context(patch.object(ci, 'ROOT', root))
            stack.enter_context(patch.object(ci, 'STATE', root))
            stack.enter_context(patch.object(ci, 'source_files', return_value=['apps/docs/package.json']))
            stack.enter_context(patch.object(ci, 'require_tools'))
            stack.enter_context(patch.object(ci, 'docs_python', return_value=Path(sys.executable)))
            stack.enter_context(patch.object(ci, 'run', side_effect=invoke))
            (root / 'apps/docs/package.json').write_text('{}', encoding='utf-8')
            ci.docs({'PATH': os.defpath})
            self.assertEqual(len(builds), 1)
            self.assertFalse(builds[0].exists())
            self.assertEqual(original.read_text(encoding='utf-8'), '{}')

    def test_docs_parity_detects_added_deleted_and_changed_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docs = root / 'apps/docs/content'
            docs.mkdir(parents=True)
            page = docs / 'page.md'
            page.write_text('source', encoding='utf-8')
            before = ci.docs_inventory(root)
            ci.check_docs_parity(before, ci.docs_inventory(root))
            navigation = root / 'apps/docs/src/lib/navigation-data.ts'
            navigation.parent.mkdir(parents=True)
            navigation.write_text('generated', encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, 'navigation-data.ts'):
                ci.check_docs_parity(before, ci.docs_inventory(root))
            navigation.unlink()
            page.write_text('generated change', encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, 'page.md'):
                ci.check_docs_parity(before, ci.docs_inventory(root))
            page.unlink()
            with self.assertRaisesRegex(RuntimeError, 'page.md'):
                ci.check_docs_parity(before, ci.docs_inventory(root))
            page.write_text('source', encoding='utf-8')
            (docs / 'added.md').write_text('new', encoding='utf-8')
            with self.assertRaisesRegex(RuntimeError, 'added.md'):
                ci.check_docs_parity(before, ci.docs_inventory(root))

    @unittest.skipIf(os.name == 'nt', 'shell-script interpreter fake')
    def test_python_lanes_require_a_wal_capable_sqlite(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / 'python'
            fake.write_text('#!/bin/sh\necho "SQLite 3.50.4, WAL-reset vulnerable: True"\nexit 1\n', encoding='utf-8')
            fake.chmod(0o755)
            with self.assertRaisesRegex(RuntimeError, 'WAL-capable SQLite.*3.50.4'):
                ci.require_wal_capable_sqlite(str(fake), dict(os.environ))
            with patch.object(ci, 'python', return_value=str(fake)), patch.object(ci, 'run') as run:
                with self.assertRaisesRegex(RuntimeError, 'WAL-capable'):
                    ci.python_tests(dict(os.environ), ['tests'], 1)
                run.assert_not_called()
        ci.require_wal_capable_sqlite(sys.executable, dict(os.environ))

    def test_workflows_install_the_pinned_python(self):
        for name in ('gate.yml', 'nightly.yml'):
            text = (ci.ROOT / '.github/workflows' / name).read_text(encoding='utf-8-sig')
            self.assertIn(f"uv python install {ci.PINS['python']}", text, name)
        self.assertNotEqual(ci.PINS['python'], '3.11.14', '3.11.14 links WAL-reset-vulnerable SQLite 3.50.4')

    def test_uv_pin_is_consistent_across_installers(self):
        # uv's bundled download manifest decides which CPython patches install; a stale uv cannot
        # provision a newer pinned interpreter on a fresh runner.
        artifacts = (ci.ROOT / 'ci/linux-artifacts.json').read_text(encoding='utf-8-sig')
        self.assertIn(f"/uv/releases/download/{ci.PINS['uv']}/", artifacts)
        self.assertNotRegex(artifacts, r'/uv/releases/download/(?!' + re.escape(ci.PINS['uv']) + r'/)')
        for name in ('e2e-desktop-core.yml', 'live-providers.yml'):
            text = (ci.ROOT / '.github/workflows' / name).read_text(encoding='utf-8-sig')
            self.assertRegex(text, r"version: ['\"]" + re.escape(ci.PINS['uv']) + r"['\"]", name)

    def test_every_reusable_only_workflow_has_a_caller(self):
        import hermes_yaml as yaml
        workflows = ci.ROOT / '.github/workflows'
        texts = {path.name: path.read_text(encoding='utf-8-sig') for path in workflows.glob('*.y*ml')}
        for name, text in texts.items():
            triggers = yaml.safe_load(text).get(True) or yaml.safe_load(text).get('on') or {}
            if isinstance(triggers, dict) and set(triggers) <= {'workflow_call', 'workflow_dispatch'} and 'workflow_call' in triggers:
                callers = [other for other, body in texts.items() if other != name and f'./.github/workflows/{name}' in body]
                self.assertTrue(callers, f'{name} is reusable-only and nothing calls it')
        self.assertIn('desktop-core', yaml.safe_load(texts['nightly.yml'])['jobs']['qualification']['needs'])

    def test_every_local_action_reference_resolves(self):
        import re
        missing = []
        for path in sorted((ci.ROOT / '.github/workflows').glob('*.y*ml')):
            for ref in re.findall(r'uses:\s*(\./[^\s#]+)', path.read_text(encoding='utf-8-sig')):
                target = ci.ROOT / ref
                # CodeQL's embedded query config also uses `uses:` for query packs.
                if ref.startswith('./.github/codeql/queries/') and (target / 'qlpack.yml').is_file():
                    continue
                if not (target.is_file() or any((target / name).is_file() for name in ('action.yml', 'action.yaml', 'Dockerfile'))):
                    missing.append(f'{path.name}: {ref}')
        self.assertEqual(missing, [])

    def test_source_guard_detects_mutation_without_overwriting_user_work(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(['git', 'init', '-q', str(root)], env=clean_git_env(), check=True)
            source = root / 'source.txt'
            source.write_text('uncommitted user work', encoding='utf-8')
            with patch.object(ci, 'ROOT', root), patch.object(ci, 'source_files', return_value=['source.txt']):
                with ci.source_unchanged():
                    pass
                with self.assertRaisesRegex(RuntimeError, 'source.txt'):
                    with ci.source_unchanged():
                        source.write_text('unexpected generated output', encoding='utf-8')
            self.assertEqual(source.read_text(encoding='utf-8-sig'), 'unexpected generated output')

    def test_source_guard_detects_source_created_during_ci(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(['git', 'init', '-q', str(root)], env=clean_git_env(), check=True)
            (root / 'existing.py').write_text('x = 1\n', encoding='utf-8')
            with patch.object(ci, 'ROOT', root):
                with self.assertRaisesRegex(RuntimeError, 'new_source.py'):
                    with ci.source_unchanged():
                        (root / 'new_source.py').write_text('y = 2\n', encoding='utf-8')

    def test_tool_version_handles_node_v_prefix_and_rejects_wrong_pin(self):
        with patch.object(ci.subprocess, 'check_output', return_value='v' + ci.PINS['node'] + '\n'):
            ci.require_tools(('node',), {})
        with patch.object(ci.subprocess, 'check_output', return_value='v0.0.0\n'):
            with self.assertRaisesRegex(RuntimeError, 'require'):
                ci.require_tools(('node',), {})

    def test_local_environment_resolves_pinned_uv_and_node_from_mise(self):
        with tempfile.TemporaryDirectory() as directory:
            mise = Path(directory) / 'mise'
            toolchain = Path(directory) / 'toolchain'
            executables = {}
            for name in ('uv', 'node'):
                relative = Path('uv-native') / name if name == 'uv' else Path('bin') / name
                executable = mise / 'installs' / name / ci.PINS[name] / relative
                executable.parent.mkdir(parents=True, exist_ok=True)
                version = ci.PINS[name]
                executable.write_text(
                    f'#!/bin/sh\nprintf "%s\\n" "{("uv " if name == "uv" else "v") + version}"\n',
                    encoding='utf-8',
                )
                executable.chmod(0o755)
                executables[name] = executable
            isolated = Path(directory) / 'isolated-home'
            with patch.dict(os.environ, {'GITHUB_ACTIONS': '', 'HOME': directory, 'MISE_DATA_DIR': str(mise), 'PATH': '/host/bin'}, clear=False), \
                    patch.object(ci, 'STATE', Path(directory) / '.ci'), \
                    patch.object(ci, 'TOOLCHAIN', toolchain):
                env = ci.resolve_local_toolchain(ci.environment(isolated))
            parts = env['PATH'].split(os.pathsep)
            self.assertEqual(parts[:3], [
                str(ci.ROOT / '.venv' / 'bin'),
                str(toolchain / 'bin'),
                str(toolchain / 'node_modules' / '.bin'),
            ])
            self.assertEqual(parts[3:5], [str(executables['uv'].parent.resolve()), str(executables['node'].parent.resolve())])
            self.assertEqual(ci.windows_command('uv', env), str(executables['uv'].resolve()))
            self.assertEqual(ci.windows_command('node', env), str(executables['node'].resolve()))
            self.assertLess(parts.index(str(toolchain / 'node_modules' / '.bin')), parts.index(str(executables['uv'].parent.resolve())))
            self.assertLess(parts.index(str(toolchain / 'node_modules' / '.bin')), parts.index(str(executables['node'].parent.resolve())))
            self.assertLess(parts.index(str(executables['uv'].parent.resolve())), parts.index('/host/bin'))
            self.assertLess(parts.index(str(executables['node'].parent.resolve())), parts.index('/host/bin'))
            ci.require_tools(('uv', 'node'), env)

    def test_local_environment_accepts_exact_path_tools_without_mise_install(self):
        with tempfile.TemporaryDirectory() as directory:
            tool_dir = Path(directory) / 'path-tools'
            tool_dir.mkdir()
            for name in ('uv', 'node'):
                executable = tool_dir / name
                version = ci.PINS[name]
                executable.write_text(
                    f'#!/bin/sh\nprintf "%s\\n" "{("uv " if name == "uv" else "v") + version}"\n',
                    encoding='utf-8',
                )
                executable.chmod(0o755)
            with patch.dict(os.environ, {'GITHUB_ACTIONS': '', 'HOME': directory, 'MISE_DATA_DIR': str(Path(directory) / 'missing-mise'), 'PATH': str(tool_dir)}, clear=False), \
                    patch.object(ci, 'STATE', Path(directory) / '.ci'), \
                    patch.object(ci, 'resolve_pinned_mise_tool', side_effect=AssertionError('mise should not be consulted')):
                env = ci.resolve_local_toolchain(ci.environment(Path(directory) / 'isolated-home'))
            self.assertEqual(ci.windows_command('uv', env), os.path.abspath(tool_dir / 'uv'))
            self.assertEqual(ci.windows_command('node', env), os.path.abspath(tool_dir / 'node'))
            ci.require_tools(('uv', 'node'), env)

    def test_local_environment_fails_with_install_hint_when_pinned_mise_tool_is_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {'GITHUB_ACTIONS': '', 'HOME': directory, 'MISE_DATA_DIR': str(Path(directory) / 'mise'), 'PATH': '/host/bin'}, clear=False), \
                    patch.object(ci, 'STATE', Path(directory) / '.ci'):
                with self.assertRaisesRegex(RuntimeError, r'Missing pinned uv ' + re.escape(ci.PINS['uv']) + r'.*mise install uv@' + re.escape(ci.PINS['uv'])):
                    ci.resolve_local_toolchain(ci.environment(Path(directory) / 'isolated-home'))

    def test_github_environment_keeps_host_toolchain_resolution(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true', 'HOME': directory, 'MISE_DATA_DIR': str(Path(directory) / 'mise'), 'PATH': '/host/bin'}, clear=False), \
                    patch.object(ci, 'STATE', Path(directory) / '.ci'):
                env = ci.resolve_local_toolchain(ci.environment(Path(directory) / 'isolated-home'))
            self.assertNotIn('GITHUB_ACTIONS', env)
            self.assertNotIn('mise/installs/uv', env['PATH'])
            self.assertNotIn('mise/installs/node', env['PATH'])
            self.assertIn('/host/bin', env['PATH'])

    def test_windows_npm_cmd_is_resolved_for_version_check_and_execution(self):
        with patch.object(ci.os, 'name', 'nt'), \
                patch.object(ci.shutil, 'which', return_value='C:\\node\\npm.cmd') as which, \
                patch.object(ci.subprocess, 'check_output', return_value='12.0.0\n') as check, \
                patch.object(ci.subprocess, 'run') as execute:
            env = {'PATH': 'C:\\node'}
            ci.require_tools(('npm',), env)
            ci.run(['npm', 'ci'], env=env)
            which.assert_any_call('npm.cmd', path=env['PATH'])
            self.assertEqual(check.call_args.args[0], ['C:\\node\\npm.cmd', '--version'])
            self.assertEqual(execute.call_args.args[0], ['C:\\node\\npm.cmd', 'ci'])

    def test_windows_checkout_owned_executable_resolves_against_child_path(self):
        with patch.object(ci.os, 'name', 'nt'), \
                patch.object(ci.shutil, 'which', side_effect=[None, 'D:\\checkout\\.ci\\toolchain\\bin\\rg.exe']) as which, \
                patch.object(ci.subprocess, 'check_output', return_value='ripgrep 15.1.0\n') as check:
            env = {'PATH': 'D:\\checkout\\.ci\\toolchain\\bin'}
            ci.require_tools(('rg',), env)
            self.assertEqual(which.call_args_list[0].args, ('rg',))
            self.assertEqual(which.call_args_list[1].args, ('rg.exe',))
            self.assertEqual(check.call_args.args[0][0], 'D:\\checkout\\.ci\\toolchain\\bin\\rg.exe')

    def test_checkout_venv_symlinks_are_rejected_before_commands_run(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory) / 'checkout'
            root.mkdir()
            target = Path(directory) / 'other-checkout' / '.venv'
            target.mkdir(parents=True)
            alias = Path(directory) / 'venv-alias'
            try:
                alias.symlink_to(target, target_is_directory=True)
            except OSError as error:
                self.skipTest(f'Directory symlinks unavailable: {error}')
            local = root / 'local-venv'
            local.mkdir()
            venv = root / '.venv'
            stack.enter_context(patch.object(ci, 'ROOT', root))
            # Disk admission has its own tests; this one exercises venv isolation.
            stack.enter_context(patch.object(ci, 'volume_free_bytes', return_value=ci.free_space_floor_bytes() + 1))
            stack.enter_context(patch.object(ci, 'require_tools'))
            stack.enter_context(patch.object(ci, 'provision_npm'))
            stack.enter_context(patch.object(ci, 'pm_setup_phase'))
            stack.enter_context(patch.object(ci, 'resolve_local_toolchain'))
            stack.enter_context(patch.object(ci, 'provision_rg'))
            run = stack.enter_context(patch.object(ci, 'run'))
            check = stack.enter_context(patch.object(ci.subprocess, 'check_output'))
            for destination in (target, alias, target.parent / 'missing-venv', local):
                venv.symlink_to(destination, target_is_directory=True)
                for action in (ci.setup, ci.python, lambda env: ci.environment(root / 'home')):
                    with self.subTest(destination=destination, action=action):
                        with self.assertRaisesRegex(RuntimeError, r'\.venv.*symlink.*Remove the symlink.*bin/ci setup') as caught:
                            action({})
                        self.assertIn(str(destination.resolve()), str(caught.exception))
                        run.assert_not_called()
                        check.assert_not_called()
                        self.assertTrue(venv.is_symlink())
                venv.unlink()

    def test_setup_re_resolves_pinned_npm_after_provisioning(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            mise = root / 'mise'
            uv_bin = mise / 'installs' / 'uv' / ci.PINS['uv'] / 'uv-native'
            node_bin = mise / 'installs' / 'node' / ci.PINS['node'] / 'bin'
            host_bin = root / 'host-bin'
            toolchain = root / 'toolchain'
            uv_bin.mkdir(parents=True)
            node_bin.mkdir(parents=True)
            host_bin.mkdir()

            def write_executable(path, output):
                path.write_text(f'#!/bin/sh\nprintf "%s\\n" "{output}"\n', encoding='utf-8')
                path.chmod(0o755)

            write_executable(node_bin / 'node', 'v' + ci.PINS['node'])
            write_executable(node_bin / 'npm', '11.19.1')
            write_executable(uv_bin / 'uv', 'uv ' + ci.PINS['uv'])
            write_executable(host_bin / 'uv', 'uv 0.12.23')
            rg = toolchain / 'bin' / 'rg'
            rg.parent.mkdir(parents=True)
            write_executable(rg, 'ripgrep ' + ci.PINS['rg'])

            stack.enter_context(patch.object(ci, 'STATE', root / '.ci'))
            stack.enter_context(patch.object(ci, 'TOOLCHAIN', toolchain))
            stack.enter_context(patch.dict(os.environ, {
                'GITHUB_ACTIONS': '', 'HOME': str(root), 'MISE_DATA_DIR': str(mise),
                'PATH': os.pathsep.join((str(node_bin), str(host_bin))),
            }, clear=False))
            env = ci.resolve_local_toolchain(ci.environment(root / 'isolated-home'))
            self.assertNotIn('HERMES_CI_PINNED_NPM', env)
            commands = []

            def install(argv, **kwargs):
                commands.append(argv)
                if argv[:2] == ['npm', 'install']:
                    npm_package = toolchain / 'node_modules' / 'npm' / 'package.json'
                    npm_package.parent.mkdir(parents=True, exist_ok=True)
                    npm_package.write_text(f'{{"version": "{ci.PINS["npm"]}"}}', encoding='utf-8')
                    npm_bin = toolchain / 'node_modules' / '.bin' / 'npm'
                    npm_bin.parent.mkdir(parents=True, exist_ok=True)
                    write_executable(npm_bin, ci.PINS['npm'])

            # Disk admission has its own tests; this one exercises npm provisioning.
            stack.enter_context(patch.object(ci, 'volume_free_bytes', return_value=ci.free_space_floor_bytes() + 1))
            stack.enter_context(patch.object(ci, 'run', side_effect=install))
            stack.enter_context(patch.object(ci, 'provision_rg'))
            def managed_phase(phase, managed_env, *args):
                if phase == 'install':
                    # The bootstrap npm was selected before PM supplied its newer tools.
                    ci.require_tools(('npm',), managed_env)
                    write_executable(uv_bin / 'uv', 'uv ' + ci.PM_PINS['uv'])
                    write_executable(node_bin / 'node', 'v' + ci.PM_PINS['node'])
                    write_executable(toolchain / 'node_modules/.bin/npm', ci.PM_PINS['npm'])
                    write_executable(node_bin / 'pnpm', ci.PM_PINS['pnpm'])

            with patch.object(ci, 'pm_setup_phase', side_effect=managed_phase), patch.object(ci, 'python', return_value=sys.executable):
                ci.setup(env)

            npm = toolchain / 'node_modules' / '.bin' / 'npm'
            self.assertEqual(ci.windows_command('npm', env), str(npm.resolve()))
            found = shutil.which('npm', path=env['PATH'])
            self.assertIsNotNone(found)
            self.assertEqual(Path(found or '').resolve(), npm.resolve())
            ci.require_tools(('npm',), env)
            self.assertEqual(commands[0][:2], ['npm', 'install'])

    def test_pm_setup_exports_selected_environment_and_tool_precedence(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            state = root / 'state'
            state.mkdir()
            npm_dir, node_dir = root / 'npm', root / 'node'
            npm_dir.mkdir()
            node_dir.mkdir()
            for path in (npm_dir / 'npm', node_dir / 'node'):
                path.touch()
                path.chmod(0o755)
            env = {'PATH': str(root / 'host')}

            def provision(argv, **kwargs):
                exported = kwargs['env']
                Path(exported['GITHUB_ENV']).write_text('HERMES_PYTHON=/isolated/test/bin/python\n', encoding='utf-8')
                Path(exported['GITHUB_PATH']).write_text(str(node_dir) + '\n' + str(npm_dir) + '\n', encoding='utf-8')

            stack.enter_context(patch.object(ci, 'STATE', state))
            command = stack.enter_context(patch.object(ci, 'run', side_effect=provision))
            ci.pm_setup_phase('dependencies', env, '--extras', '["all"]', '--test-environment')
            self.assertEqual(env['HERMES_PYTHON'], '/isolated/test/bin/python')
            self.assertEqual(env['PATH'].split(os.pathsep)[:2], [str(npm_dir), str(node_dir)])
            self.assertEqual(env['HERMES_CI_PINNED_NODE'], str(node_dir / 'node'))
            self.assertIn('--test-environment', command.call_args.args[0])
            command.side_effect = subprocess.CalledProcessError(1, 'PM failed')
            with self.assertRaises(subprocess.CalledProcessError):
                ci.pm_setup_phase('install', env)

    def test_setup_provisions_pinned_npm_and_rg_ahead_of_host_tools(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            toolchain = Path(directory) / 'toolchain'
            stack.enter_context(patch.object(ci, 'TOOLCHAIN', toolchain))
            commands = []

            def install(argv, **kwargs):
                commands.append(argv)
                package = toolchain / 'node_modules' / 'npm' / 'package.json'
                package.parent.mkdir(parents=True, exist_ok=True)
                package.write_text(f'{{"version": "{ci.PINS["npm"]}"}}', encoding='utf-8')

            stack.enter_context(patch.object(ci, 'run', side_effect=install))
            ci.provision_npm({})
            ci.provision_npm({})
            self.assertEqual(len(commands), 1)
            self.assertIn(f"npm@{ci.PINS['npm']}", commands[0])
            self.assertEqual(commands[0][commands[0].index('--prefix') + 1], str(toolchain))
            with patch.dict(os.environ, {'PATH': '/host/bin'}, clear=True), patch.object(ci, 'STATE', Path(directory)):
                path = ci.environment(Path(directory) / 'home')['PATH'].split(os.pathsep)
            self.assertLess(path.index(str(toolchain / 'node_modules' / '.bin')), path.index('/host/bin'))
            self.assertLess(path.index(str(toolchain / 'bin')), path.index('/host/bin'))
            commands.clear()
            stack.enter_context(patch.object(ci, 'rust_environment', side_effect=lambda env: env))
            versions = iter(('ripgrep 99.0.0\n',))
            stack.enter_context(patch.object(ci.subprocess, 'check_output', side_effect=lambda *a, **k: next(versions)))
            ci.provision_rg({})
            self.assertEqual(commands[-1][:2], ['cargo', 'install'])
            self.assertIn(f"ripgrep@{ci.PINS['rg']}", commands[-1])

    def test_default_invocation_sets_up_and_runs_all_lanes_after_failure(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            stack.enter_context(patch.object(ci, 'STATE', Path(directory)))
            stack.enter_context(patch.object(ci, 'require_case_sensitive_tmpdir'))
            stack.enter_context(patch.object(ci, 'source_unchanged', return_value=nullcontext()))
            stack.enter_context(patch.object(ci, 'resolve_local_toolchain', side_effect=lambda env: env))
            stack.enter_context(patch.object(sys, 'argv', ['bin/ci']))
            seen = []
            stack.enter_context(patch.object(ci, 'setup', side_effect=lambda env: seen.append('setup')))
            for name in ('static', 'node', 'docs', 'rust', 'container_lint'):
                def action(*args, name=name):
                    seen.append(name)
                    if name == 'static':
                        raise RuntimeError('intentional failure')
                stack.enter_context(patch.object(ci, name, side_effect=action))
            stack.enter_context(patch.object(ci, 'python_tests', side_effect=lambda env, roots, workers: seen.append(tuple(roots))))
            stack.enter_context(patch.object(ci, 'e2e_tests', side_effect=lambda env, workers: seen.append('e2e')))
            self.assertEqual(ci.main(), 1)
            self.assertEqual(seen, ['setup', 'static', ('tests',), 'e2e', 'node', 'docs', 'rust', 'container_lint'])

    def test_setup_collects_dependency_generations_after_publish(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            stack.enter_context(patch.object(ci, 'STATE', Path(directory)))
            stack.enter_context(patch.object(ci, 'volume_free_bytes',
                                             return_value=ci.free_space_floor_bytes() + 1))
            stack.enter_context(patch.object(ci, 'require_checkout_venv_isolation'))
            stack.enter_context(patch.object(ci, 'require_tools'))
            stack.enter_context(patch.object(ci, 'provision_npm'))
            stack.enter_context(patch.object(ci, 'resolve_local_toolchain', side_effect=lambda env: env))
            stack.enter_context(patch.object(ci, 'provision_rg'))
            stack.enter_context(patch.object(ci, 'python', return_value=sys.executable))
            stack.enter_context(patch.object(ci, 'run'))
            events = []
            stack.enter_context(patch.object(
                ci, 'pm_setup_phase', side_effect=lambda phase, env, *args: events.append(phase)))
            stack.enter_context(patch.object(
                ci, 'collect_ci_dependency_generations', side_effect=lambda env: events.append('gc')))

            ci.setup({})

            self.assertEqual(events, ['install', 'dependencies', 'gc'])

    def test_ci_generation_collector_collects_immediately(self):
        # Gate reruns burst: the collector must narrow the one-day grace to zero,
        # or every rerun's generation (~0.7 GiB) survives the burst (a worktree's
        # pm-home crossed 120 GiB that way).
        with ExitStack() as stack:
            run = stack.enter_context(patch.object(ci, 'run'))
            stack.enter_context(patch.object(ci, 'python', return_value=sys.executable))

            ci.collect_ci_dependency_generations({})

            command = run.call_args[0][0]
            self.assertEqual(command[3], str(ci.ROOT))
            self.assertIn('min_generation_age_seconds=0', command[2])

    def test_exact_gate_runs_the_bounded_partition_locally_and_hosted(self):
        for hosted in ('', 'true'):
            with self.subTest(hosted=hosted), tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
                stack.enter_context(patch.dict(os.environ, {'GITHUB_ACTIONS': hosted}))
                stack.enter_context(patch.object(ci, 'STATE', Path(directory)))
                stack.enter_context(patch.object(ci, 'require_case_sensitive_tmpdir'))
                stack.enter_context(patch.object(ci, 'source_unchanged', return_value=nullcontext()))
                stack.enter_context(patch.object(ci, 'assert_exact_checkout'))
                stack.enter_context(patch.object(ci, 'setup'))
                stack.enter_context(patch.object(ci, 'environment', return_value={}))
                stack.enter_context(patch.object(ci, 'resolve_local_toolchain', side_effect=lambda env: env))
                stack.enter_context(patch.object(sys, 'argv', ['bin/ci', 'gate', 'a' * 40]))
                seen = []
                for name in ('static', 'node', 'node_gate', 'docs', 'rust', 'container_lint', 'python_tests', 'e2e_tests'):
                    stack.enter_context(patch.object(ci, name, side_effect=lambda *args, name=name: seen.append(name)))
                self.assertEqual(ci.main(), 0)
                self.assertEqual(seen, ['static', 'node_gate'])

    def test_e2e_lane_bounds_only_the_upgrade_suite_higher_and_runs_both_parts(self):
        calls = []

        def fake(env, roots, workers, pytest_args=None, file_timeout=None):
            calls.append((roots, file_timeout))
            if file_timeout is None:
                raise subprocess.CalledProcessError(1, ['run_tests.sh'])

        with patch.object(ci, 'python_tests', side_effect=fake):
            with self.assertRaises(subprocess.CalledProcessError):
                ci.e2e_tests({}, 3)
        expected = sorted(
            path.relative_to(ci.ROOT).as_posix() for path in (ci.ROOT / 'tests/e2e').rglob('test_*.py')
            if not {'integration', 'docker'} & set(path.relative_to(ci.ROOT).parts)
        )
        upgrade_files = [f for f in expected if f.startswith(ci.E2E_UPGRADE_ROOT + '/')]
        self.assertTrue(upgrade_files)
        is_upgrade = lambda roots: all(f.startswith(ci.E2E_UPGRADE_ROOT + '/') for f in roots)
        upgrade = [(roots, timeout) for roots, timeout in calls if is_upgrade(roots)]
        ordinary = [(roots, timeout) for roots, timeout in calls if not is_upgrade(roots)]
        ordinary_files = [f for roots, _ in ordinary for f in roots]
        # Every e2e file runs exactly once: the upgrade suite in its own bounded runs.
        self.assertEqual(sorted(ordinary_files + [f for roots, _ in upgrade for f in roots]), expected)
        self.assertFalse(set(ordinary_files) & set(upgrade_files))
        # Ordinary e2e files keep the default unless FILE_TIMEOUTS names them.
        for roots, timeout in ordinary:
            self.assertEqual({ci.FILE_TIMEOUTS.get(f) for f in roots}, {timeout})
        # Upgrade files keep the suite's bound unless FILE_TIMEOUTS names them.
        for roots, timeout in upgrade:
            self.assertEqual({ci.FILE_TIMEOUTS.get(f, ci.E2E_UPGRADE_FILE_TIMEOUT) for f in roots}, {timeout})
        self.assertIn(ci.E2E_UPGRADE_FILE_TIMEOUT, {timeout for _, timeout in upgrade})
        self.assertGreater(ci.E2E_UPGRADE_FILE_TIMEOUT, 300)

    def test_nightly_upgrade_suite_gives_listed_files_their_bound_and_the_rest_900s(self):
        calls = []

        def fake(env, roots, workers, pytest_args=None, file_timeout=None):
            calls.append((list(roots), file_timeout))

        with patch.object(ci, 'python_tests', side_effect=fake):
            ci.nightly_only_e2e({}, 4)
        upgrade = sorted(path.relative_to(ci.ROOT).as_posix()
                         for path in (ci.ROOT / ci.E2E_UPGRADE_ROOT).rglob('test_*.py'))
        listed = [f for f in upgrade if f in ci.FILE_TIMEOUTS]
        self.assertTrue(listed)
        by_bound = {timeout: roots for roots, timeout in calls[:-1]}
        self.assertEqual(sorted(f for roots in by_bound.values() for f in roots), upgrade)
        self.assertEqual(by_bound[ci.E2E_UPGRADE_FILE_TIMEOUT], [f for f in upgrade if f not in listed])
        for f in listed:
            self.assertIn(f, by_bound[ci.FILE_TIMEOUTS[f]])
            self.assertGreater(ci.FILE_TIMEOUTS[f], ci.E2E_UPGRADE_FILE_TIMEOUT)
        # The torture chamber keeps the runner default.
        self.assertEqual(calls[-1], ([ci.NIGHTLY_ONLY_E2E[1]], None))

    def test_shard_gives_listed_slow_files_their_bound_and_every_other_file_the_default(self):
        live = 'tests/e2e/core/cli_tmux/test_classic_cli_live_session.py'
        soak = 'tests/e2e/core/delivery/test_cron_virtual_clock_soak.py'
        self.assertEqual(ci.FILE_TIMEOUTS[live], 900)
        self.assertGreater(ci.FILE_TIMEOUTS[soak], 300)
        buckets = ci.shard_files(ci.ROOT, 10)
        calls = []

        def fake(env, roots, workers, pytest_args=None, file_timeout=None):
            calls.append((list(roots), file_timeout))
            if file_timeout is None:
                raise subprocess.CalledProcessError(1, ['run_tests.sh'])

        for slow in ci.FILE_TIMEOUTS:
            self.assertTrue((ci.ROOT / slow).is_file(), slow)
            if ci.is_nightly_only(ci.ROOT / slow):
                continue  # never sharded: the nightly upgrade suite applies its bound
            owner = next(i for i, bucket in enumerate(buckets, 1) if slow in bucket)
            calls.clear()
            with self.subTest(slow=slow), patch.object(ci, 'python_tests', side_effect=fake):
                with self.assertRaises(subprocess.CalledProcessError):
                    ci.python_shard({}, 4, owner, 10)
            # A default-bound failure does not hide any mapped group or lose files. Slow files that
            # share a timeout and a bucket run as one call, so check membership, not a singleton.
            self.assertTrue(any(slow in roots and t == ci.FILE_TIMEOUTS[slow] for roots, t in calls), calls)
            self.assertEqual(sorted(f for roots, _ in calls for f in roots), sorted(buckets[owner - 1]))
            for roots, timeout in calls:
                self.assertEqual({ci.FILE_TIMEOUTS.get(f) for f in roots}, {timeout})

        calls.clear()
        other = next(i for i, bucket in enumerate(buckets, 1) if not set(bucket) & ci.FILE_TIMEOUTS.keys())
        with patch.object(ci, 'python_tests', side_effect=fake):
            with self.assertRaises(subprocess.CalledProcessError):
                ci.python_shard({}, 4, other, 10)
        self.assertEqual(calls, [(buckets[other - 1], None)])

    def test_an_environment_error_in_one_group_still_runs_the_others(self):
        soak = 'tests/e2e/core/delivery/test_cron_virtual_clock_soak.py'
        calls = []

        def fake(env, roots, workers, pytest_args=None, file_timeout=None):
            calls.append(file_timeout)
            if file_timeout is None:
                raise RuntimeError('checkout Python environment missing')

        with patch.object(ci, 'python_tests', side_effect=fake):
            with self.assertRaises(RuntimeError):
                ci.python_files({}, ['tests/test_a.py', soak], 4)
            self.assertEqual(calls, [None, ci.FILE_TIMEOUTS[soak]])
            calls.clear()
            with self.assertRaises(RuntimeError):
                ci.e2e_tests({}, 3)
            self.assertIn(ci.E2E_UPGRADE_FILE_TIMEOUT, calls)  # upgrade suite still ran

    def test_python_tests_forwards_only_an_explicit_file_timeout(self):
        seen = []
        with patch.object(ci, 'python', return_value=sys.executable), \
                patch.object(ci, 'require_wal_capable_sqlite'), patch.object(ci, 'require_tools'), \
                patch.object(ci, 'run', side_effect=lambda argv, env=None, **kw: seen.append(env)):
            ci.python_tests({'PATH': '/bin'}, ['tests/e2e/core/upgrade'], 1, file_timeout=900)
            ci.python_tests({'PATH': '/bin'}, ['tests/e2e'], 1)
        self.assertEqual(seen[0]['HERMES_TEST_FILE_TIMEOUT'], '900')
        self.assertNotIn('HERMES_TEST_FILE_TIMEOUT', seen[1])

    def test_python_gate_preserves_first_failure_but_interactive_runner_can_retry(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            attempts = root / 'attempts'
            test_file = root / 'test_fail_once.py'
            test_file.write_text(
                'from pathlib import Path\n'
                'def test_fail_once():\n'
                f'    attempts = Path({str(attempts)!r})\n'
                '    count = int(attempts.read_text(encoding="utf-8-sig")) + 1 if attempts.exists() else 1\n'
                '    attempts.write_text(str(count), encoding="utf-8")\n'
                '    assert count > 1, "first attempt fails"\n', encoding='utf-8')
            stack.enter_context(patch.object(ci, 'STATE', root / 'state'))
            stack.enter_context(patch.object(ci, 'require_case_sensitive_tmpdir'))
            stack.enter_context(patch.object(ci, 'source_unchanged', return_value=nullcontext()))
            stack.enter_context(patch.object(ci, 'resolve_local_toolchain', side_effect=lambda env: env))
            stack.enter_context(patch.object(sys, 'argv', ['bin/ci', 'check', '--lane', 'python', '--workers', '1']))
            # Keep the actual lane, shell harness and pytest subprocesses. Only
            # narrow discovery and bypass unrelated installed-tool qualification.
            stack.enter_context(patch.object(ci, 'python', return_value=sys.executable))
            stack.enter_context(patch.object(ci, 'require_tools'))
            python_tests = ci.python_tests
            stack.enter_context(patch.object(ci, 'python_tests', side_effect=
                lambda env, roots, workers: python_tests(env, [str(test_file)], workers)))
            self.assertEqual(ci.main(), 1)
            self.assertEqual(attempts.read_text(encoding='utf-8-sig'), '1')

            attempts.unlink()
            interactive_env = ci.environment(root / 'interactive')
            # The direct shell runner also needs writable scratch when the
            # sandbox's default disk-backed temporary directory is read-only.
            interactive_env['HERMES_TEST_SCRATCH_ROOT'] = str(root / 'interactive-scratch')
            interactive_env['HERMES_PYTHON'] = sys.executable
            result = subprocess.run(['bash', 'scripts/run_tests.sh', '-j', '1', str(test_file)],
                                    cwd=ci.ROOT, env=interactive_env,
                                    capture_output=True, text=True, encoding='utf-8', errors='replace', check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(attempts.read_text(encoding='utf-8-sig'), '2')

    def test_checkout_lock_releases_when_owner_is_killed(self):
        with tempfile.TemporaryDirectory() as directory:
            code = """
import importlib.util, pathlib, sys, time
spec = importlib.util.spec_from_file_location('ci', sys.argv[1])
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)
ci.STATE = pathlib.Path(sys.argv[2])
with ci.checkout_lock():
    print('locked', flush=True)
    time.sleep(30)
"""
            owner = subprocess.Popen([sys.executable, '-c', code, str(MODULE_PATH), directory], stdout=subprocess.PIPE, text=True, encoding='utf-8', errors='replace')
            try:
                self.assertEqual(owner.stdout.readline().strip(), 'locked')
                with patch.object(ci, 'STATE', Path(directory)):
                    with self.assertRaisesRegex(RuntimeError, 'Another CI'):
                        with ci.checkout_lock():
                            self.fail('concurrent owner admitted')
                    owner.kill()
                    owner.wait(timeout=5)
                    with ci.checkout_lock():
                        pass
            finally:
                if owner.poll() is None:
                    owner.kill()
                    owner.wait(timeout=5)
                owner.stdout.close()

    def test_entrypoint_is_independent_of_cwd_and_rejects_bad_workers(self):
        with tempfile.TemporaryDirectory() as directory:
            command = [sys.executable, str(ci.ROOT / 'bin/ci')]
            result = subprocess.run([*command, 'list'], cwd=directory, capture_output=True, text=True, encoding='utf-8', errors='replace', check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('python', result.stdout)
            bad = subprocess.run([*command, 'check', '--workers', '0'], cwd=directory, capture_output=True, text=True, encoding='utf-8', errors='replace', check=False)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn('positive', bad.stderr)

    def test_shared_download_cache_stays_outside_checkout_and_disposable_home(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            cache = base / 'host-cache'
            checkout = base / 'checkout'
            home = base / 'disposable-home'
            checkout.mkdir()
            with patch.object(ci, 'ROOT', checkout), patch.object(ci, 'STATE', checkout / '.ci'), \
                    patch.object(ci, '_clonefile_supported', return_value=True), \
                    patch.dict(os.environ, {
                        'HERMES_CI_CACHE_DIR': str(cache),
                        'UV_LINK_MODE': 'symlink',
                        'HERMES_CI_UV_LINK_MODE': 'clone',
                    }, clear=False):
                env = ci.environment(home)
            self.assertEqual(env['UV_CACHE_DIR'], str((cache / 'uv').resolve()))
            self.assertEqual(env['npm_config_cache'], str((cache / 'npm').resolve()))
            self.assertEqual(env['MISE_CACHE_DIR'], str((cache / 'mise').resolve()))
            self.assertEqual(env['MISE_DOWNLOADS_DIR'], str((cache / 'mise-downloads').resolve()))
            self.assertEqual(env['UV_LINK_MODE'], 'clone')
            self.assertEqual(env['UV_PROJECT_ENVIRONMENT'], str(checkout / '.venv'))
            self.assertEqual(env['CARGO_TARGET_DIR'], str(checkout / '.ci' / 'cargo-target'))
            self.assertEqual(env['HOME'], str(home))
            for key in ('UV_CACHE_DIR', 'npm_config_cache', 'MISE_CACHE_DIR', 'MISE_DOWNLOADS_DIR'):
                path = Path(env[key])
                self.assertFalse(path.is_relative_to(checkout.resolve()))
                self.assertFalse(path.is_relative_to(home.resolve()))
                self.assertNotEqual(path, Path.home() / '.cache' / 'uv')
            with patch.object(ci, 'ROOT', checkout), patch.dict(os.environ, {
                    'HERMES_CI_CACHE_DIR': str(checkout / 'inside')}, clear=False):
                with self.assertRaisesRegex(RuntimeError, 'outside the checkout'):
                    ci.environment(home)
            self.assertFalse((checkout / 'inside').exists())

    def test_clonefile_probes_are_independent_under_concurrent_setup(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            source = cache / 'source'
            dest = cache / 'copy'
            source.write_bytes(b'x')
            supported = sys.platform == 'darwin' and subprocess.run(
                ['cp', '-c', str(source), str(dest)], capture_output=True, check=False,
            ).returncode == 0
            source.unlink()
            dest.unlink(missing_ok=True)
            workers = 64
            ready = Barrier(workers)

            def probe(_):
                ready.wait(timeout=30)
                return ci._clonefile_supported(cache)

            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(probe, range(workers)))
            self.assertEqual(results, [supported] * workers)
            self.assertEqual(list(cache.iterdir()), [])

    def test_unusable_host_download_cache_falls_back_to_checkout_local_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            checkout = base / 'checkout'
            checkout.mkdir()
            personal = base / 'personal'
            stat = Path.stat
            for override in (False, True):
                cache = base / 'host-cache' if override else personal / '.local/state/hermes-ci-downloads'
                cache.mkdir(parents=True, exist_ok=True)
                for cross_volume in (False, True):
                    with self.subTest(override=override, cross_volume=cross_volume):
                        def cache_stat(path, *args, **kwargs):
                            result = stat(path, *args, **kwargs)
                            if cross_volume and path == cache:
                                fields = list(result)
                                fields[2] += 1  # st_dev differs from the checkout's volume.
                                return os.stat_result(fields)
                            return result

                        source = {'PATH': os.defpath}
                        if override:
                            source['HERMES_CI_CACHE_DIR'] = str(cache)
                        with patch.object(ci, 'ROOT', checkout), patch.object(ci, 'STATE', checkout / '.ci'), \
                                patch.dict(os.environ, source, clear=True), patch.object(Path, 'home', return_value=personal), \
                                patch.object(Path, 'stat', cache_stat), \
                                patch.object(ci, '_clonefile_supported', side_effect=lambda path: cross_volume and path == cache), \
                                patch('builtins.print') as log:
                            env = ci.environment(base / 'disposable-home')
                        for key, name in (
                            ('UV_CACHE_DIR', 'uv'), ('npm_config_cache', 'npm'),
                            ('MISE_CACHE_DIR', 'mise'), ('MISE_DOWNLOADS_DIR', 'mise-downloads'),
                        ):
                            self.assertEqual(Path(env[key]), checkout / '.ci/cache' / name)
                            self.assertTrue(Path(env[key]).is_dir())
                        self.assertEqual(env['UV_LINK_MODE'], 'copy')
                        self.assertTrue(any('using checkout-local cache' in str(call) for call in log.call_args_list))

    def test_two_checkouts_share_one_download_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            cache = base / 'shared'
            envs = []
            for name in ('first', 'second'):
                checkout = base / name
                checkout.mkdir()
                with patch.object(ci, 'ROOT', checkout), patch.object(ci, 'STATE', checkout / '.ci'), \
                        patch.object(ci, '_clonefile_supported', return_value=True), \
                        patch.dict(os.environ, {'HERMES_CI_CACHE_DIR': str(cache)}, clear=False):
                    envs.append(ci.environment(base / f'{name}-home'))
            self.assertEqual(envs[0]['UV_CACHE_DIR'], envs[1]['UV_CACHE_DIR'])
            self.assertEqual(envs[0]['npm_config_cache'], envs[1]['npm_config_cache'])
            self.assertEqual(envs[0]['MISE_CACHE_DIR'], envs[1]['MISE_CACHE_DIR'])
            self.assertNotEqual(envs[0]['UV_PROJECT_ENVIRONMENT'], envs[1]['UV_PROJECT_ENVIRONMENT'])
            self.assertNotEqual(envs[0]['CARGO_TARGET_DIR'], envs[1]['CARGO_TARGET_DIR'])
            uv_cache = Path(envs[0]['UV_CACHE_DIR'])

            def cache_bytes() -> int:
                return sum(path.stat().st_size for path in uv_cache.rglob('*') if path.is_file())

            before = cache_bytes()
            (uv_cache / 'first-wheel').write_bytes(b'x' * 4096)
            after_first = cache_bytes()
            self.assertEqual(after_first - before, 4096)
            self.assertEqual(Path(envs[1]['UV_CACHE_DIR']), uv_cache)
            self.assertEqual(cache_bytes(), after_first)

    def test_floor_reclaims_finished_fixture_then_proceeds(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            base = Path(directory)
            repo = base / 'repo'
            finished = repo / '.worktrees' / 'finished'
            busy = repo / '.worktrees' / 'busy'
            outside = base / 'outside-venv'
            outside.mkdir()
            repo.mkdir()
            git_env = clean_git_env()
            git_env.update({
                'GIT_AUTHOR_NAME': 'fixture', 'GIT_AUTHOR_EMAIL': 'fixture@example.invalid',
                'GIT_COMMITTER_NAME': 'fixture', 'GIT_COMMITTER_EMAIL': 'fixture@example.invalid',
            })
            for command in (
                ['git', 'init', '-b', 'main', str(repo)],
                ['git', '-C', str(repo), 'commit', '--allow-empty', '-m', 'fixture'],
                ['git', '-C', str(repo), 'worktree', 'add', '--detach', str(finished)],
                ['git', '-C', str(repo), 'worktree', 'add', '--detach', str(busy)],
            ):
                subprocess.run(command, env=git_env, check=True, capture_output=True)
            for tree, payload in ((finished, b'finished'), (busy, b'busy')):
                (tree / '.ci').mkdir(parents=True)
                (tree / '.ci' / 'blob').write_bytes(payload)
                (tree / 'node_modules').mkdir()
                (tree / 'target').mkdir()
                (tree / 'keep.py').write_text('source\n', encoding='utf-8')
            finished_venv = finished / '.venv'
            finished_venv.symlink_to(outside, target_is_directory=True)
            (busy / '.venv').mkdir()
            script = base / 'safety'
            script.write_text(
                '#!/usr/bin/env python3\n'
                'import json, sys\n'
                'from pathlib import Path\n'
                'worktree = sys.argv[sys.argv.index("--worktree") + 1]\n'
                'report = json.loads(Path(sys.argv[0] + ".json").read_text())\n'
                'report["worktree"] = worktree\n'
                'if Path(worktree).name != "finished":\n'
                '    report["active_cwd"] = True\n'
                '    report["reasons"] = ["a process is running from inside the worktree"]\n'
                'print(json.dumps(report))\n'
                'raise SystemExit(0 if report.get("verdict") == "safe-to-remove" else 10)\n',
                encoding='utf-8',
            )
            script.chmod(0o755)
            (Path(str(script) + '.json')).write_text(
                '{"verdict":"preserve","reasons":["ignored work remains"],'
                '"ignored_entries":[".ci/blob","node_modules/pkg/index.js",".venv/pyvenv.cfg","target/debug/x"],'
                '"dirty_entries":[],"active_cwd":false,"locked":false,"linked_worktree":true,'
                '"integrated_or_patch_equivalent":true,"nested_repos":[],"inbound_live_symlinks":[]}\n',
                encoding='utf-8',
            )
            floor = 1000
            free = iter((floor - 1, floor))
            stack.enter_context(patch.dict(os.environ, {
                'HERMES_WORKTREE_SAFETY': str(script),
                'HERMES_CI_FREE_SPACE_FLOOR_BYTES': str(floor),
            }, clear=False))
            stack.enter_context(patch.object(ci, 'common_repo_root', return_value=repo))
            stack.enter_context(patch.object(ci, 'volume_free_bytes', side_effect=lambda path: next(free)))
            stack.enter_context(patch.object(ci, 'require_tools'))
            stack.enter_context(patch.object(ci, 'provision_npm'))
            stack.enter_context(patch.object(ci, 'pm_setup_phase'))
            stack.enter_context(patch.object(ci, 'python', return_value=sys.executable))
            stack.enter_context(patch.object(ci, 'resolve_local_toolchain'))
            stack.enter_context(patch.object(ci, 'provision_rg'))
            run = stack.enter_context(patch.object(ci, 'run'))
            ci.setup({})
            self.assertFalse((finished / '.ci').exists())
            self.assertFalse((finished / 'node_modules').exists())
            self.assertFalse((finished / 'target').exists())
            self.assertFalse(finished_venv.exists())
            self.assertTrue(outside.is_dir())
            self.assertEqual((finished / 'keep.py').read_text(encoding='utf-8-sig'), 'source\n')
            self.assertTrue((busy / '.ci' / 'blob').is_file())
            self.assertTrue((busy / '.venv').is_dir())
            run.assert_called()

    def test_reclaim_imports_from_bin_path_without_installed_dependencies(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            repo = base / 'repo'
            subprocess.run(['git', 'init', '-b', 'main', str(repo)],
                           env=clean_git_env(), check=True, capture_output=True)
            generated = repo / '.worktrees' / 'finished' / '.ci'
            generated.mkdir(parents=True)
            (generated / 'payload').write_bytes(b'reclaim')
            script = base / 'safety.py'
            script.write_text(
                'print(\'{"reasons":[],"ignored_entries":[],"dirty_entries":[], '
                '"active_cwd":false,"locked":false,"linked_worktree":true,'
                '"integrated_or_patch_equivalent":true,"nested_repos":[],"inbound_live_symlinks":[]}\')\n',
                encoding='utf-8',
            )
            probe = '''
import runpy, sys
from pathlib import Path
from unittest.mock import patch
root, repo, script = map(Path, sys.argv[1:])
# bin/ci calls runpy without adding the checkout to the import path.
sys.path.insert(0, str(root / 'bin'))
assert str(root) not in sys.path
assert 'hermes_cli' not in sys.modules
ci = runpy.run_path(str(root / 'scripts/ci/portable.py'))
reclaim = ci['reclaim_finished_generated_dirs']
original_path = sys.path[:]
with patch.dict(reclaim.__globals__, {
    'common_repo_root': lambda _: repo,
    'worktree_safety_script': lambda: script,
}):
    removed = reclaim()
    assert removed == [str(repo / '.worktrees/finished/.ci')], removed
    assert sys.path == original_path
    # The cached loader and exception path must also restore the caller's path.
    with patch('hermes_ci_worktree_gc.reclaim_finished_generated', side_effect=OSError('fixture')):
        try:
            reclaim()
        except OSError:
            pass
        else:
            raise AssertionError('reclaim errors must propagate')
    assert sys.path == original_path
'''
            result = subprocess.run(
                [sys.executable, '-I', '-S', '-c', probe, str(ci.ROOT), str(repo), str(script)],
                cwd=base, env=clean_git_env(), capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(generated.exists())

    def test_floor_refuses_with_paths_when_nothing_is_reclaimable(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            base = Path(directory)
            repo = base / 'repo'
            finished = repo / '.worktrees' / 'open'
            (finished / '.ci').mkdir(parents=True)
            (finished / '.ci' / 'blob').write_bytes(b'keep')
            script = base / 'safety'
            script.write_text(
                '#!/usr/bin/env python3\n'
                'import json\n'
                'print(json.dumps({"verdict":"preserve","reasons":["a process is running from inside the worktree"],'
                '"ignored_entries":[],"dirty_entries":[],"active_cwd":true,"locked":false,'
                '"linked_worktree":true,"integrated_or_patch_equivalent":true,"nested_repos":[],'
                '"inbound_live_symlinks":[]}))\n'
                'raise SystemExit(10)\n',
                encoding='utf-8',
            )
            script.chmod(0o755)
            floor = 5000
            free = 100
            stack.enter_context(patch.dict(os.environ, {
                'HERMES_WORKTREE_SAFETY': str(script),
                'HERMES_CI_FREE_SPACE_FLOOR_BYTES': str(floor),
            }, clear=False))
            stack.enter_context(patch.object(ci, 'common_repo_root', return_value=repo))
            stack.enter_context(patch.object(ci, 'volume_free_bytes', return_value=free))
            with self.assertRaisesRegex(RuntimeError, 'Refusing CI setup') as caught:
                ci.setup({})
            message = str(caught.exception)
            self.assertIn(f'{free} bytes free', message)
            self.assertIn(f'floor is {floor}', message)
            self.assertIn(f'{floor - free} more bytes required', message)
            for relative in ci.SETUP_GENERATED_RELATIVE:
                self.assertIn(str(ci.ROOT / relative), message)
            self.assertTrue((finished / '.ci' / 'blob').is_file())

    def test_floor_does_nothing_when_free_space_is_above_it(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            repo = Path(directory) / 'repo'
            finished = repo / '.worktrees' / 'finished'
            (finished / '.venv').mkdir(parents=True)
            floor = 1000
            stack.enter_context(patch.dict(os.environ, {
                'HERMES_CI_FREE_SPACE_FLOOR_BYTES': str(floor),
                'HERMES_WORKTREE_SAFETY': str(directory) + '/missing-safety',
            }, clear=False))
            stack.enter_context(patch.object(ci, 'volume_free_bytes', return_value=floor))
            stack.enter_context(patch.object(
                ci, 'reclaim_finished_generated_dirs', side_effect=AssertionError('reclaim on a roomy volume')))
            stack.enter_context(patch.object(ci, 'require_tools'))
            stack.enter_context(patch.object(ci, 'provision_npm'))
            stack.enter_context(patch.object(ci, 'pm_setup_phase'))
            stack.enter_context(patch.object(ci, 'python', return_value=sys.executable))
            stack.enter_context(patch.object(ci, 'resolve_local_toolchain'))
            stack.enter_context(patch.object(ci, 'provision_rg'))
            run = stack.enter_context(patch.object(ci, 'run'))
            ci.setup({})
            self.assertTrue((finished / '.venv').is_dir())
            run.assert_called()

    def test_hosted_runner_skips_the_local_wave_floor(self):
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}, clear=False), \
                patch.object(ci, 'volume_free_bytes', return_value=0), \
                patch.object(ci, 'reclaim_finished_generated_dirs', side_effect=AssertionError('hosted reclaim')):
            os.environ.pop('HERMES_CI_FREE_SPACE_FLOOR_BYTES', None)
            ci.ensure_setup_free_space()


if __name__ == '__main__':
    unittest.main()
