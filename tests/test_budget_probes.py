import datetime as dt
import json
import subprocess
from pathlib import Path

import pytest

from zamu import budget_probes as probes


NOW = dt.datetime(2026, 10, 14, 12, tzinfo=dt.timezone.utc)
CAPTURES = Path(__file__).parent / 'data_budget'


def captured(name):
    return json.loads((CAPTURES / name).read_text())


def test_default_claude_probe_uses_budget_meter_admission(capsys, monkeypatch):
    admit = captured('admit-normal.json')
    check = captured('check-all.json')
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[1] == 'check':
            return subprocess.CompletedProcess(argv, 0, json.dumps(check), '')
        return subprocess.CompletedProcess(argv, admit['exit_code'], json.dumps(admit['data']), '')

    monkeypatch.setattr(probes.subprocess, 'run', run)
    assert probes.main(['claude']) == 0
    assert calls == [(['budget', 'admit', '--json', '--all'],
                      {'capture_output': True, 'text': True, 'timeout': 30})]
    assert json.loads(capsys.readouterr().out) == admit['data']


def test_default_claude_probe_preserves_unknown_meter_verdict(capsys, monkeypatch):
    admit = captured('admit-unknown.json')
    check = captured('check-tessera.json')
    assert check['level'] == 'normal' and check['seven_day']['last_reading_age_s'] >= 0
    def run(argv, **kwargs):
        if argv[1] == 'check':
            return subprocess.CompletedProcess(argv, 0, json.dumps(check), '')
        return subprocess.CompletedProcess(argv, admit['exit_code'], json.dumps(admit['data']), '')
    monkeypatch.setattr(probes.subprocess, 'run', run)
    assert probes.main(['claude']) == admit['exit_code']
    assert json.loads(capsys.readouterr().out)['reason'] == admit['data']['reason']


@pytest.mark.parametrize('name', ['admit-normal.json', 'admit-hold.json', 'admit-unknown.json'])
def test_devenv_admit_exit_codes_are_preserved(name, monkeypatch):
    capture = captured(name)
    monkeypatch.setattr(probes.subprocess, 'run', lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, capture['exit_code'],
                                                    json.dumps(capture['data']), ''))
    assert probes.claude_meter() == (capture['exit_code'], capture['data'])


@pytest.mark.parametrize('rc, admitted', [(0, None), (0, False), (75, True), (2, True), (7, False)])
def test_devenv_admit_inconsistent_exit_and_payload_holds(rc, admitted, monkeypatch):
    monkeypatch.setattr(probes.subprocess, 'run', lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, rc, json.dumps({'admit': admitted}), ''))
    code, data = probes.claude_meter()
    assert code == 75 and 'inconsistent' in data['reason']


def test_devenv_meter_stderr_explains_invalid_json(monkeypatch):
    monkeypatch.setattr(probes.subprocess, 'run', lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, 2, '', 'unrecognized arguments: --all'))
    code, data = probes.claude_meter()
    assert code == 2 and '--all' in data['reason']


def test_divergent_accounts_use_conservative_top_level_verdict(monkeypatch):
    normal = captured('admit-normal.json')['data']['accounts'][1]
    held = captured('admit-hold.json')['data']['accounts'][0]
    aggregate = {'admit': False, 'reason': 'claude-tessera: weekly hold',
                 'accounts': [held, normal]}
    monkeypatch.setattr(probes.subprocess, 'run', lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, 75, json.dumps(aggregate), ''))
    assert probes.claude_meter() == (75, aggregate)


@pytest.mark.parametrize('payload', ['', '[]', 'null'])
def test_devenv_meter_requires_json_object(payload, monkeypatch):
    monkeypatch.setattr(probes.subprocess, 'run', lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, 2, payload, ''))
    code, data = probes.claude_meter()
    assert code == 2 and 'unreadable' in data['reason']


def test_missing_devenv_budget_falls_back_to_calibrated_transcripts(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('HOME', str(tmp_path))
    config = tmp_path / '.config/budget/claude.toml'
    config.parent.mkdir(parents=True)
    projects = tmp_path / 'projects'
    projects.mkdir()
    (projects / 'one.jsonl').write_text(json.dumps({'timestamp': dt.datetime.now(dt.timezone.utc).isoformat(),
        'message': {'id': 'm1', 'model': 'claude-haiku', 'usage': {'input_tokens': 10}}}) + '\n')
    config.write_text(f'allowance = 100\nprojects = "{projects}"\n')
    monkeypatch.setattr(probes.subprocess, 'run', lambda argv, **kwargs: (_ for _ in ()).throw(
        FileNotFoundError('budget')))
    assert probes.main(['claude']) == 0
    assert json.loads(capsys.readouterr().out)['estimate'] is True


def rollout(root, limits):
    root.mkdir(exist_ok=True)
    (root / 'one.jsonl').write_text(json.dumps({'payload': {'rate_limits': limits}}) + '\n')


@pytest.mark.parametrize('limits, expected', [
    ({'primary': {'used_percent': 20, 'resets_at': NOW.timestamp() + 3600}}, 0),
    ({'primary': {'used_percent': 70, 'resets_at': NOW.timestamp() + 3600}}, 75),
    ({'rate_limit_reached_type': 'primary'}, 75),
])
def test_codex_quota_guard(tmp_path, limits, expected):
    rollout(tmp_path, limits)
    assert probes.codex(tmp_path, 60, NOW)[0] == expected


def test_codex_missing_rollout_is_unknown(tmp_path):
    assert probes.codex(tmp_path, 60, NOW)[0] == 2


def test_codex_searches_past_newer_rollout_without_limits(tmp_path):
    rollout(tmp_path, {'primary': {'used_percent': 70,
                                    'resets_at': NOW.timestamp() + 3600}})
    newer = tmp_path / 'newer.jsonl'
    newer.write_text('{"payload":{"token_count":{}}}\n')
    import os
    os.utime(tmp_path / 'one.jsonl', (NOW.timestamp() - 1, NOW.timestamp() - 1))
    os.utime(newer, (NOW.timestamp() + 1, NOW.timestamp() + 1))
    assert probes.codex(tmp_path, 60, NOW)[0] == 75


@pytest.mark.parametrize('remaining, expected', [(10, 0), (2, 75), (None, 2)])
def test_openrouter_remaining_credit(tmp_path, remaining, expected):
    def get(path, key):
        if remaining is None:
            raise OSError('offline')
        return {'data': {'limit': 20, 'limit_remaining': remaining}}
    assert probes.openrouter(5, key='test', get=get)[0] == expected


def test_openrouter_unlimited_key_uses_credits():
    paths = []
    def get(path, key):
        paths.append(path)
        return {'data': {'limit': None}} if path == '/key' else {
            'data': {'total_credits': 12, 'total_usage': 9}}
    assert probes.openrouter(5, key='test', get=get)[0] == 75
    assert paths == ['/key', '/credits']


@pytest.mark.parametrize('tokens, expected', [(10, 0), (100, 75)])
def test_claude_estimate_counts_message_once(tmp_path, tokens, expected):
    root = tmp_path / 'projects'
    root.mkdir()
    row = {'timestamp': NOW.isoformat(), 'message': {'id': 'm1', 'model': 'claude-haiku',
           'usage': {'input_tokens': tokens, 'output_tokens': 0}}}
    (root / 'session.jsonl').write_text(json.dumps(row) + '\n' + json.dumps(row) + '\n')
    assert probes.claude(root, 85, 100, NOW)[0] == expected


def test_claude_missing_transcripts_is_unknown(tmp_path):
    assert probes.claude(tmp_path / 'missing', 85, 100, NOW)[0] == 2


def test_claude_calibration_saves_allowance(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('HOME', str(tmp_path))
    root = tmp_path / 'projects'
    root.mkdir()
    row = {'timestamp': dt.datetime.now(dt.timezone.utc).isoformat(),
           'message': {'id': 'm1', 'model': 'claude-haiku',
                       'usage': {'input_tokens': 100, 'output_tokens': 0}}}
    (root / 'session.jsonl').write_text(json.dumps(row) + '\n')
    assert probes.main(['claude', '--projects', str(root), 'calibrate', '50']) == 0
    assert '"estimate": true' in capsys.readouterr().out
    assert 'allowance = 200.0' in (tmp_path / '.config/budget/claude.toml').read_text()
