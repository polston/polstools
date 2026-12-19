"""Cross-harness adapter conformance from authored captured source bytes."""
import sys
import contextlib
import errno
import os
import tempfile
import unittest
from unittest.mock import patch
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from retro_eval.workflow import sources
from retro_eval.workflow.sources import capture, normalize_captured, reporting_session_ids
from retro_eval.workflow.registry import Registry
from retro_eval.workflow.errors import PolicyDenied
from retro_eval.adapters.registry import AdapterRegistry, default_registry
from retro_eval.workflow.records import canonical, Record, evaluate_delivery
from retro_eval.workflow.importing import candidate_records, confirm_link, linked_attempts, import_manifest, legacy_observation
from retro_eval.workflow.errors import WorkflowError
from test_eval_workflow_records import TIME, case, outcome


def jsonl(rows):
    return b''.join(canonical(row) + b'\n' for row in rows)


def source_fixture(source, *, usage=True):
    if source == 'claude':
        message = {'role': 'assistant', 'id': 'message-a',
                   'content': [{'type': 'text', 'text': 'I will perform the check.'}]}
        if usage:
            message['usage'] = {'input_tokens': 10, 'output_tokens': 5, 'cache_read_input_tokens': 0}
        return jsonl([
            {'type': 'user', 'timestamp': TIME, 'promptSource': 'typed',
             'message': {'role': 'user', 'content': 'Please perform the check.'}},
            {'type': 'assistant', 'timestamp': '2026-01-01T00:00:03Z', 'message': message}])
    if source == 'codex':
        rows = [
            {'type': 'session_meta', 'payload': {'thread_source': 'user'}},
            {'type': 'response_item', 'timestamp': TIME, 'payload': {'type': 'message',
                'role': 'user', 'content': [{'type': 'input_text', 'text': 'Please perform the check.'}]}},
            {'type': 'response_item', 'timestamp': '2026-01-01T00:00:03Z', 'payload': {'type': 'message',
                'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'I will perform the check.'}]}},
            {'type': 'event_msg', 'payload': {'type': 'task_complete', 'duration_ms': 1000}},
        ]
        if usage:
            rows.append({'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {
                'total_token_usage': {'input_tokens': 10, 'output_tokens': 5, 'cached_input_tokens': 0}}}})
        return jsonl(rows)
    return jsonl([
        {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT',
         'created_at': TIME, 'content': 'Please perform the check.'},
        {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL',
         'created_at': '2026-01-01T00:00:03Z', 'content': 'I will perform the check.'}])


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Registry(Path(self.temp.name) / 'store')

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def read(self, source, data=None, usage=True):
        return normalize_captured(source, 'sample/session.jsonl',
            source_fixture(source, usage=usage) if data is None else data, self.store)

    def test_H01_H09_same_acceptance_independent_of_source_accounting(self):
        for source in ('claude', 'codex', 'antigravity'):
            captured = self.read(source)
            self.assertTrue(captured.included)
            c = case(source)
            checks = [outcome(c, k, 'pass') for k in ('build', 'behavior')]
            self.assertEqual(evaluate_delivery(c, checks, lambda r: True).status, 'pass')
            if source == 'antigravity':
                self.assertEqual(captured.observations['input_tokens']['availability'], 'not_supported')
                self.assertIsNone(captured.observations['input_tokens']['value'])

    def test_H02_prose_is_not_terminal_event_or_delivery(self):
        left, right = self.read('claude'), self.read('codex')
        self.assertNotEqual(left.observations['completion']['method'], right.observations['completion']['method'])
        for captured in (left, right):
            c = next(r for r in candidate_records(captured, created_at=TIME) if r.ref.kind == 'case')
            self.assertEqual(evaluate_delivery(c, [], lambda r: True).status, 'unknown')

    def test_H03_available_capability_missing_field_is_not_zero(self):
        for source in ('claude', 'codex'):
            captured = self.read(source, usage=False)
            self.assertEqual(captured.observations['input_tokens']['availability'], 'not_observed')
            self.assertIsNone(captured.observations['input_tokens']['value'])

    def test_H04_unknown_wrapper_remains_heuristic(self):
        raw = source_fixture('codex').replace(b'Please perform the check.', b'<unknown-wrapper>system text</unknown-wrapper>')
        captured = self.read('codex', raw)
        self.assertEqual(captured.observations['origin']['value'],
                         'heuristic_user_role_after_known_context_and_wrapper_filter')

    def test_H05_no_usage_observation_from_profile_alone(self):
        captured = self.read('claude', usage=False)
        self.assertFalse(any(r['span_kind'] == 'retro.skill.start' for r in captured.records))
        self.assertIsNone(captured.observations['input_tokens']['value'])

    def test_H06_append_after_capture_cannot_change_fingerprint_or_trace(self):
        root = Path(self.temp.name) / 'source'
        root.mkdir()
        path = root / 'session.jsonl'
        before = source_fixture('claude')
        path.write_bytes(before)
        data = capture(path, root, 10000)
        path.write_bytes(before + b'{"type":"unsupported"}\n')
        captured = self.read('claude', data)
        self.assertEqual(self.store.read_artifact(captured.raw_ref)[0], before)
        self.assertEqual(captured.diagnostics, ())

    def test_capture_links_preserve_containment_and_loop_errors(self):
        root = Path(self.temp.name) / 'links'
        root.mkdir()
        (root / 'ordinary').write_bytes(b'allowed')
        outside = root.parent / 'outside'
        outside.write_bytes(b'outside')
        alias, escape, loop = [root / name for name in ('alias', 'escape', 'loop')]
        try:
            alias.symlink_to('ordinary')
            escape.symlink_to(outside)
            loop.symlink_to('loop')
        except (OSError, NotImplementedError):
            self.skipTest('symbolic links unavailable')
        self.assertEqual(capture(alias, root, 100), b'allowed')
        observed = []
        with self.assertRaises(PolicyDenied):
            capture(escape, root, 100, on_read=lambda *args: observed.append(args))
        self.assertEqual(observed, [])
        with self.assertRaises(OSError) as raised:
            capture(loop, root, 100)
        self.assertEqual(raised.exception.errno, errno.ELOOP)

    def test_capture_rejects_ancestor_substitution_before_read_callback(self):
        root = Path(self.temp.name) / 'source'
        nested = root / 'nested'
        nested.mkdir(parents=True)
        (nested / 'record').write_bytes(b'authorized')
        outside = root.parent / 'outside'
        outside.mkdir()
        (outside / 'record').write_bytes(b'outside')
        original_open = os.open
        swapped, observed = [], []
        def racing_open(path, flags, *args, **kwargs):
            if not swapped:
                nested.rename(root / 'retained')
                nested.symlink_to(outside, target_is_directory=True)
                swapped.append(True)
            return original_open(path, flags, *args, **kwargs)
        with patch('retro_eval.workflow.sources.os.open', side_effect=racing_open):
            with self.assertRaises((OSError, PolicyDenied)):
                capture(nested / 'record', root, 100,
                        on_read=lambda *args: observed.append(args))
        self.assertTrue(swapped)
        self.assertEqual(observed, [])

    def checked_only(self):
        stack = contextlib.ExitStack()
        stack.enter_context(patch.object(sources, 'ANCHORED_OPEN_SUPPORTED', False))
        stack.enter_context(patch.object(sources, 'CHECKED_OPEN_SUPPORTED', True, create=True))
        self.addCleanup(stack.close)

    def checked_root(self):
        root = sources.resolve_source_path(Path(self.temp.name) / 'checked')
        (root / 'real').mkdir(parents=True)
        (root / 'real' / 'f.jsonl').write_bytes(b'abc')
        return root

    def test_checked_open_reads_a_plain_file(self):
        self.checked_only()
        root = self.checked_root()
        with sources.open_source(root / 'real' / 'f.jsonl', root) as handle:
            self.assertEqual(handle.read(), b'abc')

    def test_checked_open_refuses_a_link_component(self):
        self.checked_only()
        root = self.checked_root()
        try:
            (root / 'via').symlink_to(root / 'real', target_is_directory=True)
        except OSError:
            self.skipTest('symbolic links cannot be created here')
        with self.assertRaises(OSError) as caught:
            os.close(sources._open_checked(root / 'via' / 'f.jsonl'))
        self.assertEqual(caught.exception.errno, errno.ELOOP)

    def test_checked_open_refuses_a_file_replaced_after_the_check(self):
        self.checked_only()
        root = self.checked_root()
        path = root / 'real' / 'f.jsonl'
        other = root / 'real' / 'other.jsonl'
        other.write_bytes(b'different')
        real_open = os.open
        with patch.object(sources.os, 'open',
                          side_effect=lambda name, *args, **kw: real_open(other, *args, **kw)):
            with self.assertRaises(OSError) as caught:
                os.close(sources._open_checked(path))
        self.assertEqual(caught.exception.errno, errno.ELOOP)

    def test_checked_open_refuses_a_file_whose_own_location_is_elsewhere(self):
        self.checked_only()
        root = self.checked_root()
        path = root / 'real' / 'f.jsonl'
        elsewhere = str(root / 'elsewhere' / 'f.jsonl')
        with patch.object(sources, '_handle_path', return_value=elsewhere):
            with self.assertRaises(OSError) as caught:
                os.close(sources._open_checked(path))
        self.assertEqual(caught.exception.errno, errno.ELOOP)

    @unittest.skipUnless(os.name == 'nt', 'junctions exist only on Windows')
    def test_handle_path_reports_where_a_file_reached_through_a_junction_really_is(self):
        import _winapi
        root = self.checked_root()
        _winapi.CreateJunction(str(root / 'real'), str(root / 'via'))
        descriptor = os.open(root / 'via' / 'f.jsonl', os.O_RDONLY)
        try:
            self.assertEqual(os.path.normcase(sources._handle_path(descriptor)),
                             os.path.normcase(str(root / 'real' / 'f.jsonl')))
        finally:
            os.close(descriptor)

    @unittest.skipUnless(os.name == 'nt', 'junctions exist only on Windows')
    def test_checked_open_refuses_a_directory_swapped_for_a_junction_before_the_file_is_checked(self):
        import _winapi
        self.checked_only()
        root = self.checked_root()
        path = root / 'real' / 'f.jsonl'
        outside = root / 'outside'
        outside.mkdir()
        (outside / 'f.jsonl').write_bytes(b'outside')
        real_lstat = os.lstat
        swapped = []

        def racing_lstat(name, *args, **kwargs):
            # The swap lands after the directory was checked and before the
            # file is: the file check and the identity check both then see
            # the outside file, so only the opened file's own location tells.
            if not swapped and Path(os.fspath(name)) == path:
                (root / 'real').rename(root / 'retained')
                _winapi.CreateJunction(str(outside), str(root / 'real'))
                swapped.append(True)
            return real_lstat(name, *args, **kwargs)

        with patch.object(sources.os, 'lstat', side_effect=racing_lstat):
            with self.assertRaises(OSError) as caught:
                os.close(sources._open_checked(path))
        self.assertTrue(swapped)
        self.assertEqual(caught.exception.errno, errno.ELOOP)

    def test_checked_open_refuses_a_directory(self):
        self.checked_only()
        root = self.checked_root()
        with self.assertRaises(PolicyDenied) as caught:
            sources.open_source(root, root)
        self.assertIn('regular file', str(caught.exception))

    @unittest.skipUnless(os.name == 'nt', 'junctions exist only on Windows')
    def test_checked_open_refuses_a_junction_component(self):
        import _winapi
        self.checked_only()
        root = self.checked_root()
        _winapi.CreateJunction(str(root / 'real'), str(root / 'via'))
        with self.assertRaises(OSError) as caught:
            os.close(sources._open_checked(root / 'via' / 'f.jsonl'))
        self.assertEqual(caught.exception.errno, errno.ELOOP)

    def test_capture_preserves_byte_budget_and_denies_unsupported_open(self):
        from retro_eval.workflow.errors import BudgetExhausted
        root = Path(self.temp.name) / 'source'
        root.mkdir()
        path = root / 'record'
        path.write_bytes(b'123456789')
        observed = []
        with self.assertRaises(BudgetExhausted):
            capture(path, root, 3, on_read=lambda *args: observed.append(args))
        self.assertEqual(observed, [(b'1234', False)])
        with patch('retro_eval.workflow.sources.ANCHORED_OPEN_SUPPORTED', False), patch('retro_eval.workflow.sources.CHECKED_OPEN_SUPPORTED', False, create=True):
            with patch('retro_eval.workflow.sources.os.open') as opened:
                with self.assertRaisesRegex(PolicyDenied, 'directory-relative'):
                    capture(path, root, 100)
                opened.assert_not_called()
        with self.assertRaises(PolicyDenied):
            capture(root, root, 100)
        if hasattr(os, 'mkfifo'):
            fifo = root / 'pipe'
            os.mkfifo(fifo)
            with self.assertRaises(PolicyDenied):
                capture(fifo, root, 100)

    def test_closed_window_excludes_future_events_from_interpretation(self):
        for source in ('claude', 'codex', 'antigravity'):
            captured = normalize_captured(source, 'sample/session.jsonl',
                source_fixture(source), self.store, window_end=TIME)
            self.assertTrue(captured.included)
            self.assertIn('after_closed_window', {d['reason'] for d in captured.diagnostics})
            self.assertNotIn('I will perform', canonical(captured.excerpts).decode())
            self.assertEqual(self.store.read_artifact(captured.raw_ref)[0], source_fixture(source))

    def test_reporting_session_is_excluded_before_prompt_evidence(self):
        raw = source_fixture('codex').replace(b'"thread_source":"user"',
            b'"thread_source":"user","id":"authored-current-session"')
        captured = normalize_captured('codex', 'rollout-sample.jsonl', raw,
            self.store, exclude_session_ids={'authored-current-session'})
        self.assertFalse(captured.included)
        self.assertFalse(captured.excerpts['prompts'])
        self.assertEqual(reporting_session_ids({'CODEX_THREAD_ID': 'SAMPLE'}), {'sample'})

    def test_H07_parse_and_mapping_gaps_are_visible(self):
        raw = source_fixture('codex') + b'broken json\n' + b'{"type":"future_type"}\n'
        captured = self.read('codex', raw)
        self.assertEqual({d['reason'] for d in captured.diagnostics},
                         {'malformed_json_record', 'unmapped_record_type'})
        self.assertEqual(captured.observations['input_tokens']['availability'], 'not_observed')

    def test_configured_and_runtime_exclusions_both_prevent_candidate_evidence(self):
        for source in ('claude', 'codex', 'antigravity'):
            original = default_registry().get(source)
            options = dict(original.options, excluded_session_ids=['CONFIGURED'])
            adapters = AdapterRegistry([replace(original, options=options)])
            for runtime in ((), ('reporting',)):
                for identity in ('configured', 'reporting', 'ordinary'):
                    with self.subTest(source=source, runtime=runtime, identity=identity):
                        raw = source_fixture(source)
                        if source == 'claude':
                            raw += jsonl([{'type': 'assistant', 'timestamp': TIME,
                                'message': {'role': 'assistant', 'content': [
                                    {'type': 'tool_use', 'id': 'authored-tool',
                                     'name': 'Read', 'input': {'path': 'sample.txt'}}]}}])
                        relative = 'project/' + identity + '.jsonl'
                        if source == 'antigravity':
                            relative = identity + '/transcript_full.jsonl'
                        if source == 'codex':
                            raw = raw.replace(b'"thread_source":"user"',
                                ('"thread_source":"user","id":"%s"' % identity).encode())
                        captured = normalize_captured(source, relative, raw, self.store,
                            adapters=adapters, exclude_session_ids=runtime)
                        excluded = identity == 'configured' or identity in runtime
                        self.assertEqual(captured.included, not excluded)
                        self.assertEqual(bool(captured.excerpts['prompts']), not excluded)
                        if source == 'claude':
                            self.assertEqual(bool(captured.excerpts['tools']), not excluded)
                        self.assertEqual(bool(list(candidate_records(captured,
                            created_at=TIME))), not excluded)
                        self.assertEqual(self.store.read_artifact(captured.raw_ref)[0], raw)
            self.assertEqual(options['excluded_session_ids'], ['CONFIGURED'])

    def test_H08_explicit_common_duration_mapping(self):
        for source in ('claude', 'codex', 'antigravity'):
            measure = self.read(source).observations['captured_span_seconds']
            self.assertEqual(measure['method'], 'captured_timestamp_range')
            self.assertEqual(measure['value'], 3)
        # The Codex terminal duration is 1 second; it is not pooled as 3 seconds
        # of active work. Captured timestamp range is explicitly a different unit.

    def test_claude_repeated_message_usage_is_not_double_counted(self):
        raw = source_fixture('claude')
        raw += raw.splitlines()[-1] + b'\n'
        measure = self.read('claude', raw).observations['input_tokens']
        self.assertEqual(measure['value'], 10)
        self.assertEqual(measure['coverage']['duplicate_snapshots'], 1)

    def test_F26_legacy_defaults_are_unobserved(self):
        for field in ('status', 'main_or_subagent', 'input_tokens'):
            self.assertEqual(legacy_observation({field: 0}, field)['availability'], 'not_observed')

    def test_F27_confirmed_cross_source_and_F28_inferred_link(self):
        cases = []
        for source in ('claude', 'codex'):
            records = candidate_records(self.read(source), created_at=TIME)
            self.store.import_records(records)
            cases.append(next(r for r in records if r.ref.kind == 'case'))
        self.assertNotEqual(cases[0].ref, cases[1].ref)
        self.assertTrue(all(not c.payload['independent_unit_eligible'] for c in cases))
        evidence = self.store.publish_artifact(b'authored common-task mapping', 'public_synthetic')
        linked = confirm_link(cases, key='common', intent='One shared task', criteria=[],
            created_at=TIME, provenance={'status': 'authoritative', 'evidence_refs': [evidence]})
        self.store.append(linked, None)
        self.assertEqual(len(linked.payload['links']), 2)
        self.assertTrue(linked.payload['independent_unit_eligible'])
        attempts = linked_attempts(self.store, linked)
        self.assertEqual(len(attempts), 2)
        self.assertEqual({a.payload['harness'] for a in attempts}, {'claude', 'codex'})
        with self.assertRaises(WorkflowError):
            confirm_link(cases, key='bad', intent='Unconfirmed', criteria=[],
                created_at=TIME, provenance={'status': 'inferred', 'evidence_refs': [evidence]})

    def test_F32_explicit_import_requires_manifest(self):
        with self.assertRaises(WorkflowError):
            import_manifest(None, self.store)
        self.assertEqual(self.store.heads(), [])

    def test_default_roots_ignore_empty_or_whitespace_env_overrides(self):
        fake_home = Path(self.temp.name) / 'fake-home'
        for blank in ('', '   '):
            with self.subTest(blank=blank), \
                    patch.dict(os.environ, {
                        'CLAUDE_CONFIG_DIR': blank,
                        'CODEX_HOME': blank,
                        'RETRO_ANTIGRAVITY_HOME': blank,
                    }), \
                    patch.object(Path, 'home', return_value=fake_home):
                roots = sources.default_roots()
                self.assertEqual(roots['claude'], fake_home / '.claude' / 'projects')
                self.assertEqual(roots['codex'], fake_home / '.codex' / 'sessions')
                self.assertEqual(
                    roots['antigravity'],
                    fake_home / '.gemini' / 'antigravity-cli' / 'brain',
                )


if __name__ == '__main__':
    unittest.main()
