import os
import uuid

import pytest

from tasks import Conflict, TaskStore


def rid():
    return str(uuid.uuid4())


def test_duplicate_revision_lifecycle_and_private_files(tmp_path):
    store = TaskStore(tmp_path / 'state' / 'tasks.sqlite3')
    request = rid()
    task = store.create(request, 'Synthetic task', accepted_constraints=[{'text': 'blue', 'source': 'owner', 'as_of': '2026-12-19'}])
    assert store.create(request, 'Synthetic task', accepted_constraints=task['accepted_constraints']) == task
    with pytest.raises(Conflict):
        store.create(request, 'Changed')
    assert os.stat(store.path).st_mode & 0o777 == 0o600
    assert os.stat(store.path.parent).st_mode & 0o777 == 0o700
    assert store.get(task['task_id'], guest=True) is None
    request2 = rid()
    running = store.update(task['task_id'], request2, 1, status='running')
    assert store.update(task['task_id'], request2, 1, status='running') == running
    with pytest.raises(Conflict):
        store.update(task['task_id'], rid(), 1, status='complete')
    done = store.update(task['task_id'], rid(), 2, status='complete')
    assert done['revision'] == 3
    with pytest.raises(Conflict):
        store.update(task['task_id'], rid(), 3, status='running')
    store.close()


def test_restart_and_retention(tmp_path):
    now = [1000000.0]
    path = tmp_path / 'state' / 'tasks.sqlite3'
    store = TaskStore(path, clock=lambda: now[0])
    task = store.create(rid(), 'Retained')
    store.close()
    store = TaskStore(path, clock=lambda: now[0])
    assert store.get(task['task_id']) == task
    now[0] += 31 * 86400
    assert store.purge() == 1
    assert store.get(task['task_id']) is None
    store.close()


def test_transaction_rollback(tmp_path):
    store = TaskStore(tmp_path / 'state' / 'tasks.sqlite3')
    with pytest.raises(RuntimeError):
        with store.transaction() as db:
            db.execute('INSERT INTO tasks VALUES (?,?,?)', ('bad', '{}', 0))
            raise RuntimeError('synthetic crash')
    assert store.get('bad') is None
    store.close()
