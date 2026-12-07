"""Explicit, journalled file actions; no scanning, game discovery or shell calls.

Plans/receipts are JSON dictionaries. Only caller-selected files are acted on.
All existing targets are refused, even identical ones. Symlinks, junctions and
other reparse components are refused, including ones appearing after planning.
This is cooperative local file management, not a sandbox against an adversary
continually renaming ancestors between filesystem syscalls.
"""

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid

OPERATIONS = {'install', 'backup', 'restore', 'delete_backup'}
CHUNK_BYTES = 1024 * 1024


class ReceiptError(OSError):
    """Journal failure: execution stops; receipt holds the latest in-memory facts."""

    def __init__(self, message, receipt):
        super().__init__(message)
        self.receipt = receipt
        receipt.update(overall='receipt_error', journal_error=message, finished_at=_now())
        for task in receipt['tasks']:
            if task['state'] == 'running':
                task.update(state='failed', error=message)
        _summary(receipt)


class _Cancelled(Exception):
    pass


def _now():
    return datetime.now(timezone.utc).isoformat()


def _summary(receipt):
    counts = Counter(task['state'] for task in receipt['tasks'])
    receipt['summary'] = {state: counts[state] for state in
                          ('pending', 'running', 'completed', 'failed', 'cancelled', 'skipped')}


def _cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise _Cancelled('用户取消')


def _plain(path):
    """Check every existing ancestor, not just Path.is_symlink on the leaf."""
    path = Path(os.path.abspath(os.fspath(path)))
    for part in reversed((path, *path.parents)):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError(f'拒绝 symlink/junction/reparse 路径：{part}')
    return path.resolve(strict=False)


def _inside(path, root):
    return path != root and path.is_relative_to(root)


def _exists(path):
    return os.path.lexists(path)


def _identity(info):
    return [info.st_dev, info.st_ino]


def _stable(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _fingerprint(path, cancel=None):
    path = _plain(path)
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError(f'只允许普通文件：{path}')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        before = os.fstat(stream.fileno())
        while True:
            _cancel(cancel)
            block = stream.read(CHUNK_BYTES)
            if not block:
                break
            digest.update(block)
        after = os.fstat(stream.fileno())
    _plain(path)
    if _stable(before) != _stable(after) or _stable(after) != _stable(path.stat()):
        raise ValueError(f'读取时文件发生变化：{path}')
    return {'sha256': digest.hexdigest(), 'bytes': after.st_size,
            'identity': _identity(after), 'mtime_ns': after.st_mtime_ns}


def _check(path, task, identity=None, cancel=None):
    actual = _fingerprint(path, cancel)
    if actual['sha256'] != task['sha256'] or actual['bytes'] != task['bytes']:
        raise ValueError(f'内容已变化，拒绝操作：{path}')
    if identity is not None and actual['identity'] != identity:
        raise ValueError(f'文件身份已变化，拒绝操作：{path}')
    return actual


def _context(plan):
    if plan.get('operation') not in OPERATIONS:
        raise ValueError('operation 必须是 install/backup/restore/delete_backup')
    if not re.fullmatch(r'[0-9a-f]{32}', plan.get('plan_id', '')):
        raise ValueError('无效 plan_id')
    game = _plain(plan['game_root'])
    if not game.is_dir():
        raise ValueError('game_root 必须是已存在的普通目录')
    mods = _plain(game / 'mods')
    if mods != Path(plan['mods_root']):
        raise ValueError('mods_root 必须是 game_root/mods')
    backup = _plain(plan['backup_root'])
    if mods == backup or mods.is_relative_to(backup) or backup.is_relative_to(mods):
        raise ValueError('mods_root 与 backup_root 不得重叠')
    for directory in (mods, backup):
        if directory.exists() and not directory.is_dir():
            raise ValueError(f'根路径不是目录：{directory}')
    allowed = [_plain(path) for path in plan.get('allowed_sources', [])]
    return game, mods, backup, allowed


def _paths(plan, task):
    _, mods, backup, allowed = _context(plan)
    source = _plain(task['source'])
    target = _plain(task['target'])
    op = plan['operation']
    if op == 'install':
        if not any(_inside(source, root) for root in allowed):
            raise ValueError('安装源不在 allowed_sources 目录内')
        expected = mods / 'KKSResolver' / source.name
    elif op == 'backup':
        if not _inside(source, mods):
            raise ValueError('备份源必须位于 mods 内')
        expected = backup / source.relative_to(mods)
    else:
        if not _inside(source, backup) or source.is_relative_to(backup / '.recycle'):
            raise ValueError('源必须位于 backup 内且不能来自 .recycle；回收区请用 rollback')
        relative = source.relative_to(backup)
        expected = ((mods / relative) if op == 'restore' else
                    backup / '.recycle' / plan['plan_id'] / task['id'] / relative)
    if target != _plain(expected):
        raise ValueError('目标路径不符合动作计划的根目录/相对路径')
    if source == target or (_exists(source) and _exists(target) and os.path.samefile(source, target)):
        raise ValueError('源和目标是同一文件')
    if not re.fullmatch(r'[0-9a-f]{64}', task.get('sha256', '')) or type(task.get('bytes')) is not int or task['bytes'] < 0:
        raise ValueError('任务缺少有效 sha256/bytes')
    return source, target


def build_plan(operation, paths, game_root, backup_root=None, allowed_sources=(),
               cancel=None, progress=None):
    """Read-only plan. Bad roots/operation raise ValueError; bad files enter issues.

    backup defaults to game_root/mods_backup. Each regular file has one task.
    install flattens basenames into mods/KKSResolver; ambiguous names are all
    excluded. This module never infers unused files or recursively selects files.
    cancel is an Event-like object; a cancelled plan is returned with
    cancelled=True and cannot be executed. progress(text, done, total) reports
    files before/after hashing (total=0 when paths has no length).
    """
    game = _plain(game_root)
    plan = {'schema_version': 1, 'plan_id': uuid.uuid4().hex, 'operation': operation,
            'game_root': str(game), 'mods_root': str(game / 'mods'),
            'backup_root': str(_plain(backup_root if backup_root is not None else game / 'mods_backup')),
            'allowed_sources': [str(_plain(p)) for p in allowed_sources],
            'created_at': _now(), 'tasks': [], 'issues': [], 'cancelled': False}
    _, mods, backup, allowed = _context(plan)
    if any(not p.is_dir() for p in allowed):
        raise ValueError('allowed_sources 必须是已存在的目录')
    candidates, seen = [], set()
    total = len(paths) if hasattr(paths, '__len__') else 0
    for number, value in enumerate(paths, 1):
        try:
            _cancel(cancel)
            _notify(plan, progress, f'计划校验：{value}', number - 1, total)
            _cancel(cancel)
            source = _plain(value)
            if source in seen:
                raise ValueError('重复的源文件')
            seen.add(source)
            task = {'id': f'{number:06d}', 'source': str(source),
                    'sha256': '0' * 64, 'bytes': 0}
            if operation == 'install':
                target = mods / 'KKSResolver' / source.name
            elif operation == 'backup':
                target = backup / source.relative_to(mods)
            elif operation == 'restore':
                target = mods / source.relative_to(backup)
            else:
                target = backup / '.recycle' / plan['plan_id'] / task['id'] / source.relative_to(backup)
            task['target'] = str(target)
            _paths(plan, task)
            if _exists(target):
                raise FileExistsError(f'目标已存在，拒绝覆盖：{target}')
            fingerprint = _fingerprint(source, cancel)
            task.update(sha256=fingerprint['sha256'], bytes=fingerprint['bytes'],
                        source_identity=fingerprint['identity'])
            candidates.append(task)
        except _Cancelled:
            plan['cancelled'] = True
            break
        except (OSError, ValueError, TypeError) as exc:
            plan['issues'].append({'source': str(value), 'code': 'invalid_file',
                                   'message': f'{type(exc).__name__}: {exc}'})
        _notify(plan, progress, f'计划已检查：{value}', number, total)
        if cancel is not None and cancel.is_set():
            plan['cancelled'] = True
            break
    if cancel is not None and cancel.is_set():
        plan['cancelled'] = True
    counts = Counter(os.path.normcase(t['target']) for t in candidates)
    for task in candidates:
        if counts[os.path.normcase(task['target'])] > 1:
            plan['issues'].append({'source': task['source'], 'code': 'target_collision',
                                   'message': '多个源映射到同一目标，全部排除'})
        else:
            plan['tasks'].append(task)
    return plan


def _mkdir(path):
    _plain(path)
    path.mkdir(parents=True, exist_ok=True)
    _plain(path)


def _publish(temporary, target):
    """Atomic no-replace publication on the destination filesystem."""
    _plain(temporary)
    _plain(target)
    if os.name == 'nt':
        os.rename(temporary, target)  # Windows rename fails if target exists.
    else:
        os.link(temporary, target, follow_symlinks=False)
        temporary.unlink()


def _cleanup(temporary, identity, issues):
    try:
        if temporary is not None and _exists(temporary):
            _plain(temporary)
            if _identity(temporary.stat()) != identity:
                raise ValueError('临时文件身份变化，未清理')
            temporary.unlink()
    except (OSError, ValueError) as exc:
        # Cleanup must not mask a journal failure and allow later tasks to run.
        issues.append({'code': 'cleanup_error', 'path': str(temporary),
                       'message': f'{type(exc).__name__}: {exc}'})


class _Journal:
    def __init__(self, path, receipt):
        self.path = _plain(path)
        self.receipt = receipt
        self.last = None
        self.identity = None
        reserved = {Path(os.path.abspath(t[k])) for t in receipt['tasks'] for k in ('source', 'target')}
        if (any(self.path.is_relative_to(p) or p.is_relative_to(self.path) for p in reserved) or
                self.path == Path(receipt.get('forward_receipt_path', '/__no_receipt__'))):
            raise ValueError('回执路径与动作文件/原回执重叠')
        if _exists(self.path):
            raise FileExistsError(f'回执已存在：{self.path}')
        _mkdir(self.path.parent)
        receipt['receipt_path'] = str(self.path)
        self.save()

    def save(self):
        temporary, identity = None, None
        try:
            _plain(self.path)
            self.receipt['updated_at'] = _now()
            _summary(self.receipt)
            payload = (json.dumps(self.receipt, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
            fd, name = tempfile.mkstemp(prefix='.kks-receipt-', dir=self.path.parent)
            temporary = Path(name)
            with os.fdopen(fd, 'wb') as stream:
                identity = _identity(os.fstat(stream.fileno()))
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            _plain(self.path)
            if self.last is None:
                _publish(temporary, self.path)
            else:
                actual = _fingerprint(self.path)
                if actual['sha256'] != self.last or actual['identity'] != self.identity:
                    raise ValueError('回执被外部修改，停止后续动作')
                os.replace(temporary, self.path)
            self.identity = identity
            self.last = hashlib.sha256(payload).hexdigest()
        except Exception as exc:
            raise ReceiptError(f'无法持久保存回执：{exc}', self.receipt) from exc
        finally:
            _cleanup(temporary, identity, self.receipt['issues'])


def _phase(task, journal, name):
    task['phase'] = name
    task['history'].append({'phase': name, 'at': _now()})
    journal.save()


def _copy(source, target, task, journal, cancel, validate, identity_key, source_identity):
    """Copy/verify to a private sibling, journal identity, then publish atomically."""
    temporary, temp_identity = None, None
    try:
        validate()
        if _exists(target):
            raise FileExistsError(f'目标已存在，拒绝覆盖：{target}')
        _mkdir(target.parent)
        validate()
        fd, name = tempfile.mkstemp(prefix='.kks-copy-', dir=target.parent)
        temporary = Path(name)
        with os.fdopen(fd, 'wb') as output:
            temp_identity = _identity(os.fstat(output.fileno()))
            task['temporary_path'] = str(temporary)
            task['temporary_identity'] = temp_identity
            _phase(task, journal, 'copying')
            with source.open('rb') as incoming:
                before = os.fstat(incoming.fileno())
                while True:
                    _cancel(cancel)
                    block = incoming.read(CHUNK_BYTES)
                    if not block:
                        break
                    output.write(block)
                if _stable(before) != _stable(os.fstat(incoming.fileno())):
                    raise ValueError('复制过程中源文件改变')
            output.flush()
            os.fsync(output.fileno())
        _check(temporary, task, temp_identity, cancel)
        validate()
        _cancel(cancel)
        task[identity_key] = temp_identity
        _phase(task, journal, 'publishing')
        validate()
        _check(source, task, source_identity, cancel)
        _publish(temporary, target)
        task['target_created' if identity_key == 'target_identity' else 'restored_source'] = True
        _phase(task, journal, 'target_committed')
    finally:
        _cleanup(temporary, temp_identity, journal.receipt['issues'])


def _remove(path, task, identity, journal, cancel, validate, survivor=None, undo=False):
    validate()
    _check(path, task, identity, cancel)
    _cancel(cancel)
    _phase(task, journal, 'removing_target' if undo else 'removing_source')
    validate()
    if survivor is not None:
        kept_path, kept_identity = survivor
        _check(kept_path, task, kept_identity, cancel)
    _check(path, task, identity, cancel)
    path.unlink()
    task['target_removed' if undo else 'source_removed'] = True
    _phase(task, journal, 'target_removed' if undo else 'source_removed')


def _forward(plan, task, journal, cancel):
    validate = lambda: _paths(plan, task)
    source, target = validate()
    _check(source, task, task.get('source_identity'), cancel)
    _copy(source, target, task, journal, cancel, validate, 'target_identity', task['source_identity'])
    if plan['operation'] != 'install':
        _remove(source, task, task['source_identity'], journal, cancel, validate,
                survivor=(target, task['target_identity']))


def _undo(plan, task, journal, cancel):
    validate = lambda: _paths(plan, task)
    source, target = validate()
    forward = task['forward']
    proof = forward.get('target_identity')
    if not proof:
        task['state'] = 'skipped'
        task['note'] = '原任务未发布目标；没有可撤销的文件动作'
        return
    if not _exists(target):
        if plan['operation'] != 'install':
            _check(source, task, cancel=cancel)
        task['state'] = 'skipped'
        task['note'] = '原目标已不存在；原位置已恢复或安装副本已移除'
        return
    _check(target, task, proof, cancel)
    survivor = None
    if plan['operation'] != 'install':
        if not _exists(source):
            _copy(target, source, task, journal, cancel, validate, 'restored_identity', proof)
        restored = _check(source, task, cancel=cancel)
        survivor = (source, restored['identity'])
    _remove(target, task, proof, journal, cancel, validate, survivor=survivor, undo=True)


def _notify(receipt, progress, text, done, total):
    if progress is not None:
        try:
            progress(text, done, total)
        except Exception as exc:
            receipt['issues'].append({'code': 'progress_error', 'message': f'{type(exc).__name__}: {exc}'})


def _run(plan, receipt_path, cancel, progress, undo=False):
    # Detach all caller-owned containers and reject non-JSON plan values.
    plan = json.loads(json.dumps(plan))
    _context(plan)
    if plan.get('cancelled') and not undo:
        raise ValueError('已取消的计划不得执行，请重新生成计划')
    ids = [t['id'] for t in plan['tasks']]
    if len(ids) != len(set(ids)) or any(not re.fullmatch(r'[0-9]{6}', str(x)) for x in ids):
        raise ValueError('任务 id 必须是唯一的六位数字')
    receipt = {k: v for k, v in plan.items() if k != 'tasks'}
    for key in ('finished_at', 'summary', 'receipt_path', 'updated_at', 'journal_error'):
        receipt.pop(key, None)
    receipt['plan_created_at'] = plan.get('plan_created_at', plan['created_at'])
    receipt.update(receipt_id=uuid.uuid4().hex, created_at=_now(), tasks=[],
                   overall='running', cancelled=False)
    if undo:
        receipt.update(operation='rollback', forward_operation=plan['operation'],
                       forward_receipt_path=plan.get('receipt_path'),
                       forward_receipt_id=plan.get('receipt_id'))
        receipt['forward_issues'] = receipt['issues']
        receipt['issues'] = []
    for original in plan['tasks']:
        task = {k: original[k] for k in ('id', 'source', 'target', 'sha256', 'bytes', 'source_identity')}
        task.update(state='pending', phase='pending', error=None, history=[],
                    target_created=False, source_removed=False, target_identity=None)
        if undo:
            task.update(restored_source=False, target_removed=False, restored_identity=None)
            task['forward'] = {k: original.get(k) for k in
                               ('state', 'phase', 'target_created', 'source_removed', 'target_identity')}
        receipt['tasks'].append(task)
    journal = _Journal(receipt_path, receipt)
    total = len(receipt['tasks'])
    for index, task in enumerate(receipt['tasks']):
        try:
            _cancel(cancel)
            _notify(receipt, progress, f"{'回退' if undo else '执行'}：{task['source']}", index, total)
            _cancel(cancel)
        except _Cancelled:
            receipt['cancelled'] = True
            break
        task['state'] = 'running'
        _phase(task, journal, 'validating')
        try:
            if undo:
                _undo(plan, task, journal, cancel)
            else:
                _forward(plan, task, journal, cancel)
            if task['state'] != 'skipped':
                task['state'] = 'completed'
        except _Cancelled as exc:
            task.update(state='cancelled', error=str(exc))
            receipt['cancelled'] = True
        except ReceiptError:
            raise  # No further mutation is allowed without a writable journal.
        except Exception as exc:
            task.update(state='failed', error=f'{type(exc).__name__}: {exc}')
        _phase(task, journal, 'finished')
        _notify(receipt, progress, f"{task['state']}：{task['source']}", index + 1, total)
        if receipt['cancelled']:
            break
    if cancel is not None and cancel.is_set():
        receipt['cancelled'] = True
    _summary(receipt)
    states = receipt['summary']
    successful = states['completed'] + states['skipped']
    changed = any(t.get(key) for t in receipt['tasks'] for key in
                  ('target_created', 'source_removed', 'restored_source', 'target_removed'))
    receipt['overall'] = ('cancelled' if receipt['cancelled'] else
                          'partial' if (successful or changed) and (states['failed'] or receipt['issues']) else
                          'failed' if states['failed'] or receipt['issues'] else 'completed')
    receipt['finished_at'] = _now()
    journal.save()
    return receipt


def execute_plan(plan, receipt_path, cancel=None, progress=None):
    """Execute reviewed tasks, journalling before/after each mutation.

    Returns a JSON receipt. Per-file failures are recorded and later tasks run.
    Cancellation leaves unstarted tasks pending, retaining completed/partial
    effects for rollback. Existing receipt paths are refused. Journal failures
    raise ReceiptError (with .receipt) and stop all subsequent file actions.
    progress(text, done, total) runs before/after tasks; callback errors are issues.
    """
    return _run(plan, receipt_path, cancel, progress)


def rollback(receipt, new_receipt_path, cancel=None, progress=None):
    """Undo proven forward effects in reverse order, with a separate receipt.

    Accepts only a forward receipt dictionary, never a rollback receipt. Files
    must still match the recorded SHA256/size and created-target file identity.
    Changed files/conflicts are preserved and reported, not forcibly removed.
    Task source/target fields keep their forward meaning; operation is rollback.
    """
    if not receipt.get('receipt_id') or receipt.get('operation') not in OPERATIONS:
        raise ValueError('rollback 需要正向执行回执')
    reverse = json.loads(json.dumps(receipt))
    reverse['tasks'].reverse()
    return _run(reverse, new_receipt_path, cancel, progress, undo=True)
