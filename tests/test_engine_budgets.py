"""Budget readings govern engine choice without turning an unreadable probe into zero use."""

import datetime as dt
import json
from pathlib import Path

import pytest

from zamu import budgets, cli, engine, render, store, watch
from zamu import config
from zamu.config import Config, ModelSpec
from zamu.plan import parse


NOW = dt.datetime(2026, 10, 14, 12, tzinfo=dt.timezone.utc)
CAPTURES = Path(__file__).parent / 'data_budget'


def setup(tmp_path):
    plan = parse('[plan]\nautolaunch=true\n[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\n'
                 'oracle="manual"\nengine=["codex", "claude"]\n',
                 tmp_path / 'plan.toml')
    cfg = Config(engines={'codex': ('codex',), 'claude': ('claude',)},
                 budgets={'codex': ('probe', 'codex'), 'claude': ('probe', 'claude')})
    return plan, cfg


def test_preference_falls_through_a_refused_budget(tmp_path, monkeypatch):
    plan, cfg = setup(tmp_path)
    monkeypatch.setattr('zamu.launch.worktree_exists', lambda p: True)
    seen = []

    def run(argv):
        seen.append(tuple(argv))
        if argv == ['probe', 'codex']:
            return 75, json.dumps({'figure': '61%', 'used_pct': 61}), ''
        return 0, json.dumps({'figure': '20%', 'used_pct': 20}), ''

    w = engine.World(run=run, now=lambda: NOW)
    assert engine.ready_to_fill(plan, tmp_path, cfg, w) == ['a']
    (launch,) = engine.prepare(plan, tmp_path, cfg, w, ['a'])
    assert launch.engine == 'claude'
    assert ('probe', 'codex') in seen


def test_unknown_first_engine_yields_to_a_known_admission(tmp_path, monkeypatch):
    plan, cfg = setup(tmp_path)
    monkeypatch.setattr('zamu.launch.worktree_exists', lambda p: True)
    w = engine.World(run=lambda a: (2, '{}', 'offline') if a[-1] == 'codex' else
                     (0, '{}', ''), now=lambda: NOW)
    (launch,) = engine.prepare(plan, tmp_path, cfg, w, ['a'])
    assert launch.engine == 'claude'


def test_unknown_budget_only_wins_when_no_engine_admits(tmp_path, monkeypatch):
    plan, cfg = setup(tmp_path)
    monkeypatch.setattr('zamu.launch.worktree_exists', lambda p: True)
    w = engine.World(run=lambda a: (2, '', 'unreadable') if a[-1] == 'codex' else
                     (75, '{}', ''), now=lambda: NOW)
    (launch,) = engine.prepare(plan, tmp_path, cfg, w, ['a'])
    assert launch.engine == 'codex'


def test_all_refused_budgets_leave_item_ready_with_reason(tmp_path):
    plan, cfg = setup(tmp_path)
    w = engine.World(run=lambda a: (75, json.dumps({'figure': 'spent'}), ''), now=lambda: NOW)
    assert engine.ready_to_fill(plan, tmp_path, cfg, w) == []
    board = render.board(plan, store.read(tmp_path), cfg, NOW)
    assert 'a (ready, waits for budget (codex, claude))' in board


def test_box_unknown_still_uses_count_cap(tmp_path):
    plan, _ = setup(tmp_path)
    cfg = Config(admission=('headroom',))
    w = engine.World(run=lambda a: (2, '', 'failed'), now=lambda: NOW)
    assert engine.ready_to_fill(plan, tmp_path, cfg, w) == ['a']


def test_commit_records_selected_engine_and_rechecks_budget(tmp_path, monkeypatch):
    plan, cfg = setup(tmp_path)
    monkeypatch.setattr('zamu.launch.worktree_exists', lambda p: True)
    monkeypatch.setattr('zamu.launch.execute', lambda ln, run: {'pane': '%1'})
    verdict = {'codex': 75, 'claude': 0}

    def run(argv):
        return verdict[argv[-1]], '{}', ''

    w = engine.World(run=run, now=lambda: NOW)
    (launch,) = engine.prepare(plan, tmp_path, cfg, w, ['a'])
    assert launch.engine == 'claude'
    verdict['claude'] = 75
    import pytest
    with pytest.raises(engine.BusyError):
        engine.commit_launch(plan, tmp_path, cfg, w, launch)
    verdict['claude'] = 0
    engine.commit_launch(plan, tmp_path, cfg, w, launch)
    assert store.read(tmp_path)['items']['a']['engine'] == 'claude'


def test_relaunch_keeps_recorded_model_when_box_mapping_changes(tmp_path, monkeypatch):
    plan = parse('[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\n'
                 'oracle="manual"\ntier="deep"\n', tmp_path / 'plan.toml')
    cfg = Config()
    with store.transaction(tmp_path) as doc:
        doc['items']['a'] = {'state': 'running', 'worker': 'dead', 'session': 's1',
                             'engine': 'claude', 'tier': 'deep', 'model': 'fable',
                             'reasoning_effort': '', 'worktree': '/r/.worktrees/a'}
    monkeypatch.setattr('zamu.launch.worktree_exists', lambda p: True)
    (launch,) = engine.prepare(plan, tmp_path, cfg, engine.World(), ['a'], relaunch=True)
    assert (launch.tier, launch.model) == ('deep', 'fable')
    assert ('--model', 'fable') in [s.argv[i:i + 2] for s in launch.steps for i in range(len(s.argv))]


def test_relaunch_of_pre_model_worker_keeps_engine_default(tmp_path, monkeypatch):
    plan = parse('[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\n'
                 'oracle="manual"\ntier="deep"\n', tmp_path / 'plan.toml')
    cfg = Config(models={'claude': {'deep': ModelSpec('fable')}})
    with store.transaction(tmp_path) as doc:
        doc['items']['a'] = {'state': 'running', 'worker': 'dead', 'session': 's1',
                             'engine': 'claude', 'worktree': '/r/.worktrees/a'}
    monkeypatch.setattr('zamu.launch.worktree_exists', lambda p: True)
    (launch,) = engine.prepare(plan, tmp_path, cfg, engine.World(), ['a'], relaunch=True)
    assert (launch.tier, launch.model) == ('', '')
    assert '--model' not in launch.steps[-1].argv


def test_missing_default_box_config_remains_optional(tmp_path, monkeypatch):
    monkeypatch.delenv('ZAMU_CONFIG')
    monkeypatch.delenv('FOREMAN_CONFIG', raising=False)
    monkeypatch.setattr(config, 'config_path', lambda: tmp_path / 'absent.toml')
    assert config.load().engines['claude'] == ('claude',)


def test_box_model_id_with_nul_is_refused(tmp_path):
    config.config_path().write_text('[models.claude]\ndeep = "\\u0000"\n')
    with pytest.raises(config.ConfigError, match="NUL"):
        config.load()


def test_box_reasoning_effort_with_nul_is_refused(tmp_path):
    config.config_path().write_text('[models.codex.deep]\nmodel="gpt-6"\nreasoning_effort="\\u0000"\n')
    with pytest.raises(config.ConfigError, match="NUL"):
        config.load()


def test_show_uses_planned_model_after_launch_is_no_longer_live(tmp_path):
    plan = parse('[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\n'
                 'oracle="manual"\ntier="deep"\n', tmp_path / 'plan.toml')
    cfg = Config(models={'claude': {'deep': ModelSpec('fable')}})
    rec = {'state': 'done', 'worker': 'dead', 'engine': 'claude', 'tier': 'light',
           'model': 'sonnet', 'reasoning_effort': ''}
    doc = {'items': {'a': rec}}
    assert 'tier deep, model fable' in render.show(plan, doc, 'a', [], cfg)
    rec.update(state='running', worker='live')
    assert 'tier light, model sonnet' in render.show(plan, doc, 'a', [], cfg)
    rec['worker'] = 'dead'
    assert 'tier deep, model fable' in render.show(plan, doc, 'a', [], cfg)
    rec.clear()
    rec.update(state='running', worker='live', engine='claude')  # pre-feature live launch
    assert 'tier default, model default' in render.show(plan, doc, 'a', [], cfg)


def test_cap_holder_is_named_on_board_and_launch(tmp_path):
    plan = parse('[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
                 '[items.b]\ntitle="B"\nkind="build"\nrepo="/r"\noracle="manual"\n',
                 tmp_path / 'plan.toml')
    cfg = Config(engine_caps={'claude': 1})
    with store.transaction(tmp_path) as doc:
        doc['items']['a'] = {'state': 'running', 'worker': 'live', 'session': 's1',
                             'engine': 'claude'}
    board = render.board(plan, store.read(tmp_path), cfg, NOW)
    assert 'b: claude cap 1 held by a' in board
    assert 'b (ready, waits for engine: claude: cap 1 reached)' in board


def test_budget_tradeoff_is_one_ask_until_admission_returns(tmp_path):
    plan, cfg = setup(tmp_path)
    asks = []

    class Coord:
        def ask_add(self, repo, tag, kind, message):
            asks.append((tag, message))
            return True, 'filed'

    w = engine.World(coord=Coord(), now=lambda: NOW, cwd=lambda: '/r')
    doc = store.empty()
    spent = {e: {'verdict': 'not-now', 'data': {'figure': 'spent',
             'resets_at': (NOW + dt.timedelta(days=1)).isoformat()}} for e in cfg.budgets}
    engine._budget_episode(plan, tmp_path, doc, cfg, w, NOW, spent)
    assert not asks
    later = NOW + dt.timedelta(minutes=61)
    engine._budget_episode(plan, tmp_path, doc, cfg, w, later, spent)
    assert len(asks) == 1 and 'a (codex, claude)' in asks[0][1]
    engine._budget_episode(plan, tmp_path, doc, cfg, w, later, spent)
    assert len(asks) == 1
    doc['admission'] = {'ok': False, 'why': 'busy'}
    engine._budget_episode(plan, tmp_path, doc, cfg, w, later, spent)
    doc.pop('admission')
    engine._budget_episode(plan, tmp_path, doc, cfg, w, later, spent)
    assert len(asks) == 1
    recovered = {**spent, 'codex': {'verdict': 'admit', 'data': {}}}
    engine._budget_episode(plan, tmp_path, doc, cfg, w, later, recovered)
    engine._budget_episode(plan, tmp_path, doc, cfg, w, later, spent)
    engine._budget_episode(plan, tmp_path, doc, cfg, w, later + dt.timedelta(minutes=61), spent)
    assert len(asks) == 2 and asks[0][0] != asks[1][0]


def test_budget_tradeoff_waits_for_autolaunch_and_plan_admit(tmp_path):
    plan, cfg = setup(tmp_path)
    asks = []

    class Coord:
        def ask_add(self, *args):
            asks.append(args)
            return True, 'filed'

    w = engine.World(coord=Coord(), now=lambda: NOW, cwd=lambda: '/r')
    doc = store.empty()
    spent = {e: {'verdict': 'not-now', 'data': {'figure': 'spent'}} for e in cfg.budgets}
    paused = parse('[plan]\nautolaunch=false\n[items.a]\ntitle="A"\nkind="build"\n'
                   'repo="/r"\noracle="manual"\nengine=["codex", "claude"]\n',
                   tmp_path / 'plan.toml')
    engine._budget_episode(paused, tmp_path, doc, cfg, w, NOW, spent)
    later = NOW + dt.timedelta(minutes=61)
    engine._budget_episode(paused, tmp_path, doc, cfg, w, later, spent)
    assert asks == []
    held = parse('[plan]\nautolaunch=true\nadmit=["plan-hook"]\n[items.a]\n'
                 'title="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
                 'engine=["codex", "claude"]\n', tmp_path / 'plan.toml')
    doc['admit'] = {'argv': ['plan-hook'], 'verdict': 'held', 'reason': 'hours'}
    engine._budget_episode(held, tmp_path, doc, cfg, w, later, spent)
    assert asks == []
    doc.pop('admit')
    engine._budget_episode(plan, tmp_path, doc, cfg, w, later, spent)
    assert len(asks) == 1


def test_full_machine_does_not_start_budget_tradeoff_episode(tmp_path):
    plan = parse('[plan]\nautolaunch=true\n[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
                 '[items.b]\ntitle="B"\nkind="build"\nrepo="/r"\noracle="manual"\n'
                 'engine=["codex", "claude"]\n', tmp_path / 'plan.toml')
    _old_plan, base_cfg = setup(tmp_path)
    cfg = Config(max_workers=1, engines=base_cfg.engines, budgets=base_cfg.budgets)
    doc = store.empty()
    doc['items']['a'] = {'state': 'running', 'worker': 'live', 'session': 's1',
                         'engine': 'claude'}
    readings = {e: {'verdict': 'not-now', 'data': {}} for e in cfg.budgets}
    assert engine.budget_waiting(plan, doc, cfg, readings) == []


def test_busy_box_does_not_start_budget_tradeoff_episode(tmp_path):
    plan, cfg = setup(tmp_path)
    assert plan.autolaunch
    doc = store.empty()
    doc['admission'] = {'ok': False, 'why': 'memory pressure'}
    readings = {e: {'verdict': 'not-now', 'data': {}} for e in cfg.budgets}
    assert engine.budget_waiting(plan, doc, cfg, readings) == []


@pytest.mark.parametrize('hold', ['busy', 'slots', 'engine_cap'])
def test_load_only_tick_preserves_budget_wait_age(tmp_path, hold):
    plan = parse('[plan]\nautolaunch=true\n[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
                 '[items.b]\ntitle="B"\nkind="build"\nrepo="/r"\noracle="manual"\n',
                 tmp_path / 'plan.toml')
    cfg = Config(max_workers=1 if hold == 'slots' else 3,
                 engine_caps={'claude': 1} if hold == 'engine_cap' else {},
                 budgets={'claude': ('probe',)})
    doc = store.empty()
    doc['items']['b'] = {'state': 'done'}
    asks = []

    class Coord:
        def ask_add(self, *args):
            asks.append(args)
            return True, 'filed'

    w = engine.World(coord=Coord(), now=lambda: NOW, cwd=lambda: '/r')
    spent = {'claude': {'verdict': 'not-now', 'data': {
        'figure': 'spent', 'resets_at': (NOW + dt.timedelta(days=1)).isoformat()}}}
    engine._budget_episode(plan, tmp_path, doc, cfg, w, NOW, spent)
    if hold == 'busy':
        doc['admission'] = {'ok': False, 'why': 'busy'}
    else:
        doc['items']['b'] = {'state': 'running', 'engine': 'claude',
                             'worker': 'live', 'session': 's1'}
    engine._budget_episode(plan, tmp_path, doc, cfg, w, NOW + dt.timedelta(minutes=30), spent)
    doc.pop('admission', None)
    doc['items']['b'] = {'state': 'done'}
    engine._budget_episode(plan, tmp_path, doc, cfg, w, NOW + dt.timedelta(minutes=61), spent)
    assert len(asks) == 1


def test_shared_account_command_is_probed_once_and_cached(tmp_path):
    calls = []
    cfg = Config(budgets={'codex': ('probe',), 'codex_fast': ('probe',)})
    def run(argv):
        calls.append(argv)
        return 0, '{"figure":"20%"}', ''
    readings = budgets.refresh(cfg, NOW, run)
    assert readings['codex'] == readings['codex_fast']
    budgets.refresh(cfg, NOW + dt.timedelta(minutes=1), run)
    assert calls == [['probe']]


def test_unknown_claude_meter_is_reprobed_after_one_minute(tmp_path):
    admit = json.loads((CAPTURES / 'admit-all.json').read_text())
    unknown = {'admit': None, 'reason': 'claude-tessera: no current weekly reading (budget-statusline has not logged one)'}
    answers = [(2, json.dumps(unknown), ''), (0, json.dumps(admit), '')]
    cfg = Config(budgets={'claude': ('budget', 'admit', '--json', '--all')})
    first = budgets.refresh(cfg, NOW, lambda argv: answers.pop(0))
    assert first['claude']['verdict'] == 'unknown'
    second = budgets.refresh(cfg, NOW + dt.timedelta(seconds=59), lambda argv: answers.pop(0))
    assert second['claude']['verdict'] == 'unknown' and len(answers) == 1
    forced = budgets.refresh(cfg, NOW + dt.timedelta(seconds=59), lambda argv: answers.pop(0), force=True)
    assert forced['claude']['verdict'] == 'unknown' and len(answers) == 1
    second = budgets.refresh(cfg, NOW + dt.timedelta(seconds=60), lambda argv: answers.pop(0))
    assert second['claude']['verdict'] == 'admit'
    assert second['claude']['data'] == admit
    assert answers == []


def test_other_unknown_probes_keep_the_normal_refresh_interval(tmp_path):
    calls = []
    cfg = Config(budgets={'openrouter': ('budget', 'openrouter')})
    def run(argv):
        calls.append(argv)
        return 2, '{"reason":"offline"}', ''
    budgets.refresh(cfg, NOW, run)
    budgets.refresh(cfg, NOW + dt.timedelta(minutes=1), run)
    assert calls == [['budget', 'openrouter']]


def test_divergent_accounts_hold_claude_from_top_level_admission():
    normal = json.loads((CAPTURES / 'admit-normal.json').read_text())['data']['accounts'][1]
    held = json.loads((CAPTURES / 'admit-hold.json').read_text())['data']['accounts'][0]
    data = {'admit': False, 'reason': 'claude-tessera is held', 'accounts': [held, normal]}
    reading = budgets.probe(('budget', 'admit', '--json', '--all'),
                            lambda argv: (75, json.dumps(data), ''))
    cfg = Config(budgets={'claude': ('budget', 'admit', '--json', '--all')})
    assert reading['verdict'] == 'not-now'
    assert budgets.choice(('claude',), cfg, {}, {'claude': reading})[0] is None


@pytest.mark.parametrize('other_admit, top_verdict', [(None, 'unknown'), (False, 'not-now')])
def test_plan_ignores_other_claude_accounts_held_or_unknown(tmp_path, monkeypatch,
                                                             other_admit, top_verdict):
    plan = parse('[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
                 'engine="claude"\nclaude_config_dir="/home/test/.claude"\n',
                 tmp_path / 'plan.toml')
    cfg = Config(engines={'claude': ('claude-acct',)}, budgets={'claude': budgets.CLAUDE_METER})
    normal = {'account': 'claude', 'admit': True, 'reason': 'weekly 11%',
              'used_pct': 11, 'resets_at': '2026-12-09T16:00:00+00:00'}
    other = {'account': 'claude-tessera', 'admit': other_admit, 'reason': 'no weekly reading'}
    raw = {'claude': {'verdict': top_verdict, 'data': {'admit': other_admit,
           'reason': 'claude-tessera: no weekly reading', 'accounts': [other, normal]}}}
    monkeypatch.setattr(budgets, 'refresh', lambda *args, **kwargs: raw)
    monkeypatch.setattr(budgets, 'read', lambda: raw)
    w = engine.World(now=lambda: NOW)
    assert engine.ready_to_fill(plan, tmp_path, cfg, w) == ['a']
    summary = render.summary(plan, store.read(tmp_path), cfg, NOW)
    assert not any('budget unknown' in line for line in summary['attention'])
    assert summary['budgets']['claude']['verdict'] == 'admit'
    assert [a['account'] for a in summary['budgets']['claude']['data']['accounts']] == ['claude']


def test_plan_used_account_without_reading_is_unknown(tmp_path, monkeypatch):
    plan = parse('[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
                 'engine="claude"\nclaude_config_dir="/home/test/.claude-tessera"\n',
                 tmp_path / 'plan.toml')
    cfg = Config(engines={'claude': ('claude-acct',)}, budgets={'claude': budgets.CLAUDE_METER})
    raw = {'claude': {'verdict': 'admit', 'data': {'admit': True, 'accounts': [
           {'account': 'claude', 'admit': True, 'reason': 'weekly 11%'}]}}}
    monkeypatch.setattr(budgets, 'read', lambda: raw)
    summary = render.summary(plan, store.read(tmp_path), cfg, NOW)
    assert summary['budgets']['claude']['verdict'] == 'unknown'
    assert any('claude-tessera' in line and 'budget unknown' in line
               for line in summary['attention'])


def test_plan_omits_budget_for_unused_engine(tmp_path, monkeypatch):
    plan = parse('[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
                 'engine="codex"\n[items.b]\ntitle="B"\nkind="build"\nrepo="/r"\n'
                 'oracle="manual"\nengine="claude"\n', tmp_path / 'plan.toml')
    cfg = Config(engines={'claude': ('claude-acct',), 'codex': ('codex',)},
                 budgets={'claude': budgets.CLAUDE_METER, 'codex': ('probe', 'codex')})
    raw = {'claude': {'verdict': 'unknown', 'data': {'reason': 'no reading'}},
           'codex': {'verdict': 'admit', 'data': {'figure': '11%'}}}
    monkeypatch.setattr(budgets, 'read', lambda: raw)
    with store.transaction(tmp_path) as doc:
        doc['items']['b'] = {'state': 'done'}
    summary = render.summary(plan, store.read(tmp_path), cfg, NOW)
    assert set(summary['budgets']) == {'codex'}
    assert not any('claude budget unknown' in line for line in summary['attention'])


def test_plan_account_selects_default_claude_worker_budget(tmp_path, monkeypatch):
    plan = parse('[plan]\nclaude_config_dir="/home/test/.claude"\n'
                 '[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n',
                 tmp_path / 'plan.toml')
    cfg = Config(budgets={'claude': budgets.CLAUDE_METER})
    raw = {'claude': {'verdict': 'unknown', 'data': {'admit': None, 'accounts': [
        {'account': 'claude-tessera', 'admit': None, 'reason': 'no reading'},
        {'account': 'claude', 'admit': True, 'reason': 'weekly 11%'}]}}}
    monkeypatch.setattr(budgets, 'read', lambda: raw)
    summary = render.summary(plan, store.read(tmp_path), cfg, NOW)
    assert summary['budgets']['claude']['verdict'] == 'admit'


def test_watcher_does_not_page_plan_for_unused_account_unknown(tmp_path, monkeypatch):
    (tmp_path / 'plan.toml').write_text(
        '[plan]\nautolaunch=false\n[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\n'
        'oracle="manual"\nengine="claude"\nclaude_config_dir="/home/test/.claude"\n')
    cfg = Config(engines={'claude': ('claude-acct',)}, budgets={'claude': budgets.CLAUDE_METER})
    raw = {'claude': {'verdict': 'unknown', 'data': {'admit': None, 'accounts': [
        {'account': 'claude-tessera', 'admit': None, 'reason': 'no reading'},
        {'account': 'claude', 'admit': True, 'reason': 'weekly 11%'}]}}}
    monkeypatch.setattr(budgets, 'refresh', lambda *args, **kwargs: raw)
    monkeypatch.setattr(budgets, 'read', lambda: raw)
    tick = watch.tick(tmp_path, cfg, lambda: engine.World(now=lambda: NOW),
                      oracles_due=False, notify=False, launch=False)
    assert tick.budget_readings['claude']['verdict'] == 'admit'
    assert not any('budget unknown' in line for line in tick.attention)


def test_inconsistent_claude_probe_remains_held_when_scoped():
    reading = budgets.probe(budgets.CLAUDE_METER,
                            lambda argv: (0, json.dumps({'admit': None}), ''))
    assert budgets.scope_claude(reading, {'claude'})['verdict'] == 'not-now'


@pytest.mark.parametrize('rc, admitted', [(0, None), (0, False), (75, True), (2, True)])
def test_configured_claude_meter_mismatch_cannot_launch(rc, admitted):
    reading = budgets.probe(budgets.CLAUDE_METER,
                            lambda argv: (rc, json.dumps({'admit': admitted}), ''))
    assert reading['verdict'] == 'not-now'
    assert 'inconsistent' in reading['data']['reason']


def test_board_shows_admit_reason_and_account_spare_when_figure_absent(tmp_path, monkeypatch):
    admit = json.loads((CAPTURES / 'admit-all.json').read_text())
    cfg = Config(budgets={'claude': ('budget', 'admit', '--json', '--all')})
    plan = parse('[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
                 'claude_config_dir="/home/test/.claude"\n', tmp_path / 'plan.toml')
    monkeypatch.setattr(budgets, 'read', lambda: {'claude': {'verdict': 'admit', 'data': admit}})
    board = render.board(plan, store.read(tmp_path), cfg, NOW)
    assert 'claude: weekly' in board
    assert 'claude-tessera: weekly' not in board
    assert 'spare at reset 68.9' in board
    assert 'no reading yet' not in board


def test_board_bounds_each_account_and_shows_second_spare(tmp_path, monkeypatch):
    admit = json.loads((CAPTURES / 'admit-all.json').read_text())
    admit['accounts'] = admit['accounts'] * 4
    line = render._budget_detail({'data': admit})
    assert len(line) < 300 and '+5 accounts' in line


def test_budget_figure_zero_takes_precedence_over_reason():
    assert render._budget_detail({'data': {'figure': 0, 'reason': 'ignored'}}) == '0'


def test_unknown_budget_line_uses_reason_and_handles_bad_data():
    reading = {'verdict': 'unknown', 'data': {'reason': 'no current weekly reading'},
               'why': '{"reason":"no current weekly reading"}'}
    assert render.budget_unknown_line('claude', reading) == 'claude budget unknown: no current weekly reading'
    assert render.budget_unknown_line('claude', {'data': [], 'why': 'probe failed'}) == 'claude budget unknown: probe failed'


def test_pulse_prints_budget_reason_and_spare(tmp_path, monkeypatch, capsys):
    admit = json.loads((CAPTURES / 'admit-all.json').read_text())
    cfg = Config(budgets={'claude': ('budget', 'admit', '--json', '--all')})
    plan = parse('[items.a]\ntitle="A"\nkind="build"\nrepo="/r"\noracle="manual"\n'
                 'claude_config_dir="/home/test/.claude"\n', tmp_path / 'plan.toml')
    monkeypatch.setattr(cli, '_load', lambda args: (plan, tmp_path))
    monkeypatch.setattr(cli.config, 'load', lambda: cfg)
    monkeypatch.setattr(cli, 'world', lambda: engine.World(now=lambda: NOW))
    monkeypatch.setattr(cli.engine, 'pulse', lambda *args: {'changes': [], 'rounds': []})
    monkeypatch.setattr(cli.engine, 'dep_pass', lambda *args: ([], []))
    monkeypatch.setattr(budgets, 'read', lambda: {'claude': {'verdict': 'admit', 'data': admit}})
    cli.cmd_pulse(None)
    text = capsys.readouterr().out
    assert 'claude-tessera: weekly' not in text and 'spare at reset 68.9' in text


def test_budget_config_reads_probe_command(tmp_path):
    config.config_path().write_text('[budgets.codex]\nprobe = ["budget", "codex", "--max-pct", "60"]\n')
    assert config.load().budgets['codex'] == ('budget', 'codex', '--max-pct', '60')
