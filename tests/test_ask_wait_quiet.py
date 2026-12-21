"""An ask already owed by Daniel stays quiet until its tagged state moves."""

import datetime as dt
import json
from pathlib import Path

import pytest

from zamu import engine, render, store, watch
from zamu.config import Config
from zamu.coord import Coord
from zamu.plan import parse
from test_worker_retire import setup_worker


NOW = dt.datetime(2026, 12, 21, 12, tzinfo=dt.timezone.utc)
FIXTURES = Path(__file__).parent / 'fixtures'


class Asks:
    def __init__(self, opened):
        self.opened = opened

    def open_asks(self, _repo):
        return self.opened

    def live_sessions(self, _repo):
        return set()


class PMAsks(Asks):
    def __init__(self, opened):
        super().__init__(opened)
        self.messages = []

    def live_target(self, repo, target):
        return None

    def msg(self, repo, target, message):
        self.messages.append(message)
        return True, ''


def setup(tmp_path):
    plan = parse(f'[items.work]\ntitle="Work"\nkind="build"\nrepo="{tmp_path}"\n'
                 'oracle="manual"\n', tmp_path / 'plan.toml')
    with store.transaction(tmp_path) as doc:
        doc['items']['work'] = {'state': 'running', 'last_report': engine._iso(NOW)}
    return plan


def world(tmp_path, asks, minutes=0):
    return engine.World(now=lambda: NOW + dt.timedelta(minutes=minutes),
                        cwd=lambda: str(tmp_path), coord=asks)


def test_unnamed_report_with_multiple_open_tagged_asks_stays_quiet_until_one_closes(tmp_path):
    plan = setup(tmp_path)
    asks = Asks({'Q-WVK5', 'Q-ZKMK', 'Q-YP1B'})
    w = world(tmp_path, asks)
    engine.report(plan, tmp_path, w, 'work', 'waiting',
                  'Q-WVK5, Q-ZKMK, Q-YP1B with Daniel; all else built')
    target = store.read(tmp_path)['items']['work']['wait_target']
    assert target['kind'] == 'asks' and target['values'] == ['Q-WVK5', 'Q-ZKMK', 'Q-YP1B']
    assert engine.wait_rounds(plan, tmp_path, world(tmp_path, asks, 31)) == []
    assert not any('worker gone' in a for a in
                   render.summary(plan, store.read(tmp_path), Config(), NOW)['attention'])

    asks.opened = {'Q-WVK5', 'Q-ZKMK'}
    changes = engine.pulse(plan, tmp_path, Config(escalate='none'),
                           world(tmp_path, asks, 32), oracles_due=False)['changes']
    assert changes == ['work: ask Q-YP1B closed since it reported waiting on it; tell it to resume']
    assert engine.pulse(plan, tmp_path, Config(escalate='none'),
                        world(tmp_path, asks, 33), oracles_due=False)['changes'] == []


def test_unreadable_tagged_queue_is_unknown_not_a_closed_ask(tmp_path):
    plan = setup(tmp_path)
    asks = Asks({'A-H656'})
    engine.report(plan, tmp_path, world(tmp_path, asks), 'work', 'waiting',
                  'Daniel owes A-H656')
    asks.opened = None
    assert engine.pulse(plan, tmp_path, Config(escalate='none'),
                        world(tmp_path, asks, 31), oracles_due=False)['changes'] == []
    assert not store.read(tmp_path)['items']['work']['wait_target'].get('changed')


def test_report_file_can_name_open_asks_without_on_option(tmp_path):
    plan = setup(tmp_path)
    tree = tmp_path / 'tree'
    reports = tree / '.zamu' / 'reports'
    reports.parent.mkdir(parents=True)
    reports.write_text(f'{engine._iso(NOW)} waiting Q-WVK5 and Q-ZKMK with Daniel\n')
    with store.transaction(tmp_path) as doc:
        doc['items']['work']['worktree'] = str(tree)
    asks = Asks({'Q-WVK5', 'Q-ZKMK'})
    engine.pulse(plan, tmp_path, Config(escalate='none'), world(tmp_path, asks, 1),
                 oracles_due=False)
    assert store.read(tmp_path)['items']['work']['wait_target']['values'] == ['Q-WVK5', 'Q-ZKMK']


def test_existing_unnamed_ask_wait_is_classified_on_next_pulse(tmp_path):
    plan = setup(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc['items']['work'].update(waiting='Q-WVK5, Q-ZKMK with Daniel; all else built',
                                   last_report=engine._iso(NOW - dt.timedelta(hours=10)))
    asks = Asks({'Q-WVK5', 'Q-ZKMK'})
    result = engine.pulse(plan, tmp_path, Config(escalate='none'),
                          world(tmp_path, asks, 31), oracles_due=False)
    assert result['rounds'] == []
    assert store.read(tmp_path)['items']['work']['wait_target']['values'] == ['Q-WVK5', 'Q-ZKMK']


def test_explicit_multi_ask_target_takes_precedence_over_report_text(tmp_path):
    plan = setup(tmp_path)
    asks = Asks({'Q-WVK5', 'Q-ZKMK', 'Q-OTHER'})
    engine.report(plan, tmp_path, world(tmp_path, asks), 'work', 'waiting',
                  'Q-OTHER is background; Daniel owes Q-WVK5 and Q-ZKMK',
                  on='ask:Q-WVK5,Q-ZKMK')
    assert store.read(tmp_path)['items']['work']['wait_target']['values'] == ['Q-WVK5', 'Q-ZKMK']


def test_mixed_wait_tracks_open_subset_and_reports_already_closed_ask(tmp_path):
    plan = setup(tmp_path)
    asks = Asks({'Q-BBBB'})
    engine.report(plan, tmp_path, world(tmp_path, asks), 'work', 'waiting',
                  'Q-AAAA answered; still need Q-BBBB from Daniel')
    target = store.read(tmp_path)['items']['work']['wait_target']
    assert target['kind'] == 'ask' and target['value'] == 'Q-BBBB'
    assert not target.get('changed') and 'Q-AAAA' in target['change_line']
    assert engine.wait_rounds(plan, tmp_path, world(tmp_path, asks, 31)) == []
    asks.opened = set()
    result = engine.pulse(plan, tmp_path, Config(escalate='none'),
                          world(tmp_path, asks, 32), oracles_due=False)
    assert result['changes'] == [
        'work: ask Q-BBBB closed since it reported waiting on it; tell it to resume']
    assert result['rounds'] == []


def test_retired_worker_waiting_on_open_ask_has_no_worker_gone_attention(tmp_path):
    plan = setup(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc.setdefault('workers', {})['work'] = {'worker': 'retired', 'items': ['work']}
        doc['items']['work'].update(wid='work', worker='live', session='old-session', pane='%1',
                                   waiting='Daniel owes A-H656',
                                   wait_target={'kind': 'ask', 'value': 'A-H656',
                                                'observed_open': True},
                                   retired_wait={'line': 'Daniel owes A-H656',
                                                 'asks': ['A-H656']})
    asks = Asks({'A-H656'})
    w = world(tmp_path, asks, 31)
    w.pane_exists = lambda pane: False
    w.pane_has_session = lambda pane, sid: False
    changes = engine.pulse(plan, tmp_path, Config(escalate='none'),
                           w, oracles_due=False)['changes']
    assert changes == []
    doc = store.read(tmp_path)
    assert doc['items']['work']['worker'] == 'live'
    assert not any('worker gone' in a for a in render.summary(plan, doc, Config(), NOW)['attention'])


def test_aged_retired_named_wait_has_only_informational_wait_line(tmp_path):
    plan = setup(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc.setdefault('workers', {})['work'] = {'worker': 'retired', 'items': ['work']}
        doc['items']['work'].update(wid='work', worker='dead', pane='%1',
                                   last_report=engine._iso(NOW - dt.timedelta(hours=10)),
                                   waiting='Daniel owes A-H656',
                                   wait_target={'kind': 'ask', 'value': 'A-H656',
                                                'observed_open': True},
                                   retired_wait={'line': 'Daniel owes A-H656',
                                                 'asks': ['A-H656']})
    attention = render.summary(plan, store.read(tmp_path), Config(), NOW)['attention']
    assert attention == ['work: waiting on ask A-H656, "Daniel owes A-H656"']


def test_crashed_worker_on_open_ask_still_pages(tmp_path):
    plan = setup(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc.setdefault('workers', {})['work'] = {'worker': 'live', 'items': ['work']}
        doc['items']['work'].update(wid='work', worker='live', session='old-session', pane='%1',
                                   waiting='Daniel owes A-H656',
                                   wait_target={'kind': 'ask', 'value': 'A-H656',
                                                'observed_open': True})
    asks = Asks({'A-H656'})
    w = world(tmp_path, asks, 31)
    w.pane_exists = lambda pane: False
    w.pane_has_session = lambda pane, sid: False
    changes = engine.pulse(plan, tmp_path, Config(escalate='none'), w,
                           oracles_due=False)['changes']
    assert 'work worker gone' in changes
    assert any('worker gone' in a for a in
               render.summary(plan, store.read(tmp_path), Config(), NOW)['attention'])


def test_open_asks_reads_tagged_repo_state(tmp_path):
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[0] == 'tagged':
            return 0, json.dumps([{'kind': 'A', 'id': 'H656', 'state': 'open'},
                                  {'kind': 'Q', 'id': 'KNOWN', 'state': 'acknowledged'},
                                  {'kind': 'Q', 'id': 'S0CE', 'state': 'dispositioned'},
                                  {'kind': 'F', 'id': 'NOTE', 'state': 'open'}]), ''
        return 0, 'No open asks.', ''

    coord = Coord(run=run, binary='session-coord')
    assert coord.open_asks(str(tmp_path)) == {'A-H656', 'Q-KNOWN'}
    assert calls == [['tagged', 'list', '--repo', str(tmp_path), '--scope', 'repo', '--json'],
                     ['session-coord', 'ask', 'list', '--repo', str(tmp_path)]]


def test_open_asks_does_not_turn_an_unreadable_source_into_an_empty_queue(tmp_path):
    def broken_tagged(argv):
        if argv[0] == 'tagged':
            return 0, '{broken json', ''
        return 0, 'No open asks.', ''

    assert Coord(run=broken_tagged).open_asks(str(tmp_path)) is None

    def broken_legacy(argv):
        if argv[0] == 'tagged':
            return 0, '[{"kind":"A","id":"H656","state":"open"}]', ''
        return 1, '', 'queue lock unavailable'

    assert Coord(run=broken_legacy).open_asks(str(tmp_path)) == {'A-H656'}


def test_real_ask_queue_captures_parse_with_tagged_as_authority(tmp_path):
    tagged = (FIXTURES / 'tagged_repo_asks.json').read_text()
    legacy_open = (FIXTURES / 'session_coord_asks_open.txt').read_text()
    legacy_empty = (FIXTURES / 'session_coord_asks_empty.txt').read_text()
    assert json.loads(tagged) and 'Open asks, in the order' in legacy_open
    assert legacy_empty.strip() == 'No open asks.'

    def run(argv):
        if argv[0] == 'tagged':
            return 0, tagged, ''
        return 0, legacy_open, ''

    assert {'Q-AQRA', 'A-A7M0', 'A-V0N0'} <= Coord(run=run).open_asks(str(tmp_path))
    assert Coord(run=lambda argv: (0, tagged if argv[0] == 'tagged' else legacy_empty, '')
                 ).open_asks(str(tmp_path)) == {'Q-AQRA'}


def test_unrelated_tagged_row_does_not_poison_ask_read(tmp_path):
    rows = json.loads((FIXTURES / 'tagged_repo_asks.json').read_text())
    rows.append({'kind': 'F', 'id': 'UNRELATED', 'state': 'unexpected'})

    def run(argv):
        return (0, json.dumps(rows) if argv[0] == 'tagged' else 'No open asks.', '')

    assert Coord(run=run).open_asks(str(tmp_path)) == {'Q-AQRA'}


def test_unknown_ask_state_keeps_queue_read_unknown(tmp_path):
    rows = json.loads((FIXTURES / 'tagged_repo_asks.json').read_text())
    rows[0]['state'] = 'unexpected'

    def run(argv):
        return (0, json.dumps(rows) if argv[0] == 'tagged' else 'No open asks.', '')

    assert Coord(run=run).open_asks(str(tmp_path)) is None


def test_quiet_named_wait_sends_no_pm_message(tmp_path):
    plan = setup(tmp_path)
    pm = PMAsks({'Q-WVK5'})
    with store.transaction(tmp_path) as doc:
        doc['pm'] = {'repo': str(tmp_path), 'target': 'pm'}
        doc['items']['work'].update(waiting='Daniel owes Q-WVK5',
                                   wait_target={'kind': 'ask', 'value': 'Q-WVK5',
                                                'observed_open': True},
                                   last_report=engine._iso(NOW - dt.timedelta(hours=10)))
    w = world(tmp_path, pm, 31)
    watch.finish_tick(watch.Tick('p'), plan, tmp_path, Config(), w, notify=True)
    assert pm.messages == []


def test_changed_ask_wait_rounds_resume_after_notice_tick(tmp_path):
    plan = setup(tmp_path)
    asks = Asks({'Q-WVK5'})
    engine.report(plan, tmp_path, world(tmp_path, asks), 'work', 'waiting',
                  'Daniel owes Q-WVK5', on='Q-WVK5')
    asks.opened = set()
    first = engine.pulse(plan, tmp_path, Config(escalate='none'),
                         world(tmp_path, asks, 31), oracles_due=False)
    assert len(first['changes']) == 1 and first['rounds'] == []
    later = engine.pulse(plan, tmp_path, Config(escalate='none'),
                         world(tmp_path, asks, 32), oracles_due=False)
    assert later['changes'] == [] and later['rounds'] == []
    retry = engine.pulse(plan, tmp_path, Config(escalate='none'),
                         world(tmp_path, asks, 62), oracles_due=False)
    assert retry['changes'] == [] and len(retry['rounds']) == 1


def test_one_idle_condition_does_not_page_again_as_no_report(tmp_path):
    plan = setup(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc['items']['work'].update(worker='live', pane='%1',
                                   last_report=engine._iso(NOW - dt.timedelta(hours=5)),
                                   pane_activity=(NOW - dt.timedelta(hours=2)).timestamp(),
                                   trust_dialog=True)
    attention = render.summary(plan, store.read(tmp_path), Config(), NOW)['attention']
    assert any('trust dialog' in line for line in attention)
    assert not any('no report' in line for line in attention)
    with store.transaction(tmp_path) as doc:
        doc['items']['work'].pop('trust_dialog')
    attention = render.summary(plan, store.read(tmp_path), Config(), NOW)['attention']
    assert any('pane quiet' in line for line in attention)
    assert not any('no report' in line for line in attention)


def test_retire_named_ask_wait_keeps_tree_and_releases_slot(tmp_path):
    plan, _repo, tree = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc['items']['a'].update(state='running', waiting='Daniel owes A-H656',
                                 wait_target={'kind': 'ask', 'value': 'A-H656',
                                              'observed_open': True})
    asks = Asks({'A-H656'})
    w = engine.World(now=lambda: NOW, coord=asks, scan=lambda: [],
                     pane_exists=lambda pane: False, pane_has_session=lambda pane, sid: False)
    with pytest.raises(engine.EngineError, match='keep-worktree'):
        engine.worker_retire(plan, tmp_path, w, 'cx')
    assert 'retired' in engine.worker_retire(plan, tmp_path, w, 'cx', keep_worktree=True)
    doc = store.read(tmp_path)
    assert tree.exists() and doc['workers']['cx']['worker'] == 'retired'
    assert doc['items']['a']['worker'] == 'dead'
    assert engine.slots(plan, doc, Config())[0] == 0
    assert not any('worker gone' in a for a in render.summary(plan, doc, Config(), NOW)['attention'])
    engine.report(plan, tmp_path, w, 'a', 'running', 'starting again')
    doc = store.read(tmp_path)
    assert 'retired_wait' not in doc['items']['a']
    assert any('worker gone' in a for a in render.summary(plan, doc, Config(), NOW)['attention'])


def test_mixed_wait_can_retire_while_open_subset_remains(tmp_path):
    plan, _repo, tree = setup_worker(tmp_path)
    with store.transaction(tmp_path) as doc:
        doc['items']['a']['state'] = 'running'
    asks = Asks({'Q-BBBB'})
    w = engine.World(now=lambda: NOW, coord=asks, scan=lambda: [],
                     pane_exists=lambda pane: False, pane_has_session=lambda pane, sid: False)
    engine.report(plan, tmp_path, w, 'a', 'waiting',
                  'Q-AAAA answered; still need Q-BBBB from Daniel')
    assert 'retired' in engine.worker_retire(plan, tmp_path, w, 'cx', keep_worktree=True)
    doc = store.read(tmp_path)
    assert tree.exists() and doc['items']['a']['worker'] == 'dead'
    assert engine.retired_named_wait(doc, doc['items']['a'])


def test_pulse_reads_each_repo_ask_queue_once(tmp_path):
    plan = parse(f'[items.prior]\ntitle="Prior"\nkind="build"\nrepo="{tmp_path}"\n'
                 f'oracle="manual"\n[items.report]\ntitle="Report"\nkind="build"\n'
                 f'repo="{tmp_path}"\noracle="manual"\n'
                 f'[items.probe]\ntitle="Probe"\nkind="build"\nrepo="{tmp_path}"\n'
                 'oracle="manual"\n', tmp_path / 'plan.toml')
    tree = tmp_path / 'worker-tree'
    reports = tree / '.zamu' / 'reports'
    reports.parent.mkdir(parents=True)
    reports.write_text(f'{engine._iso(NOW)} waiting Daniel owes Q-WVK5\n')
    with store.transaction(tmp_path) as doc:
        doc['items']['prior'] = {'state': 'running', 'waiting': 'Daniel owes Q-WVK5',
                                 'last_report': engine._iso(NOW)}
        doc['items']['report'] = {'state': 'running', 'worktree': str(tree),
                                  'last_report': engine._iso(NOW)}
        doc['items']['probe'] = {'state': 'running', 'waiting': 'Daniel owes Q-WVK5',
                                 'wait_target': {'kind': 'ask', 'value': 'Q-WVK5',
                                                 'observed_open': True},
                                 'last_report': engine._iso(NOW)}

    class CountingAsks(Asks):
        def __init__(self):
            super().__init__({'Q-WVK5'})
            self.calls = 0

        def open_asks(self, repo):
            self.calls += 1
            return super().open_asks(repo)

    asks = CountingAsks()
    engine.pulse(plan, tmp_path, Config(escalate='none'), world(tmp_path, asks, 1),
                 oracles_due=False)
    assert asks.calls == 1
    doc = store.read(tmp_path)
    assert doc['items']['prior']['wait_target']['value'] == 'Q-WVK5'
    assert doc['items']['report']['wait_target']['value'] == 'Q-WVK5'


def test_unreadable_trust_prompt_does_not_ring_again_as_pane_quiet(tmp_path):
    plan = setup(tmp_path)

    class PM(Asks):
        def __init__(self):
            super().__init__(set())
            self.messages = []

        def live_target(self, repo, target):
            return None

        def msg(self, repo, target, message):
            self.messages.append(message)
            return True, ''

    pm = PM()
    with store.transaction(tmp_path) as doc:
        doc['pm'] = {'repo': str(tmp_path), 'target': 'pm'}
        doc['items']['work'].update(worker='live', pane='%1', trust_dialog=True,
                                   last_report=engine._iso(NOW - dt.timedelta(hours=5)),
                                   pane_activity=(NOW - dt.timedelta(hours=2)).timestamp())
    w = world(tmp_path, pm)
    watch.finish_tick(watch.Tick('p'), plan, tmp_path, Config(), w, notify=True)
    assert len(pm.messages) == 1 and 'trust dialog' in pm.messages[0]
    with store.transaction(tmp_path) as doc:
        doc['items']['work']['trust_dialog_unreadable'] = True
    watch.finish_tick(watch.Tick('p'), plan, tmp_path, Config(), w, notify=True)
    assert len(pm.messages) == 1
    with store.transaction(tmp_path) as doc:
        doc['items']['work'].pop('pane_activity')
    watch.finish_tick(watch.Tick('p'), plan, tmp_path, Config(), w, notify=True)
    assert len(pm.messages) == 1


def test_newly_readable_trust_prompt_is_new_actionable_attention(tmp_path):
    plan = setup(tmp_path)

    class PM(Asks):
        def __init__(self):
            super().__init__(set())
            self.messages = []

        def live_target(self, repo, target):
            return None

        def msg(self, repo, target, message):
            self.messages.append(message)
            return True, ''

    pm = PM()
    with store.transaction(tmp_path) as doc:
        doc['pm'] = {'repo': str(tmp_path), 'target': 'pm'}
        doc['items']['work'].update(worker='live', pane='%1', trust_dialog=True,
                                   trust_dialog_unreadable=True,
                                   pane_activity=(NOW - dt.timedelta(hours=2)).timestamp())
    w = world(tmp_path, pm)
    watch.finish_tick(watch.Tick('p'), plan, tmp_path, Config(), w, notify=True)
    assert len(pm.messages) == 1 and 'pane quiet' in pm.messages[0]
    with store.transaction(tmp_path) as doc:
        doc['items']['work'].pop('trust_dialog_unreadable')
    watch.finish_tick(watch.Tick('p'), plan, tmp_path, Config(), w, notify=True)
    assert len(pm.messages) == 2 and 'trust dialog' in pm.messages[1]


def test_trust_identity_survives_a_tick_with_no_idle_line(tmp_path):
    plan = setup(tmp_path)
    pm = PMAsks(set())
    with store.transaction(tmp_path) as doc:
        doc['pm'] = {'repo': str(tmp_path), 'target': 'pm'}
        doc['items']['work'].update(worker='live', pane='%1', trust_dialog=True,
                                   pane_activity=NOW.timestamp())
    w = world(tmp_path, pm)
    watch.finish_tick(watch.Tick('p'), plan, tmp_path, Config(), w, notify=True)
    assert len(pm.messages) == 1 and 'trust dialog' in pm.messages[0]
    with store.transaction(tmp_path) as doc:
        doc['items']['work']['trust_dialog_unreadable'] = True
    watch.finish_tick(watch.Tick('p'), plan, tmp_path, Config(), w, notify=True)
    assert len(pm.messages) == 1
    with store.transaction(tmp_path) as doc:
        doc['items']['work'].pop('trust_dialog_unreadable')
    watch.finish_tick(watch.Tick('p'), plan, tmp_path, Config(), w, notify=True)
    assert len(pm.messages) == 1
