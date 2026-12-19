import uuid

import pytest

from memory_ops import MemoryCoordinator
from notes import NotesIndex
from receipts import ReceiptStore
from tasks import Conflict


def uid():
    return str(uuid.uuid4())


def setup(tmp_path, **kwargs):
    store = ReceiptStore(tmp_path / 'state' / 'tasks.sqlite3')
    calls = []
    memory = MemoryCoordinator(store, invalidate=lambda: calls.append('invalidated'), **kwargs)
    return store, memory, calls


def test_clear_remember_duplicate_forget_and_restart(tmp_path):
    store, memory, calls = setup(tmp_path)
    request = uid()
    r = memory.handle('remember the robot is blue', request)
    assert r['state'] == 'verified'
    assert memory.handle('remember the robot is blue', request) == r
    assert len(memory.retrieve('personal')) == 1
    forgotten = memory.handle('forget that', uid())
    assert forgotten['state'] == 'verified' and calls
    assert memory.retrieve('personal') == []
    store.close()
    store, memory, calls = setup(tmp_path)
    assert memory.retrieve('personal') == []
    assert memory.handle('forget that', uid())['state'] == 'cancelled'
    store.close()


def test_unclear_confirmation_and_ambient_not_saved(tmp_path):
    store, memory, calls = setup(tmp_path)
    assert memory.handle('the robot looks blue', uid()) is None
    request = uid()
    proposal = memory.handle('remember that', request, selected_text='Robot is blue')
    r = proposal['receipt']
    assert r['state'] == 'prepared' and memory.retrieve('personal') == []
    with pytest.raises(Conflict):
        memory.remember(request, 'Robot is blue', clear=True)
    result = memory.confirm(r['receipt_id'], r['confirmation_id'], r['intent_hash'])
    assert result['state'] == 'verified'
    store.close()


def test_guest_blocks_reads_writes_and_confirm(tmp_path):
    store, memory, calls = setup(tmp_path)
    p = memory.remember(uid(), 'Synthetic fact', clear=False)['receipt']
    memory.set_guest(True)
    assert memory.retrieve('personal') == []
    with pytest.raises(PermissionError):
        memory.remember(uid(), 'No')
    with pytest.raises(PermissionError):
        memory.confirm(p['receipt_id'], p['confirmation_id'], p['intent_hash'])
    with pytest.raises(PermissionError):
        memory.forget(uid())
    memory.set_guest(False)
    assert memory.retrieve('personal') == []
    store.close()


def test_writer_offline_tombstone_and_index_invalidation(tmp_path):
    class Writer:
        facts = {}
        def save(self, fact):
            self.facts[fact['fact_id']] = fact
        def read(self, fact_id):
            return self.facts.get(fact_id)
        def delete(self, fact, revision):
            raise TimeoutError()
        def note_rel(self, fact):
            return 'Memories/' + fact['fact_id'] + '.md'
    index = NotesIndex(str(tmp_path / 'vault'))
    store, memory, calls = setup(tmp_path, writer=Writer(), notes_index=index)
    assert memory.remember(uid(), 'Synthetic fact')['state'] == 'verified'
    fact = memory.retrieve('personal')[0]
    generation = index.generation
    r = memory.forget(uid(), fact['fact_id'])
    assert r['state'] == 'unknown' and memory.retrieve('personal') == []
    # The index hides the vault file the writer used, not the internal memory: reference.
    assert index.generation > generation and 'Memories/' + fact['fact_id'] + '.md' in index.hidden_notes
    assert store.reconcile(r['receipt_id'])['state'] == 'unknown'
    assert memory.facts.get(fact['fact_id']) is None
    memory.writer.facts.clear()
    assert store.reconcile(r['receipt_id'])['state'] == 'verified'
    store.close()


def test_forget_remains_available_with_writes_disabled(tmp_path):
    store, memory, calls = setup(tmp_path)
    memory.remember(uid(), 'Synthetic fact')
    memory.writes_enabled = False
    assert memory.handle('forget that', uid())['state'] == 'verified'
    with pytest.raises(PermissionError):
        memory.remember(uid(), 'Not saved')
    store.close()


def test_failed_writer_does_not_expose_unverified_fact(tmp_path):
    class Offline:
        def save(self, fact):
            raise TimeoutError()
        def read(self, fact_id):
            return None
        def note_rel(self, fact):
            return 'Memories/' + fact['fact_id'] + '.md'
    store, memory, calls = setup(tmp_path, writer=Offline())
    assert memory.remember(uid(), 'Unverified fact')['state'] == 'unknown'
    assert memory.retrieve('personal') == []
    store.close()


def test_vault_writer_must_map_facts_to_note_paths():
    import pytest as _pytest
    from memory_ops import MemoryCoordinator
    class NoPath:
        def save(self, fact): pass
        def read(self, fact_id): return None
        def delete(self, fact, revision): pass
    with _pytest.raises(ValueError):
        MemoryCoordinator(object(), writer=NoPath())
