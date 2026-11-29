#!/usr/bin/env python3
"""Nightly qualification: every job green, or red only on registered, unexpired known flakes.

Behavior tests: scripts/ci/tests/test_qualify_nightly.py

Inputs:
  NEEDS_JSON            ``toJSON(needs)`` of the qualification job.
  EXPECTED_ARTIFACTS    JSON ``{need: [artifact suffix, ...]}``: the outcome artifacts each
                        flake-tolerant need must have uploaded, one per job or matrix entry.
                        A need absent from this map (desktop-core) has no pytest outcomes and
                        must succeed outright.
  --artifacts DIR       ``actions/download-artifact`` output, one ``nightly-outcomes-<suffix>``
                        directory per artifact.
  --registry FILE       ``.github/known-flakes.json``.

Each artifact holds what ``scripts/ci/portable.py`` wrote for its job (``summary.json``,
``exit.json``) plus ``job.json`` from the workflow: the outcome of the ``./bin/ci`` step and
of any step after it. A failed artifact is tolerated only when the ``./bin/ci`` step ran and
failed, the profile ran to completion with exit 1, every step after it passed, every failed
CI step was explained entirely by named pytest failures (see ``portable.clean_test_failure``),
and every one of those node IDs is in the registry with an owner task and an ``expires`` date
after today (UTC; the date is exclusive, see maintenance/gate-flake-quarantine.md).
Everything else fails closed: a cancelled, skipped or missing job,
a missing or unreadable artifact, an unreadable or invalid registry.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import uuid
from pathlib import Path

ARTIFACT_PREFIX = 'nightly-outcomes-'
PASSING_STEP_OUTCOMES = {'success', 'skipped'}


class RegistryError(ValueError):
    pass


def normalize(test_id: str) -> str:
    return test_id.strip().replace('\\', '/')


def load_registry(path: Path) -> dict[str, dict]:
    """``{normalized test_id: entry}``. Any unreadable or malformed entry invalidates the whole file."""
    try:
        entries = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as error:
        raise RegistryError(f'{path}: unreadable ({error})') from error
    if not isinstance(entries, list):
        raise RegistryError(f'{path}: expected a JSON list')
    registry = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise RegistryError(f'{path}[{index}]: expected an object')
        for key in ('test_id', 'owner_task', 'reason', 'expires'):
            if not isinstance(entry.get(key), str) or not entry[key].strip():
                raise RegistryError(f'{path}[{index}]: missing or empty {key!r}')
        try:
            dt.date.fromisoformat(entry['expires'])
        except ValueError as error:
            raise RegistryError(f'{path}[{index}]: expires {entry["expires"]!r} is not YYYY-MM-DD') from error
        try:
            owner_ok = str(uuid.UUID(entry['owner_task'])) == entry['owner_task']
        except ValueError:
            owner_ok = False
        if not owner_ok:
            raise RegistryError(f'{path}[{index}]: owner_task {entry["owner_task"]!r} is not a lowercase task UUID')
        test_id = normalize(entry['test_id'])
        if test_id in registry:
            raise RegistryError(f'{path}[{index}]: duplicate test_id {test_id!r}')
        registry[test_id] = entry
    return registry


def read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return None


def judge_artifact(directory: Path, registry: dict[str, dict], today: dt.date) -> tuple[bool, list[str]]:
    """(tolerated, report lines) for one job's outcome artifact."""
    name = directory.name.removeprefix(ARTIFACT_PREFIX)
    if not directory.is_dir():
        return False, [f'RED {name}: outcome artifact missing']
    job = read_json(directory / 'job.json')
    if not isinstance(job, dict):
        return False, [f'RED {name}: job.json missing or unreadable']
    post = job.get('post', [])
    if not isinstance(post, list) or any(outcome not in PASSING_STEP_OUTCOMES for outcome in post):
        return False, [f'RED {name}: a step after ./bin/ci did not pass: {post!r}']
    if job.get('ci') == 'success':
        return True, [f'ok {name}']
    if job.get('ci') != 'failure':
        return False, [f'RED {name}: the ./bin/ci step did not run to a result (outcome {job.get("ci")!r})']
    exit_record = read_json(directory / 'exit.json')
    if not isinstance(exit_record, dict) or exit_record.get('exit') != 1:
        return False, [f'RED {name}: the CI profile did not complete (exit.json {exit_record!r})']
    summary = read_json(directory / 'summary.json')
    steps = summary.get('failed_steps') if isinstance(summary, dict) else None
    if not isinstance(steps, list) or not steps or summary.get('passed') is not False:
        return False, [f'RED {name}: summary.json missing, unreadable or names no failed step']
    lines, tolerated = [], True
    for step in steps:
        if not isinstance(step, dict) or step.get('clean') is not True or not step.get('failed_ids'):
            label = step.get('name') if isinstance(step, dict) else step
            lines.append(f'RED {name}: step {label!r} failed for a reason other than named test failures')
            tolerated = False
            continue
        for raw in step['failed_ids']:
            test_id = normalize(str(raw))
            entry = registry.get(test_id)
            if entry is None:
                lines.append(f'RED {name}: {test_id} is not a registered known flake')
                tolerated = False
            elif dt.date.fromisoformat(entry['expires']) <= today:
                lines.append(f'RED {name}: {test_id} known-flake entry expired {entry["expires"]} '
                             f'(owner task {entry["owner_task"]})')
                tolerated = False
            else:
                lines.append(f'::warning::Tolerated known flake in {name}: {test_id} '
                             f'(owner task {entry["owner_task"]}, expires {entry["expires"]})')
    return tolerated, lines


def qualify(needs: dict, expected: dict[str, list[str]], artifacts: Path, registry_path: Path,
            today: dt.date) -> tuple[bool, list[str]]:
    lines: list[str] = []
    if not needs:
        return False, ['RED: no nightly jobs reported']
    missing = sorted(set(expected) - set(needs))
    if missing:
        return False, [f'RED: expected nightly jobs missing from needs: {", ".join(missing)}']
    results = {name: (job or {}).get('result') for name, job in needs.items()}
    lines.append(f'job results: {results}')
    failed = [name for name, result in results.items() if result != 'success']
    if not failed:
        return True, lines
    ok = True
    registry: dict[str, dict] | None = None
    for name in failed:
        result = results[name]
        if result != 'failure' or name not in expected:
            lines.append(f'RED {name}: result {result!r} cannot be a known flake')
            ok = False
            continue
        if registry is None:
            try:
                registry = load_registry(registry_path)
            except RegistryError as error:
                lines.append(f'::error::Known-flake registry is unusable, failing closed: {error}')
                return False, lines
        for suffix in expected[name]:
            tolerated, report = judge_artifact(artifacts / f'{ARTIFACT_PREFIX}{suffix}', registry, today)
            lines.extend(report)
            ok = ok and tolerated
    return ok, lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--artifacts', type=Path, required=True)
    parser.add_argument('--registry', type=Path, required=True)
    parser.add_argument('--today', type=dt.date.fromisoformat,
                        default=dt.datetime.now(dt.UTC).date())
    args = parser.parse_args(argv)
    try:
        needs = json.loads(os.environ['NEEDS_JSON'])
        expected = json.loads(os.environ['EXPECTED_ARTIFACTS'])
    except (KeyError, ValueError) as error:
        print(f'::error::qualification inputs unreadable: {error}')
        return 1
    if not isinstance(needs, dict) or not isinstance(expected, dict):
        print('::error::NEEDS_JSON and EXPECTED_ARTIFACTS must be JSON objects')
        return 1
    ok, lines = qualify(needs, expected, args.artifacts, args.registry, args.today)
    for line in lines:
        print(line)
    print('QUALIFIED' if ok else 'NOT QUALIFIED')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
