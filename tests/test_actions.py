"""File action contracts. Every input/output is inside a fresh temporary tree."""

import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
if importlib.util.find_spec('kks_missing_mod_resolver.actions'):
    from kks_missing_mod_resolver import actions
else:
    actions = None


class ActionTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(actions, 'The requested actions module is not implemented')
        self.tmp = tempfile.TemporaryDirectory(prefix='kks-actions-test-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.game = self.root / 'game'
        self.mods = self.game / 'mods'
        self.backup = self.game / 'mods_backup'
        self.library = self.root / 'library'
        for path in (self.mods, self.backup, self.library):
            path.mkdir(parents=True)
        self.receipts = self.root / 'receipts'
        self.counter = 0

    def file(self, path, content=b'synthetic zipmod bytes'):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def plan(self, op, paths, **kwargs):
        return actions.build_plan(op, paths, self.game,
                                  allowed_sources=[self.library], **kwargs)

    def execute(self, plan, **kwargs):
        self.counter += 1
        path = self.receipts / f'forward-{self.counter}.json'
        receipt = actions.execute_plan(plan, path, **kwargs)
        self.assertEqual(receipt, json.loads(path.read_text(encoding='utf-8')))
        return receipt

    def undo(self, receipt, **kwargs):
        self.counter += 1
        path = self.receipts / f'rollback-{self.counter}.json'
        result = actions.rollback(receipt, path, **kwargs)
        self.assertEqual(result, json.loads(path.read_text(encoding='utf-8')))
        return result

    def test_install_plan_is_read_only_and_roundtrips_json(self):
        source = self.file(self.library / '中文 [one].zipmod')
        plan = json.loads(json.dumps(self.plan('install', [source])))
        self.assertFalse((self.mods / 'KKSResolver').exists())
        self.assertEqual([], plan['issues'])
        task = plan['tasks'][0]
        self.assertEqual(str(self.mods / 'KKSResolver' / source.name), task['target'])
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), task['sha256'])
        self.assertEqual(source.stat().st_size, task['bytes'])
        result = self.execute(plan)
        self.assertEqual('completed', result['overall'])
        self.assertEqual(source.read_bytes(), Path(task['target']).read_bytes())
        self.assertTrue(source.exists())

    def test_all_move_operations_preserve_bytes_and_rollback(self):
        for op, start, expected in [
            ('backup', self.mods / 'folder/a.zipmod', self.backup / 'folder/a.zipmod'),
            ('restore', self.backup / 'folder/b.zipmod', self.mods / 'folder/b.zipmod'),
            ('delete_backup', self.backup / 'folder/c.zipmod', None),
        ]:
            with self.subTest(operation=op):
                source = self.file(start, op.encode())
                plan = self.plan(op, [source])
                target = Path(plan['tasks'][0]['target'])
                if expected:
                    self.assertEqual(expected, target)
                else:
                    self.assertTrue(target.is_relative_to(self.backup / '.recycle'))
                forward = self.execute(plan)
                self.assertEqual('completed', forward['overall'])
                self.assertFalse(source.exists())
                self.assertEqual(op.encode(), target.read_bytes())
                undone = self.undo(json.loads(json.dumps(forward)))
                self.assertEqual('completed', undone['overall'])
                self.assertEqual(op.encode(), source.read_bytes())
                self.assertFalse(target.exists())

    def test_install_rollback_only_removes_own_copy(self):
        source = self.file(self.library / 'a.zipmod')
        result = self.execute(self.plan('install', [source]))
        source.write_bytes(b'user changed the library')
        undone = self.undo(result)
        self.assertEqual('completed', undone['overall'])
        self.assertFalse(Path(result['tasks'][0]['target']).exists())
        self.assertEqual(b'user changed the library', source.read_bytes())

    def test_existing_targets_never_overwritten_even_identical(self):
        source = self.file(self.library / 'a.zipmod')
        target = self.file(self.mods / 'KKSResolver/a.zipmod', source.read_bytes())
        for data in (source.read_bytes(), b'user data'):
            target.write_bytes(data)
            plan = self.plan('install', [source])
            self.assertFalse(plan['tasks'])
            self.assertTrue(plan['issues'])
            self.assertEqual(data, target.read_bytes())

    def test_two_library_basenames_are_both_rejected(self):
        one = self.file(self.library / 'one/a.zipmod', b'one')
        two = self.file(self.library / 'two/a.zipmod', b'two')
        plan = self.plan('install', [one, two])
        self.assertEqual([], plan['tasks'])
        self.assertEqual(2, len(plan['issues']))

    def test_source_changed_after_plan_does_not_create_target(self):
        source = self.file(self.library / 'a.zipmod', b'old')
        plan = self.plan('install', [source])
        source.write_bytes(b'new')
        result = self.execute(plan)
        self.assertEqual('failed', result['overall'])
        self.assertFalse(Path(plan['tasks'][0]['target']).exists())
        self.assertEqual(b'new', source.read_bytes())

    def test_source_missing_fails_one_task_and_continues(self):
        missing = self.file(self.library / 'a.zipmod')
        good = self.file(self.library / 'b.zipmod')
        plan = self.plan('install', [missing, good])
        missing.unlink()
        result = self.execute(plan)
        self.assertEqual('partial', result['overall'])
        self.assertEqual(['failed', 'completed'], [t['state'] for t in result['tasks']])
        self.assertTrue((self.mods / 'KKSResolver/b.zipmod').exists())

    def test_target_created_after_plan_is_not_overwritten(self):
        source = self.file(self.mods / 'a.zipmod')
        plan = self.plan('backup', [source])
        target = self.file(Path(plan['tasks'][0]['target']), b'user data')
        result = self.execute(plan)
        self.assertEqual('failed', result['overall'])
        self.assertEqual(b'user data', target.read_bytes())
        self.assertTrue(source.exists())

    def test_paths_outside_source_roots_and_same_path_are_rejected(self):
        outside = self.file(self.root / 'outside/a.zipmod')
        for op in ('install', 'backup', 'restore', 'delete_backup'):
            with self.subTest(operation=op):
                plan = self.plan(op, [outside])
                self.assertEqual([], plan['tasks'])
                self.assertTrue(plan['issues'])
        source = self.file(self.mods / 'KKSResolver/a.zipmod')
        same = actions.build_plan('install', [source], self.game, allowed_sources=[self.mods])
        self.assertEqual([], same['tasks'])
        self.assertTrue(same['issues'])

    def test_custom_backup_and_unsafe_overlapping_roots(self):
        custom = self.root / 'custom-backup'
        source = self.file(self.mods / 'nested/a.zipmod')
        plan = self.plan('backup', [source], backup_root=custom)
        self.assertEqual(str(custom / 'nested/a.zipmod'), plan['tasks'][0]['target'])
        self.assertEqual('completed', self.execute(plan)['overall'])
        with self.assertRaises(ValueError):
            self.plan('backup', [], backup_root=self.mods / 'backup')

    def test_recycle_is_unique_and_cannot_be_recursively_deleted(self):
        source = self.file(self.backup / 'a.zipmod')
        first, second = self.plan('delete_backup', [source]), self.plan('delete_backup', [source])
        self.assertNotEqual(first['tasks'][0]['target'], second['tasks'][0]['target'])
        result = self.execute(first)
        recycled = Path(result['tasks'][0]['target'])
        for op in ('restore', 'delete_backup'):
            self.assertEqual([], self.plan(op, [recycled])['tasks'])
        self.assertEqual('completed', self.undo(result)['overall'])

    def test_tampered_target_cannot_escape_mods(self):
        source = self.file(self.library / 'a.zipmod')
        plan = self.plan('install', [source])
        outside = self.root / 'outside.zipmod'
        plan['tasks'][0]['target'] = str(outside)
        result = self.execute(plan)
        self.assertEqual('failed', result['overall'])
        self.assertFalse(outside.exists())
        self.assertTrue(source.exists())

    def test_cancel_before_start_and_between_tasks(self):
        sources = [self.file(self.library / f'{i}.zipmod') for i in range(2)]
        plan = self.plan('install', sources)
        event = threading.Event()
        event.set()
        before = self.execute(plan, cancel=event)
        self.assertEqual('cancelled', before['overall'])
        self.assertEqual(['pending', 'pending'], [t['state'] for t in before['tasks']])
        event.clear()
        def progress(text, done, total):
            if done == 1:
                event.set()
        result = self.execute(plan, cancel=event, progress=progress)
        self.assertEqual('cancelled', result['overall'])
        self.assertEqual(['completed', 'pending'], [t['state'] for t in result['tasks']])
        self.assertEqual('completed', self.undo(result)['overall'])
        self.assertFalse(Path(plan['tasks'][0]['target']).exists())

    def test_rollback_refuses_later_target_modification(self):
        source = self.file(self.mods / 'a.zipmod')
        receipt = self.execute(self.plan('backup', [source]))
        target = Path(receipt['tasks'][0]['target'])
        target.write_bytes(b'later user edits')
        result = self.undo(receipt)
        self.assertEqual('failed', result['overall'])
        self.assertEqual(b'later user edits', target.read_bytes())
        self.assertFalse(source.exists())

    def test_rollback_refuses_user_recreated_source(self):
        source = self.file(self.mods / 'a.zipmod')
        receipt = self.execute(self.plan('backup', [source]))
        source.write_bytes(b'new user content')
        result = self.undo(receipt)
        self.assertEqual('failed', result['overall'])
        self.assertEqual(b'new user content', source.read_bytes())
        self.assertTrue(Path(receipt['tasks'][0]['target']).exists())

    def test_rollback_does_not_remove_identical_replacement_inode(self):
        source = self.file(self.library / 'a.zipmod')
        receipt = self.execute(self.plan('install', [source]))
        target = Path(receipt['tasks'][0]['target'])
        previous = target.with_suffix('.saved')
        target.rename(previous)
        target.write_bytes(previous.read_bytes())
        result = self.undo(receipt)
        self.assertEqual('failed', result['overall'])
        self.assertTrue(target.exists())

    def test_repeated_rollback_is_safe(self):
        source = self.file(self.mods / 'a.zipmod')
        receipt = self.execute(self.plan('backup', [source]))
        self.assertEqual('completed', self.undo(receipt)['overall'])
        result = self.undo(receipt)
        self.assertEqual('completed', result['overall'])
        self.assertEqual('skipped', result['tasks'][0]['state'])
        self.assertTrue(source.exists())

    def test_receipt_cannot_overwrite_any_existing_file(self):
        source = self.file(self.library / 'a.zipmod')
        plan = self.plan('install', [source])
        receipt_path = self.file(self.root / 'receipt.json', b'old receipt')
        with self.assertRaises(OSError):
            actions.execute_plan(plan, receipt_path)
        self.assertEqual(b'old receipt', receipt_path.read_bytes())
        with self.assertRaises((OSError, ValueError)):
            actions.execute_plan(plan, source)
        self.assertFalse(Path(plan['tasks'][0]['target']).exists())

    def test_rollback_cancelled_leaves_forward_changes_intact(self):
        source = self.file(self.mods / 'a.zipmod')
        receipt = self.execute(self.plan('backup', [source]))
        event = threading.Event()
        event.set()
        result = self.undo(receipt, cancel=event)
        self.assertEqual('cancelled', result['overall'])
        self.assertFalse(source.exists())
        self.assertTrue(Path(receipt['tasks'][0]['target']).exists())

    def test_progress_callback_failure_is_recorded_without_losing_result(self):
        source = self.file(self.library / 'a.zipmod')
        def broken(text, done, total):
            raise RuntimeError('synthetic progress error')
        result = self.execute(self.plan('install', [source]), progress=broken)
        self.assertEqual('completed', result['tasks'][0]['state'])
        self.assertTrue(any(i['code'] == 'progress_error' for i in result['issues']))

    def test_symlink_source_and_changed_target_parent_are_rejected(self):
        outside = self.file(self.root / 'outside/a.zipmod')
        link = self.library / 'linked.zipmod'
        try:
            link.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f'Symlink creation unavailable: {exc}')
        self.assertEqual([], self.plan('install', [link])['tasks'])
        source = self.file(self.library / 'good.zipmod')
        plan = self.plan('install', [source])
        (self.mods / 'KKSResolver').symlink_to(outside.parent, target_is_directory=True)
        result = self.execute(plan)
        self.assertEqual('failed', result['overall'])
        self.assertFalse((outside.parent / 'good.zipmod').exists())

    def test_receipt_exists_before_first_data_mutation(self):
        source = self.file(self.library / 'a.zipmod')
        plan = self.plan('install', [source])
        path = self.root / 'receipt.json'
        observed = []
        def progress(text, done, total):
            on_disk = json.loads(path.read_text(encoding='utf-8'))
            observed.append(on_disk)
            if done == 0:
                self.assertFalse(Path(plan['tasks'][0]['target']).exists())
        result = actions.execute_plan(plan, path, progress=progress)
        self.assertTrue(observed)
        self.assertEqual('completed', result['overall'])

    def test_receipt_cannot_be_a_child_of_an_action_file(self):
        source = self.file(self.library / 'a.zipmod')
        plan = self.plan('install', [source])
        target = Path(plan['tasks'][0]['target'])
        with self.assertRaises(ValueError):
            actions.execute_plan(plan, target / 'receipt.json')
        self.assertFalse(target.exists())

    def test_late_publish_collision_preserves_user_file(self):
        source = self.file(self.mods / 'a.zipmod')
        plan = self.plan('backup', [source])
        target = Path(plan['tasks'][0]['target'])
        publish = actions._publish
        def collide(temporary, destination):
            if destination == target:
                self.file(target, b'late user file')
            return publish(temporary, destination)
        with patch.object(actions, '_publish', side_effect=collide):
            result = self.execute(plan)
        self.assertEqual('failed', result['overall'])
        self.assertFalse(result['tasks'][0]['target_created'])
        self.assertEqual(b'late user file', target.read_bytes())
        self.assertTrue(source.exists())
        self.assertEqual('failed', self.undo(result)['overall'])
        self.assertEqual(b'late user file', target.read_bytes())

    def test_failed_source_removal_leaves_reversible_partial_copy(self):
        source = self.file(self.mods / 'a.zipmod')
        plan = self.plan('backup', [source])
        unlink = Path.unlink
        def fail_source(path, *args, **kwargs):
            if path == source:
                raise PermissionError('synthetic source is locked')
            return unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', new=fail_source):
            result = self.execute(plan)
        task = result['tasks'][0]
        self.assertEqual('partial', result['overall'])
        self.assertEqual('failed', task['state'])
        self.assertTrue(task['target_created'])
        self.assertFalse(task['source_removed'])
        self.assertEqual(source.read_bytes(), Path(task['target']).read_bytes())
        undone = self.undo(result)
        self.assertEqual('completed', undone['overall'])
        self.assertTrue(undone['tasks'][0]['target_removed'])
        self.assertFalse(undone['tasks'][0]['source_removed'])
        self.assertTrue(source.exists())
        self.assertFalse(Path(task['target']).exists())

    def test_target_changed_before_source_unlink_preserves_source(self):
        source = self.file(self.mods / 'a.zipmod', b'only original')
        plan = self.plan('backup', [source])
        target = Path(plan['tasks'][0]['target'])
        save = actions._Journal.save
        def change_target(journal):
            if any(t['phase'] == 'removing_source' for t in journal.receipt['tasks']):
                target.write_bytes(b'user changed the copy')
            return save(journal)
        with patch.object(actions._Journal, 'save', new=change_target):
            result = self.execute(plan)
        self.assertEqual('failed', result['tasks'][0]['state'])
        self.assertFalse(result['tasks'][0]['source_removed'])
        self.assertEqual(b'only original', source.read_bytes())
        self.assertEqual(b'user changed the copy', target.read_bytes())

    def test_rollback_rechecks_restored_source_before_removing_backup(self):
        source = self.file(self.mods / 'a.zipmod', b'only original')
        receipt = self.execute(self.plan('backup', [source]))
        target = Path(receipt['tasks'][0]['target'])
        save = actions._Journal.save
        def change_restored(journal):
            if (journal.receipt['operation'] == 'rollback' and
                    any(t['phase'] in ('removing_source', 'removing_target')
                        for t in journal.receipt['tasks'])):
                source.write_bytes(b'new user file')
            return save(journal)
        with patch.object(actions._Journal, 'save', new=change_restored):
            result = self.undo(receipt)
        self.assertEqual('failed', result['tasks'][0]['state'])
        self.assertEqual(b'new user file', source.read_bytes())
        self.assertEqual(b'only original', target.read_bytes())

    def test_source_changes_before_publication_are_not_installed(self):
        source = self.file(self.library / 'a.zipmod', b'original')
        plan = self.plan('install', [source])
        save = actions._Journal.save
        def change_source(journal):
            if any(t['phase'] == 'publishing' for t in journal.receipt['tasks']):
                source.write_bytes(b'changed source')
            return save(journal)
        with patch.object(actions._Journal, 'save', new=change_source):
            result = self.execute(plan)
        self.assertEqual('failed', result['overall'])
        self.assertFalse(Path(plan['tasks'][0]['target']).exists())
        self.assertEqual(b'changed source', source.read_bytes())

    def test_cancel_during_copy_discards_only_temporary_file(self):
        sources = [self.file(self.library / f'{n}.zipmod', b'0123456789' * 4)
                   for n in range(2)]
        plan = self.plan('install', sources)
        phase = actions._phase
        class ChunkCancellation:
            copying = False
            checks = 0
            def is_set(self):
                if self.copying:
                    self.checks += 1
                return self.checks >= 3
        cancel = ChunkCancellation()
        def start_copy(task, journal, name):
            phase(task, journal, name)
            if name == 'copying':
                cancel.copying = True
        with patch.object(actions, '_phase', side_effect=start_copy), \
                patch.object(actions, 'CHUNK_BYTES', 4):
            result = self.execute(plan, cancel=cancel)
        self.assertEqual('cancelled', result['overall'])
        self.assertEqual(['cancelled', 'pending'], [t['state'] for t in result['tasks']])
        self.assertFalse(any(Path(t['target']).exists() for t in plan['tasks']))
        self.assertEqual([], list(self.mods.rglob('.kks-copy-*')))
        self.assertTrue(all(s.exists() for s in sources))

    def test_cancel_after_publication_keeps_copy_and_source_for_rollback(self):
        sources = [self.file(self.mods / f'{n}.zipmod') for n in range(2)]
        plan = self.plan('backup', sources)
        target = Path(plan['tasks'][0]['target'])
        cancel = threading.Event()
        publish = actions._publish
        def cancel_published(temporary, destination):
            publish(temporary, destination)
            if destination == target:
                cancel.set()
        with patch.object(actions, '_publish', side_effect=cancel_published):
            result = self.execute(plan, cancel=cancel)
        self.assertEqual('cancelled', result['overall'])
        self.assertTrue(result['tasks'][0]['target_created'])
        self.assertFalse(result['tasks'][0]['source_removed'])
        self.assertEqual('pending', result['tasks'][1]['state'])
        self.assertEqual(sources[0].read_bytes(), target.read_bytes())
        self.assertEqual('completed', self.undo(result)['overall'])
        self.assertTrue(all(s.exists() for s in sources))
        self.assertFalse(target.exists())

    def test_cancelled_rollback_can_be_retried_from_original_receipt(self):
        source = self.file(self.mods / 'a.zipmod')
        receipt = self.execute(self.plan('backup', [source]))
        target = Path(receipt['tasks'][0]['target'])
        cancel = threading.Event()
        publish = actions._publish
        def cancel_restored(temporary, destination):
            publish(temporary, destination)
            if destination == source:
                cancel.set()
        with patch.object(actions, '_publish', side_effect=cancel_restored):
            result = self.undo(receipt, cancel=cancel)
        self.assertEqual('cancelled', result['overall'])
        self.assertTrue(result['tasks'][0]['restored_source'])
        self.assertTrue(source.exists())
        self.assertTrue(target.exists())
        self.assertEqual('completed', self.undo(receipt)['overall'])
        self.assertTrue(source.exists())
        self.assertFalse(target.exists())

    def test_cancel_on_final_progress_keeps_completed_action(self):
        source = self.file(self.library / 'a.zipmod')
        cancel = threading.Event()
        def progress(text, done, total):
            if done == total:
                cancel.set()
        result = self.execute(self.plan('install', [source]), cancel=cancel, progress=progress)
        self.assertEqual('cancelled', result['overall'])
        self.assertEqual('completed', result['tasks'][0]['state'])
        self.assertTrue(Path(result['tasks'][0]['target']).exists())

    def test_journal_failure_before_mutation_stops_without_data_changes(self):
        source = self.file(self.mods / 'a.zipmod')
        plan = self.plan('backup', [source])
        path = self.root / 'receipt.json'
        with patch.object(actions.os, 'replace', side_effect=OSError('synthetic full disk')):
            with self.assertRaises(actions.ReceiptError) as error:
                actions.execute_plan(plan, path)
        self.assertEqual('receipt_error', error.exception.receipt['overall'])
        self.assertTrue(source.exists())
        self.assertFalse(Path(plan['tasks'][0]['target']).exists())
        self.assertEqual('pending', json.loads(path.read_text(encoding='utf-8'))['tasks'][0]['state'])

    def test_journal_failure_after_publication_can_undo_from_durable_proof(self):
        sources = [self.file(self.mods / f'{n}.zipmod') for n in range(2)]
        plan = self.plan('backup', sources)
        path = self.root / 'receipt.json'
        replace = actions.os.replace
        def fail_committed(temporary, destination):
            if Path(destination) == path:
                data = json.loads(Path(temporary).read_text(encoding='utf-8'))
                if any(t['phase'] == 'target_committed' for t in data['tasks']):
                    raise OSError('synthetic receipt disk failure after publish')
            return replace(temporary, destination)
        with patch.object(actions.os, 'replace', side_effect=fail_committed):
            with self.assertRaises(actions.ReceiptError) as error:
                actions.execute_plan(plan, path)
        live = error.exception.receipt
        self.assertEqual('receipt_error', live['overall'])
        self.assertTrue(live['tasks'][0]['target_created'])
        self.assertEqual('pending', live['tasks'][1]['state'])
        persisted = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual('publishing', persisted['tasks'][0]['phase'])
        self.assertFalse(persisted['tasks'][0]['target_created'])
        self.assertIsNotNone(persisted['tasks'][0]['target_identity'])
        self.assertEqual('completed', self.undo(persisted)['overall'])
        self.assertTrue(all(s.exists() for s in sources))
        self.assertFalse(Path(plan['tasks'][0]['target']).exists())

    def test_cleanup_failure_does_not_hide_receipt_failure(self):
        source = self.file(self.library / 'a.zipmod')
        plan = self.plan('install', [source])
        unlink = Path.unlink
        def fail_cleanup(path, *args, **kwargs):
            if path.name.startswith('.kks-receipt-'):
                raise PermissionError('synthetic temporary file lock')
            return unlink(path, *args, **kwargs)
        with patch.object(actions.os, 'replace', side_effect=OSError('synthetic journal failure')), \
                patch.object(Path, 'unlink', new=fail_cleanup):
            with self.assertRaises(actions.ReceiptError) as error:
                actions.execute_plan(plan, self.root / 'receipt.json')
        self.assertEqual('receipt_error', error.exception.receipt['overall'])
        self.assertTrue(any(i['code'] == 'cleanup_error' for i in error.exception.receipt['issues']))
        self.assertFalse(Path(plan['tasks'][0]['target']).exists())

    def test_modified_receipt_is_preserved_and_stops_all_actions(self):
        source = self.file(self.library / 'a.zipmod')
        plan = self.plan('install', [source])
        path = self.root / 'receipt.json'
        def modify(text, done, total):
            path.write_bytes(b'externally changed receipt')
        with self.assertRaises(actions.ReceiptError):
            actions.execute_plan(plan, path, progress=modify)
        self.assertEqual(b'externally changed receipt', path.read_bytes())
        self.assertFalse(Path(plan['tasks'][0]['target']).exists())

    def test_source_parent_link_substitution_and_rollback_boundary(self):
        source = self.file(self.library / 'folder/a.zipmod')
        outside = self.root / 'outside'
        outside.mkdir()
        plan = self.plan('install', [source])
        moved = self.library / 'moved-folder'
        source.parent.rename(moved)
        try:
            source.parent.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f'Symlink creation unavailable: {exc}')
        self.assertEqual('failed', self.execute(plan)['overall'])
        source = self.file(self.mods / 'folder/b.zipmod')
        receipt = self.execute(self.plan('backup', [source]))
        source.parent.rmdir()
        source.parent.symlink_to(outside, target_is_directory=True)
        self.assertEqual('failed', self.undo(receipt)['overall'])
        self.assertFalse((outside / source.name).exists())
        self.assertTrue(Path(receipt['tasks'][0]['target']).exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows junction test')
    def test_real_junction_target_boundary_is_rejected(self):
        import _winapi
        source = self.file(self.library / 'a.zipmod')
        plan = self.plan('install', [source])
        outside = self.root / 'outside'
        outside.mkdir()
        link = self.mods / 'KKSResolver'
        _winapi.CreateJunction(str(outside), str(link))
        self.addCleanup(link.rmdir)
        self.assertTrue(link.is_junction())
        self.assertEqual('failed', self.execute(plan)['overall'])
        self.assertFalse((outside / source.name).exists())

    def test_tampered_rollback_target_outside_root_is_rejected(self):
        source = self.file(self.library / 'a.zipmod')
        receipt = self.execute(self.plan('install', [source]))
        outside = self.file(self.root / 'outside.zipmod', source.read_bytes())
        original_target = Path(receipt['tasks'][0]['target'])
        tampered = copy.deepcopy(receipt)
        tampered['tasks'][0]['target'] = str(outside)
        self.assertEqual('failed', self.undo(tampered)['overall'])
        self.assertTrue(outside.exists())
        self.assertTrue(original_target.exists())

    def test_cancel_plan_before_start_does_not_hash_or_execute(self):
        source = self.file(self.library / 'a.zipmod')
        cancel = threading.Event()
        cancel.set()
        with patch.object(actions, '_fingerprint', side_effect=AssertionError('must not hash')):
            plan = self.plan('install', [source], cancel=cancel)
        self.assertTrue(plan['cancelled'])
        self.assertEqual([], plan['tasks'])
        with self.assertRaises(ValueError):
            self.execute(plan)

    def test_cancel_plan_during_hash_stops_remaining_files(self):
        sources = [self.file(self.library / f'{n}.zipmod', b'0123456789' * 4)
                   for n in range(2)]
        class ReadCancellation:
            checks = 0
            def is_set(self):
                self.checks += 1
                return self.checks >= 6
        fingerprint = actions._fingerprint
        observed = []
        def track(path, cancel=None):
            observed.append(path)
            return fingerprint(path, cancel)
        with patch.object(actions, 'CHUNK_BYTES', 4), \
                patch.object(actions, '_fingerprint', side_effect=track):
            plan = self.plan('install', sources, cancel=ReadCancellation())
        self.assertTrue(plan['cancelled'])
        self.assertEqual([sources[0]], observed)
        self.assertEqual([], plan['tasks'])
        self.assertFalse((self.mods / 'KKSResolver').exists())

    def test_plan_progress_cancellation_retains_reviewed_tasks_but_refuses_execution(self):
        sources = [self.file(self.library / f'{n}.zipmod') for n in range(2)]
        cancel = threading.Event()
        events = []
        def progress(text, done, total):
            events.append((text, done, total))
            if done == 1:
                cancel.set()
        plan = self.plan('install', sources, cancel=cancel, progress=progress)
        self.assertTrue(plan['cancelled'])
        self.assertEqual(1, len(plan['tasks']))
        self.assertTrue(all(total == 2 for _, _, total in events))
        with self.assertRaises(ValueError):
            self.execute(plan)
        self.assertFalse((self.mods / 'KKSResolver').exists())


if __name__ == '__main__':
    unittest.main()
