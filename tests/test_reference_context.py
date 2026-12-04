"""Reference-first contract, using synthetic sources only."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from reference_context import CORE_VERSION, Context, Evidence, ExactIdentifier, Fact, _core_version, initialize, upgrade


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'context'
        initialize(self.root)
        self.now = 100000.0
        self.c = Context(self.root, writable=True, actor='a', clock=lambda: self.now)
        self.n = 0

    def write(self, method, **kw):
        self.n += 1
        return getattr(self.c, method)(operation_id=f'op-{self.n}',
            expected_revision=self.c.discover()['revision'], **kw)['result']

    def source(self, external_id='T-1', connector='support'):
        return self.write('register_source', connector=connector, external_id=external_id,
            url='https://support.example.invalid/tickets/' + external_id)['source_id']

    def check(self, sid, revision='1', **kw):
        return self.write('record_check', source_id=sid, status='available',
                          source_revision=revision, **kw)['check_id']

    def finding(self, sid, summary='Export must retain account boundaries.', key='export', **kw):
        check = self.check(sid)
        return self.write('save_finding', key=key, summary=summary,
                          evidence=[Evidence(check_id=check, locator='comment:3')], **kw)['finding_id']

    def job(self, **kw):
        return self.write('enqueue_refresh', connector='support', scope='project:demo',
            query='export', window_start='2026-12-01T00:00:00Z',
            window_end='2026-12-03T00:00:00Z', **kw)['work_id']

    def test_fact_bindings_survive_fresh_reader_search_and_review(self):
        source = self.source()
        work = self.job()
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        check = self.check(source, work_id=work, attempt=attempt)
        evidence = [Evidence(check_id=check, locator='line:2'), Evidence(check_id=check, locator='line:3')]
        facts = [dict(text='Fictional bundles have a 42 MB maximum.', evidence_index=0),
                 dict(text='The fictional archive contains seven bundles.', evidence_index=1)]
        fid = self.write('save_finding', key='brief', summary='Concise source overview.', evidence=evidence, facts=facts)['finding_id']
        fresh = Context(self.root, actor='fresh-reader', clock=lambda: self.now)
        finding = fresh.get_context('42 MB')['findings'][0]
        self.assertEqual(finding['finding_id'], fid)
        self.assertEqual(finding['facts'], facts)
        self.assertEqual(finding['evidence'][finding['facts'][0]['evidence_index']]['locator'], 'line:2')
        self.assertEqual(finding['evidence'][finding['facts'][1]['evidence_index']]['locator'], 'line:3')
        review = self.c.review_refresh(work, attempt)
        self.assertEqual(review['items'][1]['finding']['facts'], facts)
        revised = [facts[0], dict(text='The fictional archive contains eight bundles.', evidence_index=1)]
        self.write('save_finding', key='brief', summary='Concise source overview.', evidence=evidence, facts=revised)
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.write('finish_refresh', work_id=work, attempt=attempt, coverage='complete', review_tokens=[review['review_token']])
        self.finish(work_id=work, attempt=attempt, coverage='complete')
        for result in (self.c.discover(), self.c.get_context('missing')):
            self.assertIn('actually inspected', result['absence_guidance'])
            self.assertIn('not runtime proof', result['absence_guidance'])
        self.assertIn('not runtime proof', review['absence_guidance'])

    def test_facts_require_explicit_retention_and_preserve_retry_receipts(self):
        evidence = [Evidence(check_id=self.check(self.source()), locator='line:2')]
        args = dict(key='brief', summary='Concise source overview.', evidence=evidence)
        facts = [dict(text='Fictional bundles have a 42 MB maximum.', evidence_index=0)]
        revision = self.c.discover()['revision']
        receipt = self.c.save_finding(operation_id='facts-retry', expected_revision=revision, **args, facts=facts)
        self.assertEqual(receipt, self.c.save_finding(operation_id='facts-retry', expected_revision=revision, **args, facts=facts))
        with self.assertRaisesRegex(ValueError, 'different arguments'):
            self.c.save_finding(operation_id='facts-retry', expected_revision=revision, **args, facts=[])
        before = self.c._read()
        with self.assertRaisesRegex(ValueError, 'Existing facts'):
            self.write('save_finding', **args)
        self.assertEqual(self.c._read(), before)
        self.write('save_finding', **args, facts=[])
        self.assertEqual(self.c.get_context(receipt['result']['finding_id'])['findings'][0]['facts'], [])
        with self.c.connection() as db:
            self.assertNotIn('42 MB', str(db.execute('SELECT response FROM receipts').fetchall()))

    def test_user_fact_correction_conflict_search_and_revalidation(self):
        source = self.source()
        evidence = [Evidence(check_id=self.check(source), locator='line:2')]
        original = [dict(text='The fictional limit is 42 MB.', evidence_index=0)]
        fid = self.write('save_finding', key='brief', summary='Concise source overview.', evidence=evidence, facts=original)['finding_id']
        self.write('correct_finding', finding_id=fid, summary='User corrected this overview.', reason='Explicit user request.',
                   facts=[dict(text='The fictional limit is 84 MB.')])
        corrected = self.c.get_context(fid)['findings'][0]
        self.assertEqual(corrected['facts'], [dict(text='The fictional limit is 84 MB.', basis='user_correction')])
        self.assertEqual(corrected['freshness'], 'needs_verification')
        # An unrelated user correction must not erase existing corrected facts.
        self.write('correct_finding', finding_id=fid, summary=corrected['summary'], reason='Preserve the explicit fact correction.')
        self.assertEqual(self.c.get_context(fid)['findings'][0]['facts'], corrected['facts'])
        source2 = self.source('T-2')
        evidence2 = [Evidence(check_id=self.check(source2), locator='line:9')]
        conflict = self.write('save_finding', key='brief', summary=corrected['summary'], evidence=evidence2, facts=original)
        self.assertEqual(conflict['status'], 'conflict')
        found = self.c.get_context('42 MB')
        self.assertEqual(found['findings'][0]['facts'], corrected['facts'])
        self.assertEqual(found['findings'][0]['candidate']['facts'], original)
        self.assertEqual({s['source_id'] for s in found['sources']}, {source, source2})
        self.assertEqual(self.write('save_finding', key='brief', summary=corrected['summary'], evidence=evidence2,
            facts=[dict(text='The fictional limit is 84 MB.', evidence_index=0)])['status'], 'updated')
        confirmed = self.c.get_context(fid)['findings'][0]
        self.assertTrue(confirmed['human_corrected'])
        self.assertEqual(confirmed['freshness'], 'verified')
        self.assertNotIn('basis', confirmed['facts'][0])
        self.assertEqual(self.write('save_finding', key='brief', summary=corrected['summary'], evidence=evidence2, facts=[])['status'], 'conflict')
        self.write('correct_finding', finding_id=fid, summary=corrected['summary'], reason='User explicitly removed the fact.', facts=[])
        self.assertEqual(self.c.get_context(fid)['findings'][0]['facts'], [])

    def test_invalid_facts_and_unavailable_evidence_are_atomic(self):
        source = self.source()
        check = self.check(source)
        args = dict(key='brief', summary='Concise source overview.', evidence=[Evidence(check_id=check, locator='line:2')])
        fid = self.write('save_finding', **args, facts=[dict(text='Supported fictional fact.', evidence_index=0)])['finding_id']
        invalid = ([dict(text='Out of bounds.', evidence_index=1)], [dict(text='   ', evidence_index=0)],
                   [dict(text='x' * 301, evidence_index=0)], [dict(text='Repeated.', evidence_index=0)] * 9,
                   [dict(text='Wrong origin.', evidence_index=0, basis='user_correction')])
        for facts in invalid:
            before = self.c._read()
            with self.subTest(facts=facts), self.assertRaises(ValueError):
                self.write('save_finding', **(args | {'summary': 'Must not persist.'}), facts=facts)
            self.assertEqual(self.c._read(), before)
        for facts in ([dict(text='Bad correction.', evidence_index=0)], [dict(text='   ')], [dict(text='x' * 301)], [dict(text='Too many.')] * 9):
            before = self.c._read()
            with self.assertRaises(ValueError):
                self.write('correct_finding', finding_id=fid, summary='Must not persist.', reason='Rejected correction.', facts=facts)
            self.assertEqual(self.c._read(), before)
        unavailable = self.write('record_check', source_id=source, status='unavailable')['check_id']
        before = self.c._read()
        with self.assertRaisesRegex(ValueError, 'available check'):
            self.write('save_finding', **(args | {'evidence': [Evidence(check_id=unavailable, locator='line:2')]}),
                       facts=[dict(text='Cannot read the source.', evidence_index=0)])
        self.assertEqual(self.c._read(), before)
        current = self.check(source)
        other = Context(self.root, writable=True, actor='other', clock=lambda: self.now)
        with self.assertRaisesRegex(ValueError, 'this worker/session'):
            other.save_finding(operation_id='foreign', expected_revision=other.discover()['revision'],
                               **(args | {'evidence': [Evidence(check_id=current, locator='line:2')]}),
                               facts=[dict(text='Wrong actor.', evidence_index=0)])

    def test_format_three_upgrade_does_not_invent_fact_bindings(self):
        source = self.source()
        args = dict(operation_id='legacy-metadata-save', expected_revision=self.c.discover()['revision'],
            key='brief', summary='Legacy unbound ordinary claim.', evidence=[Evidence(check_id=self.check(source), locator='line:2')],
            source_metadata=self.metadata(), decision_details=[])
        args['expected_revision'] = self.c.discover()['revision']
        receipt = self.c.save_finding(**args)
        fid = receipt['result']['finding_id']
        with self.c.connection() as db:
            state = json.loads(db.execute('SELECT state FROM workspace').fetchone()[0])
            state['findings'][fid].pop('facts')
            raw = json.dumps(state)
            db.execute('UPDATE workspace SET state=?', (raw,))
            db.execute('PRAGMA user_version=3')
            db.commit()
        with self.assertRaisesRegex(ValueError, 'Unsupported'):
            self.c.get_context(fid)
        self.assertEqual(upgrade(self.root), {'workspace_format': 4, 'status': 'upgraded', 'previous_format': 3})
        with self.c.connection() as db:
            self.assertEqual(db.execute('SELECT state FROM workspace').fetchone()[0], raw)
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 4)
        self.assertNotIn('facts', self.c.get_context(fid)['findings'][0])
        self.assertEqual(self.c.save_finding(**args), receipt)

    def test_version_loader_and_schema_recovery_guidance(self):
        self.assertEqual(self.c.discover()['core_version'], CORE_VERSION)
        fixture = Path(self.tmp.name) / 'version-only'
        fixture.mkdir()
        (fixture / 'VERSION').write_text('2.3.4.dev5\n')
        self.assertEqual(_core_version(fixture), '2.3.4.dev5')
        (fixture / 'BUILD.json').write_text(json.dumps({'version': '2.3.5'}))
        self.assertEqual(_core_version(fixture), '2.3.5')
        (fixture / 'VERSION').unlink()
        self.assertEqual(_core_version(fixture), '2.3.5')
        for value in ('{}', '{broken', '{"version":null}'):
            (fixture / 'BUILD.json').write_text(value)
            with self.assertRaisesRegex(ValueError, 'metadata'):
                _core_version(fixture)
        evidence_schema = Evidence.model_json_schema()['properties']
        self.assertIn('Unavailable/deleted', evidence_schema['check_id']['description'])
        self.assertIn('this actor/session', evidence_schema['check_id']['description'])
        identifier_schema = ExactIdentifier.model_json_schema()['properties']['value']
        self.assertEqual(identifier_schema['pattern'], r'^\S+$')
        self.assertIn('Do not remove spaces', identifier_schema['description'])
        self.assertIn('specific claim', Fact.model_json_schema()['properties']['evidence_index']['description'])

    def test_claim_citation_projection_is_exact_read_only_and_preserves_corrections(self):
        source = self.source()
        work = self.job()
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        check = self.check(source, work_id=work, attempt=attempt)
        refs = [Evidence(check_id=check, locator=f'line:{i}') for i in range(1, 5)]
        args = dict(key='brief', summary='Concise fictional overview.', evidence=refs,
                    facts=[dict(text='The fictional limit is 42 MB.', evidence_index=1)],
                    decision_details=[dict(category='unknown', text='No delivery date accepted.', evidence_index=3)])
        fid = self.write('save_finding', **args)['finding_id']
        before = (self.root / 'context.sqlite3').read_bytes()
        got = self.c.get_context(fid)['findings'][0]
        claims = got['claim_citations']
        self.assertEqual([(c['kind'], c['index'], c['citation']['locator']) for c in claims],
                         [('fact', 0, 'line:2'), ('decision_detail', 0, 'line:4')])
        self.assertEqual(claims[0]['citation'], got['evidence'][1] | {'url': 'https://support.example.invalid/tickets/T-1'})
        self.assertTrue(all(c['basis'] == 'source' for c in claims))
        reviewed = next(i['finding'] for i in self.c.review_refresh(work, attempt)['items'] if i['type'] == 'finding')
        self.assertEqual(reviewed['claim_citations'], claims)
        self.assertEqual((self.root / 'context.sqlite3').read_bytes(), before)
        self.assertNotIn('claim_citations', self.c._read()[1]['findings'][fid])
        self.write('correct_finding', finding_id=fid, summary=args['summary'], reason='Explicit user correction.',
                   facts=[dict(text='The fictional limit is 84 MB.')],
                   decision_details=[dict(category='unknown', text='User says timing remains unknown.')])
        self.assertEqual(self.write('save_finding', **args)['status'], 'conflict')
        before = (self.root / 'context.sqlite3').read_bytes()
        got = self.c.get_context(fid)['findings'][0]
        self.assertTrue(all(c['basis'] == 'user_correction' and c['citation'] is None for c in got['claim_citations']))
        self.assertEqual(got['candidate']['claim_citations'], claims)
        self.assertEqual(got['facts'], [dict(text='The fictional limit is 84 MB.', basis='user_correction')])
        self.assertEqual(got['candidate']['facts'], args['facts'])
        reviewed = next(i['finding'] for i in self.c.review_refresh(work, attempt)['items'] if i['type'] == 'finding')
        self.assertEqual(reviewed['candidate']['claim_citations'], claims)
        self.assertEqual((self.root / 'context.sqlite3').read_bytes(), before)

    def metadata(self, evidence_index=0):
        # Fictional fixture: source mention, target not fetched; dates are distinct.
        return dict(
            related_links=[dict(url='https://engineering.example.invalid/issues/ENG-21',
                external_id='ENG-21', label='Engineering follow-up', target_status='not_fetched', evidence_index=evidence_index)],
            historical_dates=[dict(role='reported_at', value='2026-01-02', evidence_index=evidence_index),
                dict(role='archive_captured_at', value='2026-03-04T12:00:00Z', evidence_index=evidence_index)],
            exact_identifiers=[dict(kind='event_name', value='parcel.transport.arrived', evidence_index=evidence_index)])

    def test_source_metadata_search_provenance_and_refresh_review(self):
        sid = self.source()
        work = self.job()
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        check = self.check(sid, work_id=work, attempt=attempt)
        args = dict(key='arrival', summary='Historical source reports an arrival question.',
            evidence=[Evidence(check_id=check, locator='archive-lines:2-9')], source_metadata=self.metadata())
        fid = self.write('save_finding', **args)['finding_id']
        for query in ('ENG-21', 'parcel.transport.arrived', '2026-01-02'):
            self.assertEqual(self.c.get_context(query)['findings'][0]['finding_id'], fid)
        finding = self.c.get_context(fid)['findings'][0]
        self.assertEqual(finding['source_metadata'], self.metadata())
        self.assertEqual(finding['evidence'][0]['checked_at'], self.now)
        self.assertEqual(finding['verified_at'], self.now)
        # Merely mentioning an engineering link never registers/checks its target.
        self.assertEqual(self.c.discover()['counts']['sources'], 1)
        self.assertEqual(finding['source_metadata']['related_links'][0]['target_status'], 'not_fetched')
        review = self.c.review_refresh(work, attempt)
        self.assertEqual(review['items'][1]['finding']['source_metadata'], self.metadata())
        changed = self.metadata()
        changed['historical_dates'][0]['value'] = '2026-01-03'
        self.write('save_finding', **(args | {'source_metadata': changed}))
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.write('finish_refresh', work_id=work, attempt=attempt, coverage='complete',
                       review_tokens=[review['review_token']])
        self.finish(work_id=work, attempt=attempt, coverage='complete')

    def test_metadata_omission_explicit_clear_and_retry(self):
        sid = self.source()
        args = dict(key='arrival', summary='Historical source.',
                    evidence=[Evidence(check_id=self.check(sid), locator='p1')])
        revision = self.c.discover()['revision']
        first = self.c.save_finding(operation_id='metadata-retry', expected_revision=revision,
                                   **args, source_metadata=self.metadata())
        self.assertEqual(first, self.c.save_finding(operation_id='metadata-retry', expected_revision=revision,
                                                  **args, source_metadata=self.metadata()))
        changed = self.metadata()
        changed['exact_identifiers'][0]['value'] = 'parcel.transport.departed'
        with self.assertRaisesRegex(ValueError, 'different arguments'):
            self.c.save_finding(operation_id='metadata-retry', expected_revision=revision, **args, source_metadata=changed)
        with self.assertRaisesRegex(ValueError, 'source_metadata'):
            self.write('save_finding', **args)
        with self.assertRaises(ValueError):
            self.write('save_finding', **args, source_metadata={'exact_identifiers': []})
        empty = dict(related_links=[], historical_dates=[], exact_identifiers=[])
        self.write('save_finding', **args, source_metadata=empty)
        self.assertEqual(self.c.get_context(first['result']['finding_id'])['findings'][0]['source_metadata'], empty)
        # Metadata contents are not retained in operation receipts after removal.
        with self.c.connection() as db:
            receipts = str(db.execute('SELECT response FROM receipts').fetchall())
        self.assertNotIn('ENG-21', receipts)
        self.assertNotIn('parcel.transport.arrived', receipts)

    def test_metadata_user_correction_protected_and_revalidated(self):
        sid = self.source()
        evidence = [Evidence(check_id=self.check(sid), locator='p1')]
        fid = self.write('save_finding', key='arrival', summary='Historical source.', evidence=evidence,
                         source_metadata=self.metadata())['finding_id']
        user_metadata = {name: [{k: v for k, v in item.items() if k != 'evidence_index'} for item in items]
                         for name, items in self.metadata().items()}
        user_metadata['exact_identifiers'][0]['value'] = 'parcel.transport.corrected'
        self.write('correct_finding', finding_id=fid, summary='User corrected the identifier.',
                   reason='Explicit correction.', source_metadata=user_metadata)
        corrected = self.c.get_context(fid)['findings'][0]
        for items in corrected['source_metadata'].values():
            for item in items:
                self.assertEqual(item['basis'], 'user_correction')
                self.assertNotIn('evidence_index', item)
        conflict = self.write('save_finding', key='arrival', summary=corrected['summary'], evidence=evidence,
                              source_metadata=self.metadata())
        self.assertEqual(conflict['status'], 'conflict')
        self.assertEqual(self.c.get_context('parcel.transport.arrived')['findings'][0]['finding_id'], fid)
        rebound = {name: [item | {'evidence_index': 0} for item in items] for name, items in user_metadata.items()}
        confirmed = self.write('save_finding', key='arrival', summary=corrected['summary'], evidence=evidence,
                               source_metadata=rebound)
        self.assertEqual(confirmed['status'], 'updated')
        self.assertEqual(self.c.get_context(fid)['findings'][0]['freshness'], 'verified')
        self.write('correct_finding', finding_id=fid, summary='User removed the metadata.', reason='Explicit correction.',
                   source_metadata=dict(related_links=[], historical_dates=[], exact_identifiers=[]))
        self.assertFalse(any(self.c.get_context(fid)['findings'][0]['source_metadata'].values()))

    def test_metadata_bounds_dates_identifiers_and_link_security(self):
        sid = self.source()
        args = dict(key='arrival', summary='Historical source.', evidence=[Evidence(check_id=self.check(sid), locator='p1')])
        rejected = []
        for group, field, value in [
            ('related_links', 'target_status', 'verified'),
            ('related_links', 'url', 'https://@engineering.example.invalid/a'),
            ('related_links', 'url', 'https://engineering.example.invalid/\\@evil.invalid/a'),
            ('related_links', 'url', 'https://engineering.example.invalid/a?token=secret'),
            ('related_links', 'url', 'https://engineering.example.invalid/a\n'),
            ('historical_dates', 'value', '2026-02-30'),
            ('historical_dates', 'value', '2026-01-02T12:00:00'),
            ('historical_dates', 'role', 'checked_at'),
            ('exact_identifiers', 'value', 'parcel event body'),
            ('exact_identifiers', 'evidence_index', 1),
            ('exact_identifiers', 'value', 'x' * 201),
        ]:
            metadata = self.metadata()
            metadata[group][0][field] = value
            rejected.append(metadata)
        metadata = self.metadata()
        metadata['related_links'] *= 9
        rejected.append(metadata)
        metadata = self.metadata()
        metadata['exact_identifiers'][0]['body'] = 'RAW_METADATA_SENTINEL'
        rejected.append(metadata)
        for metadata in rejected:
            with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                self.write('save_finding', **args, source_metadata=metadata)
        self.assertEqual(self.c.discover()['counts']['findings'], 0)
        self.assertNotIn(b'RAW_METADATA_SENTINEL', self.c.path.read_bytes())

    def test_related_section_anchors_preserved_without_relaxing_source_urls(self):
        sid = self.source()
        evidence = [Evidence(check_id=self.check(sid), locator='p1')]
        url = 'https://docs.example.invalid/events#parcel-transport-arrived'
        metadata = self.metadata()
        metadata['related_links'][0]['url'] = url
        fid = self.write('save_finding', key='anchor', summary='Source mentions a section.',
                         evidence=evidence, source_metadata=metadata)['finding_id']
        self.assertEqual(self.c.get_context(fid)['findings'][0]['source_metadata']['related_links'][0]['url'], url)
        self.assertEqual(self.c.get_context(url)['findings'][0]['finding_id'], fid)
        for fragment in ('authentication', 'api-keys', '1-introduction', 'Section.name:part_1'):
            candidate = 'https://docs.example.invalid/events#' + fragment
            metadata['related_links'][0]['url'] = candidate
            self.write('save_finding', key='anchor', summary='Source mentions a section.',
                       evidence=evidence, source_metadata=metadata)
            self.assertEqual(self.c.get_context(fid)['findings'][0]['source_metadata']['related_links'][0]['url'], candidate)
        for fragment in ('', 'access_token=secret', 'section?token=secret', 'section/child', 'section&other',
                         'section%20name', 'section name', 'section\nname', 's' * 201):
            candidate = 'https://docs.example.invalid/events#' + fragment
            metadata['related_links'][0]['url'] = candidate
            with self.subTest(fragment=fragment), self.assertRaises(ValueError):
                self.write('save_finding', key='anchor', summary='Source mentions a section.',
                           evidence=evidence, source_metadata=metadata)
        for candidate in (url, 'https://docs.example.invalid/events#'):
            with self.assertRaises(ValueError):
                self.write('register_source', connector='docs', external_id='section', url=candidate)

    def test_format_two_upgrade_preserves_state_and_receipts(self):
        fid = self.finding(self.source())
        args = dict(operation_id='legacy-correction', expected_revision=self.c.discover()['revision'],
                    finding_id=fid, summary='Legacy user correction.', reason='User request.')
        receipt = self.c.correct_finding(**args)
        with self.c.connection() as db:
            state = json.loads(db.execute('SELECT state FROM workspace').fetchone()[0])
            state['findings'][fid].pop('source_metadata')
            raw = json.dumps(state)
            db.execute('UPDATE workspace SET state=?', (raw,))
            db.execute('PRAGMA user_version=2')
            db.commit()
        with self.assertRaisesRegex(ValueError, 'Unsupported'):
            self.c.discover()
        self.assertEqual(upgrade(self.root), {'workspace_format': 4, 'status': 'upgraded', 'previous_format': 2})
        with self.c.connection() as db:
            self.assertEqual(db.execute('SELECT state FROM workspace').fetchone()[0], raw)
        self.assertEqual(self.c.correct_finding(**args), receipt)
        self.assertNotIn('source_metadata', self.c.get_context(fid)['findings'][0])
        self.assertEqual(upgrade(self.root)['status'], 'already_current')

    def finish(self, **kw):
        return self.write('finish_refresh', **kw, review_tokens=self.review_tokens(self.c, kw['work_id'], kw['attempt']))

    def review_tokens(self, context, work, attempt):
        tokens, page = [], 0
        while True:
            review = context.review_refresh(work, attempt, page=page)
            tokens.append(review['review_token'])
            if review['next_page'] is None:
                return tokens
            page = review['next_page']

    def test_review_required_and_invalidated_by_writes(self):
        sid = self.source()
        work = self.job()
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        check = self.check(sid, work_id=work, attempt=attempt)
        with self.assertRaisesRegex(ValueError, 'review_refresh'):
            self.write('finish_refresh', work_id=work, attempt=attempt, coverage='complete')
        old = self.review_tokens(self.c, work, attempt)
        fid = self.write('save_finding', key='export', summary='Export proposal.',
                         evidence=[Evidence(check_id=check, locator='line:2')],
                         decision_details=[dict(category='unknown', text='No accepted priority or date.', evidence_index=0)])['finding_id']
        with self.assertRaisesRegex(ValueError, 'review_refresh'):
            self.write('finish_refresh', work_id=work, attempt=attempt, coverage='complete', review_tokens=old)
        review = self.c.review_refresh(work, attempt)
        self.assertEqual(review['items'][1]['finding']['finding_id'], fid)
        self.assertEqual(review['items'][1]['finding']['decision_details'][0]['category'], 'unknown')
        tokens = self.review_tokens(self.c, work, attempt)
        result = self.write('finish_refresh', work_id=work, attempt=attempt, coverage='complete',
                            review_tokens=tokens, gaps=[dict(question='Who approves the proposal?', source_id=sid)])
        self.assertEqual(result['gap_count'], 1)
        self.assertEqual(self.c.list_refresh()['jobs'][0]['gaps'][0]['question'], 'Who approves the proposal?')
        with self.assertRaises(ValueError):
            self.write('save_finding', key='late', summary='Late.', evidence=[Evidence(check_id=check, locator='line:3')])

    def test_review_pages_actor_attempt_and_unavailable_gaps(self):
        work = self.job(max_sources=30)
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        for i in range(26):
            self.write('record_check', source_id=self.source(f'P-{i}'), status='unavailable', work_id=work, attempt=attempt)
        first = self.c.review_refresh(work, attempt)
        self.assertEqual(first['next_page'], 1)
        with self.assertRaises(ValueError):
            self.write('finish_refresh', work_id=work, attempt=attempt, coverage='complete', review_tokens=[first['review_token']])
        other = Context(self.root, writable=True, actor='b', clock=lambda: self.now)
        with self.assertRaises(ValueError):
            other.review_refresh(work, attempt)
        tokens = self.review_tokens(self.c, work, attempt)
        self.now += 301
        attempt2 = other.claim_refresh(operation_id='takeover', expected_revision=other.discover()['revision'], work_id=work)['result']['attempt']
        with self.assertRaises(ValueError):
            other.finish_refresh(operation_id='old', expected_revision=other.discover()['revision'], work_id=work,
                                 attempt=attempt2, coverage='complete', review_tokens=tokens)
        result = other.finish_refresh(operation_id='new', expected_revision=other.discover()['revision'], work_id=work,
                                      attempt=attempt2, coverage='complete', review_tokens=self.review_tokens(other, work, attempt2))
        self.assertEqual(result['result']['gap_count'], 26)
        job = other.list_refresh()['jobs'][0]
        self.assertEqual(job['retention_status'], 'reviewed_with_gaps')
        self.assertTrue(all(g['reason'] == 'unavailable' for g in job['gaps']))

    def test_details_cannot_silently_disappear_or_bypass_correction(self):
        sid = self.source()
        check = self.check(sid)
        args = dict(key='export', summary='Export available.', evidence=[Evidence(check_id=check, locator='line:2')])
        details = [dict(category='exception', text='Signed documents require approval.', evidence_index=0)]
        fid = self.write('save_finding', **args, decision_details=details)['finding_id']
        self.assertEqual(self.c.get_context('signed')['findings'][0]['finding_id'], fid)
        with self.assertRaisesRegex(ValueError, 'decision_details'):
            self.write('save_finding', **args)
        with self.assertRaises(ValueError):
            self.write('save_finding', **args, decision_details=[dict(category='unknown', text='x', evidence_index=1)])
        self.write('correct_finding', finding_id=fid, summary='User requires approval.', reason='Explicit correction.')
        out = self.write('save_finding', **(args | {'summary': 'User requires approval.'}), decision_details=[])
        self.assertEqual(out['status'], 'conflict')
        self.assertEqual(self.c.get_context('signed')['findings'][0]['decision_details'], details)

    def test_empty_query_returns_recoverable_guidance_without_data(self):
        self.finding(self.source())
        with self.assertRaisesRegex(ValueError, 'get_context.*document export'):
            self.c.get_context('  ')
        self.assertEqual(self.c.get_context('missing')['next_action']['tool'], 'source_connector.search')

    def test_explicit_upgrade_preserves_legacy_state_and_retry_receipts(self):
        sid = self.source()
        check = self.check(sid)
        args = dict(operation_id='legacy-retry', expected_revision=self.c.discover()['revision'],
                    key='export', summary='Prior finding.', evidence=[Evidence(check_id=check, locator='p1')])
        receipt = self.c.save_finding(**args)
        with self.c.connection() as db:
            state = json.loads(db.execute('SELECT state FROM workspace').fetchone()[0])
            for finding in state['findings'].values():
                finding.pop('decision_details')
            db.execute('UPDATE workspace SET state=?', (json.dumps(state),))
            db.execute('PRAGMA user_version=1')
            db.commit()
        with self.assertRaisesRegex(ValueError, 'Unsupported'):
            self.c.get_context('export')
        self.assertEqual(upgrade(self.root)['status'], 'upgraded')
        self.assertEqual(upgrade(self.root)['status'], 'already_current')
        self.assertEqual(self.c._read()[1], state)
        self.assertEqual(self.c.save_finding(**args), receipt)
        self.assertEqual(self.c.get_context('export')['findings'][0]['summary'], 'Prior finding.')
        with self.c.connection() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 4)

    def test_review_does_not_write_and_gap_resolution_is_explicit(self):
        sid = self.source()
        work = self.job()
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        self.check(sid, work_id=work, attempt=attempt)
        before = self.c.path.read_bytes()
        tokens = self.review_tokens(self.c, work, attempt)
        self.assertEqual(before, self.c.path.read_bytes())
        self.write('finish_refresh', work_id=work, attempt=attempt, coverage='partial', next_cursor='p2',
                   review_tokens=tokens, gaps=[dict(question='Who approves?', source_id=sid)])
        self.write('requeue_refresh', work_id=work)
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        items = self.c.review_refresh(work, attempt)['items']
        self.assertTrue(any(i.get('gap', {}).get('question') == 'Who approves?' for i in items))
        self.finish(work_id=work, attempt=attempt, coverage='partial', next_cursor='p3')
        self.assertTrue(any('question' in g for g in self.c.list_refresh()['jobs'][0]['gaps']))
        self.write('requeue_refresh', work_id=work)
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        self.finish(work_id=work, attempt=attempt, coverage='complete', gaps=[])
        self.assertFalse(any('question' in g for g in self.c.list_refresh()['jobs'][0]['gaps']))
        self.assertEqual(self.c.list_refresh()['jobs'][0]['gaps'][0]['reason'], 'no_current_finding')

    def test_user_can_correct_wrong_details_without_false_source_attribution(self):
        sid = self.source()
        check = self.check(sid)
        fid = self.write('save_finding', key='export', summary='Export supported.',
                         evidence=[Evidence(check_id=check, locator='p1')],
                         decision_details=[dict(category='prohibition', text='No signed exports.', evidence_index=0)])['finding_id']
        self.write('correct_finding', finding_id=fid, summary='User clarified the approval exception.',
                   reason='Explicit user correction.',
                   decision_details=[dict(category='exception', text='Signed exports allowed with approval.')])
        f = self.c.get_context(fid)['findings'][0]
        self.assertEqual(f['decision_details'][0]['basis'], 'user_correction')
        self.assertNotIn('evidence_index', f['decision_details'][0])
        self.assertEqual(f['freshness'], 'needs_verification')
        updated = self.write('save_finding', key='export', summary=f['summary'],
                            evidence=[Evidence(check_id=check, locator='p1')],
                            decision_details=[dict(category='exception', text='Signed exports allowed with approval.', evidence_index=0)])
        self.assertEqual(updated['status'], 'updated')
        self.assertTrue(self.c.get_context(fid)['findings'][0]['human_corrected'])
        self.assertEqual(self.c.get_context(fid)['findings'][0]['freshness'], 'verified')
        self.write('correct_finding', finding_id=fid, summary='Remove the mistaken exception.',
                   reason='User retracted.', decision_details=[])
        self.assertEqual(self.c.get_context(fid)['findings'][0]['decision_details'], [])

    def test_one_updated_finding_does_not_hide_another_stale_finding(self):
        sid = self.source()
        self.finding(sid, key='export-a')
        self.finding(sid, key='export-b')
        work = self.job()
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        check = self.check(sid, revision='2', work_id=work, attempt=attempt)
        self.write('save_finding', key='export-a', summary='Only this finding refreshed.',
                   evidence=[Evidence(check_id=check, locator='p1')])
        self.finish(work_id=work, attempt=attempt, coverage='complete')
        self.assertEqual(self.c.list_refresh()['jobs'][0]['gaps'], [dict(source_id=sid, reason='stale_findings')])

    def test_pylon_identity_query_preserved_without_admitting_credentials(self):
        url = 'https://app.usepylon.com/issues?issueNumber=123'
        sid = self.write('register_source', connector='archive', external_id='123', url=url)['source_id']
        self.assertEqual(self.c.get_context(sid)['sources'][0]['url'], url)
        self.assertEqual(self.write('register_source', connector='archive', external_id='123', url=url)['source_id'], sid)
        rejected = [
            'https://app.usepylon.com/issues?issueNumber=123&token=secret',
            'https://app.usepylon.com/issues?issueNumber=123&issueNumber=124',
            'https://app.usepylon.com/issues?issueNumber=secret',
            'https://app.usepylon.com/issues?issueNumber=%31',
            'https://app.usepylon.com/issues?issueNumber=123#token',
            'https://user:@app.usepylon.com/issues?issueNumber=123',
            'https://app.usepylon.com.evil.invalid/issues?issueNumber=123',
            'https://app.usepylon.com/other?issueNumber=123',
            'https://example.invalid/issues?issueNumber=123',
            'https://@example.invalid/a',
            'https://example.invalid/\\@evil.invalid/a',
        ]
        for candidate in rejected:
            with self.subTest(url=candidate), self.assertRaises(ValueError):
                self.write('register_source', connector='archive', external_id='other', url=candidate)

    def test_source_identity_retry_and_conflict(self):
        sid = self.source()
        self.assertEqual(sid, self.source())
        rev = self.c.discover()['revision']
        args = dict(operation_id='retry', expected_revision=rev, source_id=sid,
                    status='available', source_revision='1')
        result = self.c.record_check(**args)
        self.assertEqual(result, self.c.record_check(**args))
        with self.assertRaises(ValueError):
            self.c.record_check(**(args | {'source_revision': '2'}))
        with self.assertRaises(ValueError):
            self.c.record_check(**(args | {'operation_id': 'new'}))

    def test_fresh_reader_handoff_has_locators_not_source_body(self):
        sid = self.source()
        self.finding(sid)
        reader = Context(self.root, actor='reader', clock=lambda: self.now)
        found = reader.get_context('export')
        self.assertEqual(found['findings'][0]['freshness'], 'verified')
        self.assertEqual(found['sources'][0]['external_id'], 'T-1')
        self.assertEqual(found['findings'][0]['evidence'][0]['locator'], 'comment:3')
        self.assertFalse(found['verified_in_this_session'])
        self.assertIn('connector', found['retrieval_instructions'])
        self.assertEqual(reader.get_context('unrelated')['status'], 'no_match')
        with self.assertRaises(PermissionError):
            reader.register_source(operation_id='x', expected_revision=found['revision'],
                                   connector='support', external_id='T-2', url='https://example.invalid/2')

    def test_check_cannot_validate_another_actor_or_old_revision(self):
        sid = self.source()
        check = self.check(sid)
        other = Context(self.root, writable=True, actor='b', clock=lambda: self.now)
        args = dict(operation_id='x', expected_revision=other.discover()['revision'], key='x',
                    summary='A short claim.', evidence=[Evidence(check_id=check, locator='p1')])
        with self.assertRaises(ValueError):
            other.save_finding(**args)
        self.check(sid, '2')
        with self.assertRaises(ValueError):
            self.write('save_finding', key='x', summary='Old claim.',
                       evidence=[Evidence(check_id=check, locator='p1')])

    def test_stale_unavailable_deleted_are_distinct(self):
        sid = self.source()
        self.finding(sid)
        self.check(sid, '2')
        self.assertEqual(self.c.get_context('export')['findings'][0]['freshness'], 'stale')
        self.write('record_check', source_id=sid, status='unavailable')
        f = self.c.get_context('export')
        self.assertEqual(f['findings'][0]['freshness'], 'unavailable')
        self.assertEqual(f['sources'][0]['source_revision'], '2')
        self.write('record_check', source_id=sid, status='deleted')
        self.assertEqual(self.c.get_context('export')['findings'][0]['freshness'], 'deleted')

    def test_correction_survives_refresh_and_reports_conflict(self):
        sid = self.source()
        fid = self.finding(sid)
        corrected = 'Export allowed only within the same account; never across accounts.'
        self.write('correct_finding', finding_id=fid, summary=corrected, reason='User clarified scope.')
        check = self.check(sid, '2')
        out = self.write('save_finding', key='export', summary='Export across every account.',
                         evidence=[Evidence(check_id=check, locator='comment:4')])
        self.assertEqual(out['status'], 'conflict')
        f = self.c.get_context('export')['findings'][0]
        self.assertEqual(f['summary'], corrected)
        self.assertTrue(f['human_corrected'])
        self.assertEqual(f['candidate']['summary'], 'Export across every account.')
        self.assertEqual(f['freshness'], 'conflict')

    def test_reference_fields_bounded_and_no_raw_capture(self):
        sid = self.source()
        with self.assertRaises(ValueError):
            self.write('save_finding', key='too-long', summary='x' * 1001, evidence=[])
        with self.assertRaises(ValueError):
            self.write('register_source', connector='support', external_id='x',
                       url='https://user:secret@example.invalid/path')
        with self.assertRaises(ValueError):
            self.write('register_source', connector='support', external_id='x',
                       url='https://example.invalid/?token=secret')
        self.assertFalse(hasattr(self.c, 'capture_input'))
        self.assertFalse(hasattr(self.c, 'capture_file'))
        with self.c.connection() as db:
            self.assertEqual(db.execute('PRAGMA secure_delete').fetchone()[0], 1)

    def test_replaced_text_is_not_kept_in_receipts_or_database_pages(self):
        sid = self.source()
        old = 'Synthetic obsolete unique finding 7a91debf.'
        fid = self.finding(sid, summary=old)
        self.write('correct_finding', finding_id=fid, summary='Revised finding.', reason='Correction.')
        self.assertNotIn(old.encode(), (self.root / 'context.sqlite3').read_bytes())

    def test_age_expires_verified_finding_without_source_change(self):
        sid = self.source()
        self.finding(sid)
        self.now += 90000
        self.assertEqual(self.c.get_context('export')['findings'][0]['freshness'], 'stale')

    def test_refresh_fencing_bounds_partial_and_retry(self):
        sid = self.source()
        work = self.job(max_sources=1)
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        check = self.check(sid, work_id=work, attempt=attempt)
        self.write('checkpoint_refresh', work_id=work, attempt=attempt, cursor='page:2')
        sid2 = self.source('T-2')
        with self.assertRaises(ValueError):
            self.check(sid2, work_id=work, attempt=attempt)
        with self.assertRaises(ValueError):
            self.finish( work_id=work, attempt=attempt, coverage='partial')
        self.now += 301
        other = Context(self.root, writable=True, actor='b', clock=lambda: self.now)
        claimed = other.claim_refresh(operation_id='b1', expected_revision=other.discover()['revision'], work_id=work)
        self.assertEqual(claimed['result']['attempt'], 2)
        self.assertEqual(other.get_refresh(work, 2)['job']['cursor'], 'page:2')
        with self.assertRaises(ValueError):
            self.write('checkpoint_refresh', work_id=work, attempt=attempt, cursor='bad')
        with self.assertRaises(ValueError):
            self.write('save_finding', key='late', summary='Late worker result.',
                       evidence=[Evidence(check_id=check, locator='p1')])
        other.finish_refresh(operation_id='b2', expected_revision=other.discover()['revision'],
                             work_id=work, attempt=2, coverage='partial', next_cursor='page:2', review_tokens=self.review_tokens(other, work, 2))
        self.assertEqual(other.list_refresh()['jobs'][0]['status'], 'partial')

    def test_block_requeue_and_complete_do_not_invent_coverage(self):
        work = self.job()
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        self.write('block_refresh', work_id=work, attempt=attempt, reason='connector_unavailable')
        self.write('requeue_refresh', work_id=work)
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        self.finish( work_id=work, attempt=attempt, coverage='complete')
        job = self.c.list_refresh()['jobs'][0]
        self.assertEqual(job['checked_source_ids'], [])
        self.assertEqual(job['coverage'], 'complete')
        self.assertEqual(job['completion_basis'], 'worker_reported')

    def test_due_schedule_only_advances_after_complete(self):
        self.write('configure_refresh', name='daily', connector='support', scope='project:demo',
                   query='export', interval_seconds=86400, lookback_seconds=172800)
        first = self.c.enqueue_due()['work_ids']
        self.assertEqual(first, self.c.enqueue_due()['work_ids'])
        work = first[0]
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        self.finish( work_id=work, attempt=attempt, coverage='partial', next_cursor='p2')
        self.assertEqual(first, self.c.enqueue_due()['work_ids'])
        self.write('requeue_refresh', work_id=work)
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        self.finish( work_id=work, attempt=attempt, coverage='complete')
        self.assertEqual([], self.c.enqueue_due()['work_ids'])
        self.now += 86401
        self.assertNotEqual(first, self.c.enqueue_due()['work_ids'])

    def test_independent_workspaces_and_unknown_schema(self):
        self.finding(self.source())
        other = Path(self.tmp.name) / 'other'
        initialize(other)
        self.assertEqual(Context(other).get_context('export')['status'], 'no_match')
        with sqlite3.connect(other / 'context.sqlite3') as db:
            db.execute('PRAGMA user_version=999')
        with self.assertRaises(ValueError):
            Context(other).discover()

    def test_partial_requeue_keeps_cumulative_coverage_and_pages_known_sources(self):
        sources = [self.source(f'T-{i}') for i in range(3)]
        work = self.job(max_sources=1)
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        self.check(sources[0], work_id=work, attempt=attempt)
        self.finish( work_id=work, attempt=attempt, coverage='partial', next_cursor='p2')
        self.write('requeue_refresh', work_id=work)
        attempt = self.write('claim_refresh', work_id=work)['attempt']
        page = self.c.get_refresh(work, attempt, known_limit=2)
        second = self.c.get_refresh(work, attempt, known_cursor=page['next_known_cursor'], known_limit=2)
        self.assertEqual([s['source_id'] for s in page['known_sources'] + second['known_sources']], sources)
        self.assertIsNone(second['next_known_cursor'])
        self.check(sources[1], work_id=work, attempt=attempt)
        result = self.finish( work_id=work, attempt=attempt, coverage='complete')
        self.assertEqual(result['checked_count'], 2)

    def test_all_returned_evidence_including_conflicts_has_a_source_route(self):
        # Seven findings each referencing eight different sources exceed fifty routes.
        for f in range(7):
            refs = []
            for i in range(8):
                sid = self.source(f'{f}-{i}')
                refs.append(Evidence(check_id=self.check(sid), locator='comment:1'))
            self.write('save_finding', key=f'export-{f}', summary='Export finding.', evidence=refs)
        found = self.c.get_context('export')
        needed = {e['source_id'] for f in found['findings'] for e in f['evidence']}
        self.assertEqual(needed, {s['source_id'] for s in found['sources']})


if __name__ == '__main__':
    unittest.main()
