"""The review lane force-loads ``kanban.review_skill``, not a hard-coded skill name.

A profile that opted out of bundled skills (``.no-bundled-skills``) has no ``sdlc-review`` to load,
so a review lane hard-wired to it refused every review run with ``kanban_skills_unavailable``. With
``kanban.review_skill`` naming the profile's own reviewer, the lane loads that skill and never asks
for the bundled one.
"""
import json
from contextlib import closing
from types import SimpleNamespace


class RecordingAgent:
    """The two things ``_run_task_turns`` reads from a worker agent."""

    session_id = 'local-review-lane-test'

    def __init__(self):
        self.prompts = []

    def run_conversation(self, prompt, conversation_history=None, turn_author=None):
        self.prompts.append(prompt)
        return {'final_response': 'reviewed', 'completed': True, 'messages': []}


def _write_skill(home, name):
    skill = home / 'skills' / 'own' / name
    skill.mkdir(parents=True)
    (skill / 'SKILL.md').write_text(
        f'---\nname: {name}\ndescription: Operator-owned reviewer.\n---\n\n# {name}\n\nReview the handoff.\n',
        encoding='utf-8')


def _isolate_home(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    monkeypatch.delenv('HERMES_DELEGATED_CHILD', raising=False)


def _review_context(tmp_path, monkeypatch, config):
    """A real board with a run claimed from the review column, and the policy its worker receives."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect
    from gateway.session_contract import SessionActor
    from gateway.session_kanban import build_kanban_policy
    _isolate_home(tmp_path, monkeypatch)
    monkeypatch.setattr('hermes_cli.profiles.resolve_profile_env',
                        lambda name: str(tmp_path) if name == 'default' else str(tmp_path / name))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    kb.create_board('owned')
    with closing(connect(board='owned')) as conn:
        task_id = kb.create_task(conn, title='Review lane skill', body='Acceptance: review', assignee='default',
                                 workspace_kind='dir', workspace_path=str(workspace))
        kb.recompute_ready(conn)
        claimed = kb.claim_task(conn, task_id)
        assert kb.request_review(conn, task_id, summary='ready', expected_run_id=claimed.current_run_id)
        claimed = kb.claim_review_task(conn, task_id)
    actor = SessionActor('owner', str(tmp_path), frozenset({'session:create'}), 'transport')
    connection = SimpleNamespace(authority=SimpleNamespace(profile_id=str(tmp_path)), actor=actor, native_owner=True)
    params = dict(board='owned', task_id=claimed.id, run_id=claimed.current_run_id, claim_lock=claimed.claim_lock)
    base = {'model': {'default': 'loop-model', 'provider': 'custom'},
            'platform_toolsets': {'cli': ['terminal', 'file']}, 'agent': {'coding_context': 'focus'}}
    policy, _secrets = build_kanban_policy(connection, params, {**base, **config})
    return json.loads(policy.kanban_json)


def test_review_lane_loads_the_configured_review_skill_without_bundled_skills(tmp_path, monkeypatch):
    """``.no-bundled-skills`` plus ``kanban.review_skill: review``: the reviewer's first prompt
    carries the operator's ``review`` skill, and nothing ever asks for ``sdlc-review``."""
    from agent import skill_commands
    from gateway.session_kanban import _run_task_turns
    from tools.skills_sync import sync_skills
    _isolate_home(tmp_path, monkeypatch)
    (tmp_path / '.no-bundled-skills').touch()
    assert sync_skills(quiet=True).get('skipped_opt_out') is True
    assert not list((tmp_path / 'skills').rglob('sdlc-review/SKILL.md'))
    _write_skill(tmp_path, 'review')
    context = _review_context(tmp_path, monkeypatch, {'kanban': {'review_skill': 'review'}})
    assert context['skills'] == ['review'], context['skills']
    requested = []
    real_preload = skill_commands.build_preloaded_skills_prompt

    def recording_preload(names, **kwargs):
        requested.extend(names)
        return real_preload(names, **kwargs)

    monkeypatch.setattr(skill_commands, 'build_preloaded_skills_prompt', recording_preload)
    agent = RecordingAgent()
    result = _run_task_turns(agent, {'text': 'work kanban task t_owned'}, [], context)
    assert result['final_response'] == 'reviewed'
    assert requested == ['review']
    assert agent.prompts and '"review"' in agent.prompts[0], agent.prompts[:1]
    assert 'sdlc-review' not in agent.prompts[0]


def test_review_lane_defaults_to_sdlc_review(tmp_path, monkeypatch):
    """Without the key the lane keeps the bundled reviewer."""
    assert _review_context(tmp_path, monkeypatch, {})['skills'] == ['sdlc-review']


def test_blank_review_skill_falls_back_to_sdlc_review(tmp_path, monkeypatch):
    context = _review_context(tmp_path, monkeypatch, {'kanban': {'review_skill': '  '}})
    assert context['skills'] == ['sdlc-review']
