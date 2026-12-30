"""Standing rules, proposed claim changes and approval on the other record types (DR-027, step 4). Fictional data only."""
import copy
import json
import unittest
from unittest.mock import patch

import test_claim_updates
import test_evolution
from test_claim_updates import LOAN, VALUE
from core import Core
from evolution import Evolution
from store import Conflict

DATED = {'predicates': {'status': {'value_type': 'string', 'cardinality': 'one', 'temporal': True}}}
EVIDENCE = [{'name': 'notice', 'description': "The library's own notice that the loan moved on", 'input_types': ['observation'],
             'author': 'Library desk', 'min_trust': 'untrusted'}]


class Fixture:
    rev, op, process = (getattr(test_evolution.EvolutionTests, name) for name in ('rev', 'op', 'process'))
    note, loan, update, view, read, withdraw, row, owner, approve = (
        getattr(test_claim_updates.ClaimUpdateTests, name) for name in
        ('note', 'loan', 'update', 'view', 'read', 'withdraw', 'row', 'owner', 'approve'))

    def setUp(self):
        test_evolution.EvolutionTests.setUp(self)
        self.agent = Evolution(self.root, writable=True)
        self.scheduled = Evolution(self.root, writable=True, unattended=True)

    def rule(self, engine=None, approval=None, **change):
        rule = {'domain': 'library', 'predicates': ['loan'], 'fields': ['stage'], 'trigger': 'The library says the loan moved on',
                'evidence': EVIDENCE, **change}
        return (engine or self.agent).create_standing_rule(self.op(), expected_revision=self.rev(),
                                                           **{**rule, **(approval or self.owner())})['result']['rule_id']

    def notice(self, words='Your copy is ready.'):
        return self.note(words, author='Library desk')

    def cite(self, rule, source, name='notice'):
        return {'approval': 'standing', 'standing_rule': {'rule_id': rule, 'evidence': {name: source}}}

    def move(self, claim, rule, stage='ready', source=None, engine=None):
        source = source or self.notice()
        return self.update(claim, {'stage': stage}, source, engine, **self.cite(rule, source))

    def end(self, rule, engine=None, approval=None):
        return (engine or self.agent).remove_standing_rule(self.op(), rule, 'Ask me again', expected_revision=self.rev(),
                                                           **(approval or self.owner()))['result']

    def propose(self, claim, changes, source=None, engine=None):
        return self.update(claim, changes, source, engine, approval='proposed')

    def reply(self, proposal, answer='accept', engine=None, approval=None):
        return (engine or self.agent).answer_claim_proposal(self.op(), proposal, answer, expected_revision=self.rev(),
                                                            **(approval or self.owner()))['result']

    def proposed(self, domain='library'):
        return self.view(domain)['proposed']

    def rejected(self, error, pattern, action):
        before = copy.deepcopy(self.e.store.read()[1])
        with self.assertRaisesRegex(error, pattern):
            action()
        self.assertEqual(dict(self.e.store.read()[1]), before)


class StandingRuleTests(Fixture, unittest.TestCase):
    def test_a_rule_moves_a_claim_on_with_its_evidence_and_says_so(self):
        claim = self.loan(); approval = self.owner(); rule = self.rule(approval=approval); source = self.notice()
        result = self.move(claim, rule, source=source)
        self.assertEqual((result['approval'], result['version']), ('standing', 2))
        current = self.read(claim)
        self.assertEqual((current['value']['stage'], current['approval'], current['authority'], current['protected']),
                         ('ready', 'standing', 'standing_rule', True))
        self.assertEqual((current['approved_by'], current['approval_sources']),
                         (approval['approved_by'], approval['approval_sources']))
        self.assertEqual(current['standing_rule'], {'rule_id': rule, 'evidence': {'notice': source}, 'status': 'in_force'})
        self.assertEqual({f: u['approval'] for f, u in current['field_updates'].items()}, {'stage': 'standing'})
        self.assertEqual(current['contributor'], 'local-client')
        # A later event under the same rule moves it again; what the agent alone says does not.
        self.assertEqual(self.move(claim, rule, 'lent', self.notice('Lent out.'))['version'], 3)
        alone = self.note('It came back, I think.')
        self.rejected(PermissionError, 'standing rule', lambda: self.update(claim, {'stage': 'returned'}, alone))
        self.assertEqual(self.approve(claim, {'stage': 'returned'})['approval'], 'explicit')
        # The user's own word is above the rule from then on.
        self.rejected(PermissionError, 'only with their word', lambda: self.move(claim, rule, source=self.notice('Again.')))

    def test_only_the_present_user_creates_or_removes_a_rule(self):
        rule = self.rule(); words = self.owner()
        for label, engine in (('unattended', self.scheduled), ('worker', self.w), ('read-only', Evolution(self.root))):
            with self.subTest(label):
                self.rejected(PermissionError, '', lambda: self.rule(engine, words))
                self.rejected(PermissionError, '', lambda: self.end(rule, engine, words))
        link = self.core.capture_input(operation_id='fixture-link', title='Link', input_type='observation',
            content='https://example.invalid/rule', author='Fictional owner', captured=None, coverage='reference',
            tags=['fixture'], expected_revision=self.core.discover()['revision'])
        gone = self.owner(); self.withdraw(gone['approval_sources'][0])
        cases = {'text for a person': {**words, 'approved_by': 'the user'}, 'no words': {**words, 'approval_sources': []},
                 'withdrawn words': gone, 'a link': {**words, 'approval_sources': [
                     {'source_id': link['result']['source_id'], 'revision': link['revision'], 'locator': 'line 1'}]}}
        for label, approval in cases.items():
            with self.subTest(label):
                self.rejected(ValueError, '', lambda: self.rule(approval=approval))
                self.rejected(ValueError, '', lambda: self.end(rule, approval=approval))

    def test_a_rule_never_covers_an_irreversible_or_outside_action(self):
        words = self.owner()
        for action in ('send_message', 'submit', 'withdraw_record', 'withdraw_input', 'confirm_identity', 'execute_operation',
                       'correct_claim', 'review_domain_change'):
            with self.subTest(action):
                self.rejected(ValueError, 'sending, submitting, deleting', lambda: self.rule(approval=words, actions=['update_claim', action]))

    def test_a_malformed_or_mistyped_scope_is_refused(self):
        self.loan(); words = self.owner()
        cases = {
            'no evidence': {'evidence': []}, 'evidence of any type': {'evidence': [{'name': 'x', 'description': 'Something'}]},
            'unknown type': {'evidence': [{'name': 'x', 'description': 'd', 'input_types': ['rumour']}]},
            'a decision as evidence': {'evidence': [{'name': 'x', 'description': 'd', 'record_kinds': ['decision']}]},
            'same name twice': {'evidence': EVIDENCE * 2}, 'no predicate': {'predicates': []}, 'no trigger': {'trigger': ' '},
            'unknown predicate': {'predicates': ['laon']}, 'unknown field': {'fields': ['stgae']},
            'values outside fields': {'values': {'shelf': ['A1']}}, 'reserved domain': {'domain': 'tasks'},
            'unknown subject handle': {'subjects': ['ent-' + '0' * 16]}, 'no actions': {'actions': []},
        }
        for label, change in cases.items():
            with self.subTest(label):
                self.rejected(ValueError, '', lambda: self.rule(approval=words, **change))

    def test_evidence_is_required_typed_available_and_used_once(self):
        claim = self.loan(); words = self.owner(); rule = self.rule(approval=words); good = self.notice()
        link = self.core.capture_input(operation_id='fixture-link', title='Link', input_type='observation',
            content='https://example.invalid/notice', author='Library desk', captured=None, coverage='reference',
            tags=['fixture'], expected_revision=self.core.discover()['revision'])
        link = {'source_id': link['result']['source_id'], 'revision': link['revision'], 'locator': 'line 1'}
        gone = self.notice('Never mind.'); self.withdraw(gone); other = self.note('I think it is ready.')
        def move(source, sources=None, **change):
            cited = {**self.cite(rule, source), **change}
            return lambda: self.agent.update_claim(self.op(), claim, sources or [source], 'It moved', self.rev(),
                                                   changes={'stage': 'ready'}, **cited)
        named = lambda evidence: {'standing_rule': {'rule_id': rule, 'evidence': evidence}}
        for label, action in {
            'wrong author': move(other), 'link only': move(link), 'withdrawn': move(gone, [good]),
            'not among the sources': move(good, [other]), 'the rule itself': move(words['approval_sources'][0]),
            'under another name': move(good, **named({'letter': good})), 'one too many': move(good, **named({'notice': good, 'x': good})),
            'none': move(good, **named({})), 'no rule': move(good, standing_rule=None),
            'approver supplied': move(good, **words),
            'unknown rule': move(good, standing_rule={'rule_id': 'sr-none', 'evidence': {'notice': good}}),
        }.items():
            with self.subTest(label):
                self.rejected(ValueError, '', action)
        self.move(claim, rule, source=good)
        self.move(claim, rule, 'lent', self.notice('Lent out.'))
        self.rejected(ValueError, 'already applied', lambda: self.move(claim, rule, 'ready', good))

    def test_changes_outside_the_scope_are_refused(self):
        claim = self.loan(); source = self.notice()
        narrow = self.rule(values={'stage': ['ready', 'lent']}, subjects=['Tidal Atlas'])
        other = self.rule(subjects=['Another book']); captures = self.rule(actions=['capture_claim'])
        shelf = self.rule(predicates=['shelving'], domain='archive')
        def change(rule, changes):
            return lambda: self.update(claim, changes, source, **self.cite(rule, source))
        for label, action in {'field': change(narrow, {'shelf': 'B2'}), 'one field of two': change(narrow, {'stage': 'ready', 'shelf': 'B2'}),
                              'value': change(narrow, {'stage': 'lost'}), 'subject': change(other, {'stage': 'ready'}),
                              'action': change(captures, {'stage': 'ready'}), 'domain': change(shelf, {'stage': 'ready'})}.items():
            with self.subTest(label):
                self.rejected(PermissionError, 'outside the standing rule', action)
        self.assertEqual(self.move(claim, narrow, source=source)['approval'], 'standing')

    def test_value_limits_hold_for_single_values_and_new_claims(self):
        limited = self.rule(fields=None, predicates=['status'], values={'*': ['ready']})
        named = self.rule(fields=None, predicates=['status'], values={'stage': ['ready']})
        def capture(rule, value, source):
            return self.agent.capture_claim(self.op(), 'library', f'Book {self.n}', 'status', value, [source], self.rev(),
                                            **self.cite(rule, source))['result']['claim_id']
        source = self.notice()
        for rule, value in ((limited, 'lost'), (limited, {'stage': 'ready'}), (named, 'ready'), (named, {'shelf': 'A1'}),
                            (named, {'stage': 'lost'})):
            with self.subTest(value=value):
                self.rejected(PermissionError, 'outside', lambda: capture(rule, value, source))
        self.assertEqual(self.read(capture(limited, 'ready', source))['approval'], 'standing')
        self.assertEqual(self.read(capture(named, {'stage': 'ready'}, source))['approval'], 'standing')

    def test_an_unattended_run_applies_a_rule_under_the_same_checks(self):
        claim = self.loan(); rule = self.rule()
        self.rejected(ValueError, 'type or author', lambda: self.move(claim, rule, source=self.note('Ready?'), engine=self.scheduled))
        self.assertEqual(self.move(claim, rule, engine=self.scheduled)['approval'], 'standing')
        with self.assertRaises(PermissionError):
            self.move(claim, rule, engine=self.w)

    def test_a_rule_captures_a_later_dated_event_but_never_contradicts_approved_dates(self):
        self.e.bootstrap_domain(self.op(), 'library', DATED, 'Reviewed fictional contract', self.rev())
        rule = self.rule(predicates=['status'], fields=None)
        def capture(value, day, **approval):
            source = self.notice(f'{value} on {day}')
            return self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'status', value, [source], self.rev(),
                effective_from=day, **(approval or self.cite(rule, source)))['result']['claim_id']
        first = capture('requested', '2026-01-05', approval='explicit', **self.owner())
        self.rejected(PermissionError, 'approved', lambda: capture('lost', '2026-01-05'))
        second = capture('ready', '2026-02-01')
        self.rejected(PermissionError, 'approved', lambda: capture('lost', '2026-02-01', approval='none'))
        self.rejected(PermissionError, 'approved', lambda: capture('lost', '2026-02-01'))
        view = self.agent.query_domain('library', include_history=True)
        self.assertEqual([[c['claim_id'] for c in view[k]] for k in ('matches', 'history', 'provisional')], [[second], [first], []])

    def test_the_users_word_outranks_a_rule_which_outranks_an_agent(self):
        self.loan(); rule = self.rule(); shown = lambda: [c['approval'] for c in self.view()['matches']]
        rule = self.rule(fields=None); source = self.notice()
        def capture(title, **approval):
            self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'loan', {**VALUE, 'title': title}, [source],
                                     self.rev(), **approval)
        capture('Second', **self.cite(rule, source)); self.assertEqual(shown(), ['standing'])
        capture('Third', approval='explicit', **self.owner()); self.assertEqual(shown(), ['explicit'])

    def test_automated_work_leaves_a_standing_claim_alone(self):
        claim = self.loan(); self.move(claim, self.rule()); before = self.row(claim)
        with self.assertRaisesRegex(ValueError, 'approved'):
            self.e.request_claim_repair(self.op(), claim, 'Looks wrong', self.rev())
        self.assertEqual(self.row(claim), before)

    def test_removing_a_rule_keeps_its_claims_and_shows_it_ended(self):
        claim = self.loan(); rule = self.rule(); self.move(claim, rule); before = self.row(claim)
        self.assertEqual(self.end(rule), {'rule_id': rule, 'domain': 'library', 'status': 'removed', 'claims_kept': 1})
        self.assertEqual(self.row(claim), before)
        current = self.read(claim)
        self.assertEqual((current['approval'], current['value']['stage'], current['standing_rule']['status']),
                         ('standing', 'ready', 'removed'))
        short, = self.agent.query_domain('library', detail='summary')['matches']
        self.assertEqual((short['approval'], short['standing_rule_status']), ('standing', 'removed'))
        self.assertEqual(short['approval_trust'], current['approval_trust'])
        self.assertIn('standing_rule', self.agent.query_domain('library', detail='summary')['row_fields_left_out'])
        self.rejected(ValueError, 'no longer in force', lambda: self.move(claim, rule, 'lent', self.notice('Lent.')))
        self.rejected(ValueError, 'no longer in force', lambda: self.end(rule))
        self.assertNotIn('standing_rules', self.core.discover(domain='library'))
        # Another rule cannot take the claim over; the user can.
        after = self.rule(); lent = self.notice('Lent.')
        self.rejected(PermissionError, 'another standing rule', lambda: self.move(claim, after, 'lent', lent))
        self.assertEqual(self.approve(claim, {'stage': 'lent'})['approval'], 'explicit')

    def test_a_replacement_takes_over_the_claims_of_the_rule_it_replaces(self):
        claim = self.loan(); old = self.rule(); source = self.notice(); self.move(claim, old, source=source)
        new = self.rule(replaces=old, values={'stage': ['ready', 'lent']})
        self.assertEqual(self.read(claim)['standing_rule']['status'], 'replaced')
        self.rejected(ValueError, 'already applied', lambda: self.move(claim, new, 'lent', source))
        self.assertEqual(self.move(claim, new, 'lent', self.notice('Lent.'))['approval'], 'standing')
        self.rejected(ValueError, 'no longer in force', lambda: self.rule(replaces=old))

    def test_withdrawing_the_words_behind_a_rule_ends_it_and_hides_its_claims(self):
        approval = self.owner(); claim = self.loan(); rule = self.rule(approval=approval); kept = self.loan(boot=False, value={**VALUE, 'title': 'B'})
        self.move(claim, rule); self.withdraw(approval['approval_sources'][0])
        self.assertNotIn('standing_rules', self.core.discover(domain='library'))
        self.assertEqual([g['claim_id'] for g in self.view()['gaps']], [claim])
        self.rejected(ValueError, 'withdrawn or changed', lambda: self.move(kept, rule, source=self.notice('Other.')))
        listed = self.e.discover_evolution('library')['standing_rules']
        self.assertEqual(listed, [{'rule_id': rule, 'domain': 'library', 'status': 'unavailable', 'details_withheld': True}])

    def test_discover_serves_the_rules_for_the_task_or_domain_on_every_profile(self):
        self.loan(); rule = self.rule(); other = self.rule(domain='archive', predicates=['shelving'])
        for label, core in (('write', self.core), ('read', Core(self.root)), ('unattended', Core(self.root, writable=True, unattended=True))):
            with self.subTest(label):
                found = core.discover(domain='library')['standing_rules']
                self.assertEqual([r['rule_id'] for r in found['in_force']], [rule])
                self.assertEqual((found['in_force'][0]['scope']['fields'], found['in_force'][0]['evidence']), (['stage'], EVIDENCE))
                self.assertNotIn('other_domains', found)
                task = core.discover(task='Update the library loan')['standing_rules']
                self.assertEqual(([r['rule_id'] for r in task['in_force']], [r['rule_id'] for r in task['other_domains']]), ([rule], [other]))
                # A task that names no domain still learns that rules exist.
                unnamed = core.discover(task='An email says the atlas can be collected')['standing_rules']
                self.assertEqual({r['rule_id'] for r in unnamed['other_domains']}, {rule, other})

    def test_a_retry_returns_the_same_rule_and_the_same_change(self):
        claim = self.loan(); approval = self.owner(); revision = self.rev()
        make = lambda: self.agent.create_standing_rule('one-rule', 'library', ['loan'], 'It moved', EVIDENCE,
                                                       expected_revision=revision, **approval)
        self.assertEqual(make(), make()); rule = make()['result']['rule_id']
        source = self.notice(); revision = self.rev()
        move = lambda: self.agent.update_claim('one-move', claim, [source], 'Moved', revision, changes={'stage': 'ready'},
                                               **self.cite(rule, source))
        self.assertEqual(move(), move()); self.assertEqual(len(self.row(claim)['versions']), 2)

    def test_the_first_approval_still_backs_the_fields_a_later_one_left_alone(self):
        first = self.owner(); source = self.notice()
        self.e.bootstrap_domain(self.op(), 'library', LOAN, 'Reviewed fictional contract', self.rev())
        claim = self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'loan', VALUE, [source], self.rev(),
                                         approval='explicit', **first)['result']['claim_id']
        second = self.owner('Fixture agent: Ready? Fictional owner: Yes.')
        self.approve(claim, {'stage': 'ready'}, approval=second)
        self.assertEqual(self.read(claim)['approval_sources'], first['approval_sources'] + second['approval_sources'])
        self.withdraw(first['approval_sources'][0])
        self.assertEqual([g['claim_id'] for g in self.view()['gaps']], [claim])


    def test_refusals_repeat_nothing_from_the_rule_or_the_call(self):
        claim = self.loan(); rule = self.rule(subjects=['Tidal Atlas'], values={'stage': ['ready']}); source = self.notice()
        elsewhere = self.rule(domain='archive', predicates=['shelving']); private = self.note('Private note.')
        for changes, cited, name in (({'shelf': 'Private shelf'}, rule, 'notice'), ({'stage': 'Private stage'}, rule, 'notice'),
                                     ({'stage': 'ready'}, rule, 'letter'), ({'stage': 'ready'}, elsewhere, 'notice'),
                                     ({'stage': 'ready'}, rule, None)):
            cite = source if name else private
            with self.subTest(changes=changes, name=name), self.assertRaises((ValueError, PermissionError)) as caught:
                self.update(claim, changes, cite, **self.cite(cited, cite, name or 'notice'))
            for text in ('Private', 'Tidal', 'notice', 'letter', 'shelving', 'archive', 'Library desk', rule, claim):
                self.assertNotIn(text, str(caught.exception))


class ProposedChangeTests(Fixture, unittest.TestCase):
    def test_a_proposed_change_is_shown_but_not_in_force_until_accepted(self):
        claim = self.loan(); before = self.row(claim); source = self.notice()
        result = self.propose(claim, {'stage': 'ready'}, source, self.scheduled)
        self.assertEqual((result['approval'], result['status'], result['claim_id']), ('proposed', 'waiting', claim))
        self.assertEqual(self.row(claim), before)
        view = self.view(); shown, = view['proposed']
        self.assertEqual((view['matches'][0]['value']['stage'], view['total_counts']['proposed']), ('requested', 1))
        self.assertEqual((shown['proposal_id'], shown['changes'], shown['in_force'], shown['stale'], shown['approval']),
                         (result['proposal_id'], {'stage': 'ready'}, False, False, 'proposed'))
        self.assertEqual(self.core.discover()['waiting_for_user']['claim_changes'], {'library': 1})
        self.assertEqual(self.agent.query_domain('library', query=result['proposal_id'])['proposed'], [
            {**shown, 'matched_terms': [], 'missing_terms': sorted(result['proposal_id'].split('-')),
             'relevance': {'method': 'lexical_terms', 'matched': 0, 'query_terms': 2}}])
        approval = self.owner('Fixture agent: Mark it ready? Fictional owner: Yes.')
        accepted = self.reply(result['proposal_id'], approval=approval)
        self.assertEqual((accepted['status'], accepted['approval'], accepted['version']), ('accepted', 'explicit', 2))
        current = self.read(claim)
        self.assertEqual((current['value']['stage'], current['approval'], current['approval_sources']),
                         ('ready', 'explicit', approval['approval_sources']))
        self.assertIn(source, current['sources'])
        self.assertEqual(self.proposed(), []); self.assertNotIn('waiting_for_user', self.core.discover())
        self.rejected(ValueError, 'already accepted', lambda: self.reply(result['proposal_id'], 'decline'))

    def test_a_declined_change_leaves_the_claim_and_needs_new_evidence_to_return(self):
        claim = self.loan(); source = self.notice(); before = self.row(claim)
        proposal = self.propose(claim, {'stage': 'ready'}, source)['proposal_id']
        self.assertEqual(self.propose(claim, {'stage': 'ready'}, source), {'proposal_id': proposal, 'approval': 'proposed',
                                                                           'status': 'already_waiting'})
        self.assertEqual(self.reply(proposal, 'decline')['status'], 'declined')
        self.assertEqual((self.row(claim), self.proposed()), (before, []))
        self.rejected(ValueError, 'already declined', lambda: self.propose(claim, {'stage': 'ready'}, source))
        self.assertEqual(self.propose(claim, {'stage': 'ready'}, self.notice('Really ready.'))['status'], 'waiting')

    def test_only_the_present_user_answers(self):
        claim = self.loan(); proposal = self.propose(claim, {'stage': 'ready'})['proposal_id']; words = self.owner()
        for engine in (self.scheduled, self.w, Evolution(self.root)):
            for answer in ('accept', 'decline'):
                self.rejected(PermissionError, '', lambda: self.reply(proposal, answer, engine, words))
        self.rejected(ValueError, 'entity handle', lambda: self.reply(proposal, approval={**words, 'approved_by': 'the user'}))
        with self.assertRaises(ValueError):
            self.reply(proposal, 'maybe', approval=words)

    def test_a_proposal_carries_no_approval_and_passes_the_ordinary_checks(self):
        claim = self.loan(); words = self.owner()
        self.rejected(ValueError, 'explicit', lambda: self.update(claim, {'stage': 'ready'}, approval='proposed', **words))
        self.rejected(ValueError, 'does not fit', lambda: self.propose(claim, {'colour': 'blue'}))
        self.rejected(ValueError, 'already holds', lambda: self.propose(claim, {'stage': 'requested'}))
        gone = self.notice(); self.withdraw(gone)
        self.rejected(ValueError, 'still available', lambda: self.propose(claim, {'stage': 'ready'}, gone))

    def test_a_later_change_settles_what_it_touches_and_nothing_else(self):
        claim = self.loan(); stage = self.propose(claim, {'stage': 'ready'})['proposal_id']
        shelf = self.propose(claim, {'shelf': 'B2'})['proposal_id']
        status = lambda: {k: v['status'] for k, v in self.e.store.read()[1]['claim_proposals'].items()}
        self.approve(claim, {'stage': 'ready'})
        self.assertEqual(status(), {stage: 'accepted', shelf: 'waiting'})
        self.assertEqual([p['stale'] for p in self.proposed()], [False])
        self.approve(claim, {'shelf': 'C3'})
        self.assertEqual(status(), {stage: 'accepted', shelf: 'superseded'})

    def test_a_change_to_an_approved_claim_can_wait_for_the_user(self):
        claim = self.loan(); self.approve(claim, {'stage': 'ready'})
        self.rejected(PermissionError, 'proposed', lambda: self.update(claim, {'stage': 'lent'}))
        self.reply(self.propose(claim, {'stage': 'lent'}, engine=self.scheduled)['proposal_id'])
        self.assertEqual(self.read(claim)['value']['stage'], 'lent')

    def test_a_proposed_new_claim_is_no_claim_until_accepted(self):
        self.loan(); source = self.notice()
        result = self.scheduled.capture_claim(self.op(), 'library', 'Quiet Harbours', 'loan', {**VALUE, 'title': 'Quiet Harbours'},
                                              [source], self.rev(), approval='proposed')['result']
        self.assertEqual((len(self.view()['matches']), len(self.e.store.read()[1]['claims'])), (1, 1))
        self.assertEqual(self.agent.query_domain('library', subject='Quiet Harbours')['proposed'][0]['proposal_id'], result['proposal_id'])
        accepted = self.reply(result['proposal_id'])
        current = self.read(accepted['claim_id'])
        self.assertEqual((current['subject'], current['approval']), ('Quiet Harbours', 'explicit'))
        self.assertEqual(self.proposed(), [])

    def test_a_proposal_whose_source_or_claim_is_withdrawn_is_hidden_and_cannot_be_accepted(self):
        claim = self.loan(); source = self.notice('Private fixture note.')
        proposal = self.propose(claim, {'stage': 'private-stage'}, source)['proposal_id']; self.withdraw(source)
        self.assertNotIn('private-stage', json.dumps(self.view()))
        self.rejected(ValueError, 'withdrawn', lambda: self.reply(proposal))
        self.assertEqual(self.reply(proposal, 'decline')['status'], 'declined')

    def test_an_older_release_reads_past_proposals_and_rules(self):
        """Neither is stored among the claims, so a rolled-back release never takes a proposal as in force."""
        claim = self.loan(); self.move(claim, self.rule()); self.propose(claim, {'stage': 'lent'})
        state = self.e.store.read()[1]
        self.assertEqual(state['claims'][claim]['versions'][-1]['value']['stage'], 'ready')
        self.assertTrue(state['claims'][claim]['versions'][-1]['protected'])
        self.assertLessEqual(state['evolution_format'], 5)
        self.assertNotIn('lent', json.dumps(state['claims']))


class RecordApprovalTests(Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.unattended = Core(self.root, writable=True, can_execute=True, can_review=False, unattended=True)
        self.applier = Core(self.root, writable=True, can_execute=True, can_review=False)

    def head(self):
        return self.core.store.read()[0]

    def words(self, *args):
        approval = self.owner(*args)
        return {'approved_by': approval['approved_by'], 'approval_sources': [approval['approval_sources'][0]['source_id']]}

    def decide(self, core=None, **details):
        return (core or self.core).record_decision(self.op(), 'library', 'Tidal Atlas', 'Renew it once', [self.source['source_id']],
                                                   self.head(), **details)['result']

    def found(self, record):
        return self.core.get_context(record)['matches'][0]

    def test_a_decision_records_its_level_person_and_words(self):
        self.assertEqual(self.decide(status='proposed', proposed_by='Fixture agent')['approval'], 'proposed')
        self.assertEqual(self.decide(status='stated', decided_by='The fictional committee')['approval'], 'none')
        words = self.words(); made = self.decide(approval='explicit', **words)
        shown = self.found(made['source_id'])
        self.assertEqual((shown['approval'], shown['approved_by'], shown['approval_sources'], shown['decided_by'], shown['approval_evidence']),
                         ('explicit', words['approved_by'], words['approval_sources'], words['approved_by'], 'available'))
        self.assertIn(words['approval_sources'][0], shown['sources'])

    def test_a_decision_without_valid_words_is_not_explicit(self):
        words = self.words(); other = self.core.capture_entity('other', 'Fictional vendor', [self.source['source_id']], self.head())
        gone = self.words(); self.withdraw({'source_id': gone['approval_sources'][0]})
        record = self.decide(status='proposed')
        for label, details in {
            'no person': {**words, 'approved_by': None}, 'text': {**words, 'approved_by': 'the user'}, 'no words': {'approved_by': words['approved_by']},
            'unknown person': {**words, 'approved_by': 'ent-' + '0' * 16}, 'withdrawn': gone,
            'a record': {**words, 'approval_sources': [record['source_id']]}, 'proposed': {**words, 'status': 'proposed'},
            "someone else's decision": {**words, 'decided_by': other['result']['entity_id']},
        }.items():
            with self.subTest(label), self.assertRaises(ValueError):
                self.decide(approval='explicit', **details)
        for approval in ('standing', 'proposed'):
            with self.subTest(approval), self.assertRaises(ValueError):
                self.decide(approval=approval, decided_by='Someone')
        with self.assertRaises(ValueError):
            self.decide(decided_by='Someone', **words)

    def correct(self, record, core=None, **changes):
        return (core or self.core).correct_record(self.op(), record, 'Fictional fix', self.head(), **changes)['result']

    def test_an_approved_decision_changes_only_with_the_users_word(self):
        made = self.decide(approval='explicit', **self.words())['source_id']
        with self.assertRaisesRegex(PermissionError, 'only with their word'):
            self.correct(made, text='Renew it twice')
        words = self.words('Fixture agent: Twice then? Fictional owner: Yes, twice.')
        fixed = self.correct(made, text='Renew it twice', approval='explicit', **words)
        self.assertEqual((fixed['approval'], fixed['approval_sources']), ('explicit', words['approval_sources']))

    def test_the_users_answer_resolves_a_proposed_decision(self):
        made = self.decide(status='proposed', proposed_by='Fixture agent')['source_id']; words = self.words()
        with self.assertRaisesRegex(ValueError, 'status=confirmed'):
            self.correct(made, approval='explicit', **words)
        fixed = self.correct(made, status='confirmed', approval='explicit', **words)
        self.assertEqual((fixed['approval'], fixed['decided_by'], fixed['proposed_by']), ('explicit', words['approved_by'], 'Fixture agent'))

    def legacy(self, collection, key, row):
        self.core.store.transact(self.op(), {'fixture': key}, self.head(), lambda state, _: state.setdefault(collection, {}).update({key: row}) or {})

    def test_records_saved_before_levels_read_as_their_own_wording_says(self):
        base = {'kind': 'decision', 'domain': 'library', 'subject': 'Tidal Atlas', 'text': 'Old choice', 'sources': [self.source['source_id']]}
        for status, level in (('proposed', 'proposed'), ('stated', 'explicit'), ('confirmed', 'explicit')):
            key = 'old-' + status
            self.legacy('events', key, {**base, 'source_id': key, 'status': status, 'proposed_by': None,
                                        'decided_by': None if status == 'proposed' else 'Fictional owner'})
            shown = self.found(key)
            self.assertEqual((shown['approval'], shown.get('approval_evidence')), (level, 'not_recorded' if level == 'explicit' else None))
            self.assertNotIn('approved_by', shown)
            self.assertNotIn('approval', self.core.store.read()[1]['events'][key])
        # An unattended run may not touch one the user made. A present agent may fix it, and then answers for the text.
        with self.assertRaises(PermissionError):
            self.correct('old-stated', self.unattended, text='New choice')
        self.assertEqual(self.correct('old-stated', text='Old choice, typo fixed')['approval'], 'none')
        for key, extra, level in (('old-run', {'executed_by': 'op-x'}, 'explicit'), ('old-preview', {}, 'proposed')):
            self.legacy('proposals', key, {'proposal_id': key, 'domain': 'inventory', 'action': 'move', 'arguments': {'note': 'private'},
                                           'preview': {}, 'base_revision': 'x', **extra})
            shown = self.found(key)
            self.assertEqual(shown['approval'], level); self.assertNotIn('private', json.dumps(shown))

    def test_unattended_runs_record_no_approval_on_any_record(self):
        words = self.words(); core = self.unattended; old = self.decide(approval='explicit', **words)['source_id']
        a, b = (self.core.capture_entity(self.op(), f'Handle {n}', [self.source['source_id']], self.head())['result']['entity_id'] for n in 'ab')
        waiting = self.decide(status='proposed')['source_id']
        actions = {
            'explicit decision': lambda: self.decide(core, approval='explicit', **words),
            'confirmed decision': lambda: self.decide(core, status='confirmed', decided_by='Fictional owner'),
            'correcting an approved decision': lambda: self.correct(old, core, text='Other', approval='explicit', **words),
            'answering a proposed decision': lambda: self.correct(waiting, core, status='stated', decided_by='Someone'),
            'merge': lambda: core.confirm_identity(self.op(), [{'entity_id': a, 'other_id': b, 'answer': 'same'}], self.head(), **words),
            'different': lambda: core.confirm_identity(self.op(), [{'entity_id': a, 'other_id': b, 'answer': 'different'}], self.head(), **words),
            'execution': lambda: core.execute_operation(self.op(), 'any', self.head(), True, **words),
        }
        before = self.head()
        for label, action in actions.items():
            with self.subTest(label), self.assertRaisesRegex(PermissionError, 'user present'):
                action()
        self.assertEqual(self.head(), before)
        self.assertEqual(self.decide(core, decided_by='The fictional committee')['approval'], 'none')
        self.assertEqual(self.decide(core, status='proposed')['approval'], 'proposed')

    def test_an_identity_merge_needs_and_shows_the_users_word(self):
        a, b, c = (self.core.capture_entity(self.op(), f'Handle {n}', [self.source['source_id']], self.head())['result']['entity_id'] for n in 'abc')
        merge = lambda other, **approval: self.core.confirm_identity(self.op(), [{'entity_id': a, 'other_id': other, 'answer': 'same'}],
                                                                     self.head(), **approval)
        with self.assertRaisesRegex(ValueError, 'approved_by'):
            merge(b)
        self.assertNotIn('merged_into', self.core.store.read()[1]['entities'][b])
        words = self.words(); merge(b, **words)
        shown, = self.found(a)['merge_approvals']
        self.assertEqual(shown, {'pair': [a, b], 'approval': 'explicit', 'approval_evidence': 'available',
                                 'approval_trust': 'trusted', **words})
        import entity_domain
        with self.assertRaises(PermissionError):
            entity_domain.settle(dict(self.core.store.read()[1]), 'k', a, c, 'same', 'judge:rules', None, 'r')
        merge(c, **words)
        def older(state, _):
            for row in state['identity_decisions'].values():
                if c in row['pair']:
                    for key in ('approval', 'approved_by', 'approval_sources'): row.pop(key)
            return {}
        self.core.store.transact(self.op(), {'fixture': 'older'}, self.head(), older)
        old, = [m for m in self.found(a)['merge_approvals'] if c in m['pair']]
        self.assertEqual((old['approval'], old['approval_evidence']), ('explicit', 'not_recorded'))

    def test_an_operation_is_proposed_until_the_saved_yes_executes_it(self):
        import recipe_domain
        with patch.object(recipe_domain, 'preview', return_value={'effect': 'fictional'}), \
                patch.object(recipe_domain, 'apply_operation', return_value={'effect': 'fictional'}) as applied:
            preview = lambda: self.applier.propose_operation(self.op(), 'archive_recipe', {'recipe_id': 'soup'}, self.head())['result']
            run = lambda proposal, **approval: self.applier.execute_operation(self.op(), proposal, self.head(), True, **approval)
            words = self.words(); made = preview()
            self.assertEqual((made['approval'], self.found(made['proposal_id'])['approval']), ('proposed', 'proposed'))
            with self.assertRaisesRegex(ValueError, 'approved_by'):
                run(made['proposal_id'])
            with self.assertRaises(PermissionError):
                self.unattended.execute_operation(self.op(), made['proposal_id'], self.head(), True, **words)
            # The answer to a preview is saved after it, so a saved input leaves the preview current.
            words = {**words, 'approval_sources': [self.note('Fixture agent: Archive it? Fictional owner: Yes.', trust='trusted')['source_id']]}
            applied.assert_not_called()
            done = run(made['proposal_id'], **words)['result']
            self.assertEqual({k: done[k] for k in ('approval', 'approved_by', 'approval_sources')}, {'approval': 'explicit', **words})
            shown = self.found(made['proposal_id'])
            self.assertEqual((shown['approval'], shown['approved_by'], shown['approval_evidence']), ('explicit', words['approved_by'], 'available'))
            with self.assertRaisesRegex(ValueError, 'stale'):
                run(made['proposal_id'], **words)
            # Anything else that changed since the preview still makes it stale.
            second = preview(); self.decide(status='proposed')
            with self.assertRaisesRegex(ValueError, 'stale'):
                run(second['proposal_id'], **words)
            applied.assert_called_once()
