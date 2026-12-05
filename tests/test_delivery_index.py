import json
import threading
import time
from pathlib import Path
from unittest.mock import Mock

from backend import delivery, screenshots
from backend.delivery_index import DeliveryIndex


def rec(ts, method='static_inference', **extra):
    return {'session_id': 's1', 'ts': ts, 'method': method, **extra}


def test_history_is_incremental_and_latest_really_is_latest(tmp_path):
    path = tmp_path / '2026-09-11.jsonl'
    path.write_text('\n'.join(json.dumps(r) for r in [rec(1, agent='old'), rec(2, agent='new'), rec(3, 'probe_echo')])+'\n')
    index = DeliveryIndex(tmp_path)
    index.scan_file(path)
    assert index.get('s1')[0]['agent'] == 'new'
    assert len(index.get('s1')[1]) == 1
    offset = index.offsets[path.name][1]
    index.checkpoint()
    loaded = DeliveryIndex(tmp_path)
    loaded.load()
    assert loaded.offsets[path.name][1] == offset
    with path.open('a') as f:
        f.write('malformed\n'+json.dumps(rec(4, agent='latest'))+'\n')
    loaded.scan_file(path)
    assert loaded.get('s1')[0]['agent'] == 'latest'
    assert len(loaded.get('s1')[1]) == 1


def test_partial_line_is_retried(tmp_path):
    path = tmp_path / 'day.jsonl'
    line = json.dumps(rec(1))
    path.write_text(line[:20])
    index = DeliveryIndex(tmp_path)
    index.scan_file(path)
    assert index.get('s1')[0] == {}
    with path.open('a') as f:
        f.write(line[20:]+'\n')
    index.scan_file(path)
    assert index.get('s1')[0]['ts'] == 1


def test_live_record_wins_over_older_history_and_probe_replay_deduplicates(tmp_path):
    index = DeliveryIndex(tmp_path)
    index.add(rec(10, agent='live'))
    index.add(rec(1, agent='old'))
    probe = rec(2, 'probe_echo')
    index.add(probe)
    index.add(probe)
    assert index.get('s1')[0]['agent'] == 'live'
    assert len(index.get('s1')[1]) == 1


def test_request_does_not_read_any_archive(tmp_path, monkeypatch):
    index = DeliveryIndex(tmp_path)
    index.add(rec(1, agent='live'))
    monkeypatch.setattr(delivery, '_index', index)
    monkeypatch.setattr(delivery, '_delivery_dir', tmp_path)
    monkeypatch.setattr(Path, 'read_text', Mock(side_effect=AssertionError('Archive read on HTTP path')))
    assert delivery.get_session_delivery('s1')['agent'] == 'live'
    assert delivery.get_session_delivery('unknown')['history_loading']


def test_unchanged_polls_do_not_grow_log(tmp_path, monkeypatch):
    from backend.cache import LruCache
    monkeypatch.setattr(delivery, '_static_cache', LruCache(512))
    monkeypatch.setattr(delivery, '_delivery_dir', tmp_path)
    monkeypatch.setattr(delivery, '_index', DeliveryIndex(tmp_path))
    inference = {'expected': [], 'notes': ['same']}
    monkeypatch.setattr(delivery, '_steering_files_for_agent', lambda *a: inference)
    for i in range(10):
        # Advance beyond the inference TTL on each call: even recomputation
        # must not append unchanged static observations.
        monkeypatch.setattr(delivery.time, 'monotonic', lambda: i * 31)
        delivery.record_session_delivery('s1', 'agent', '/workspace')
    assert len(next(tmp_path.glob('*.jsonl')).read_text().splitlines()) == 1
    inference['notes'] = ['changed']
    monkeypatch.setattr(delivery.time, 'monotonic', lambda: 1000)
    delivery.record_session_delivery('s1', 'agent', '/workspace')
    assert len(next(tmp_path.glob('*.jsonl')).read_text().splitlines()) == 2


class _Passes:
    """Stands in for DeliveryIndex.stop: lets run() make `n` passes, no sleeping."""

    def __init__(self, n):
        self.left = n

    def is_set(self):
        return self.left <= 0

    def wait(self, _seconds):
        self.left -= 1
        return self.left <= 0

    def set(self):
        self.left = 0


def test_idle_passes_do_not_rewrite_the_index(tmp_path, monkeypatch):
    path = tmp_path / '2026-12-04.jsonl'
    path.write_text(json.dumps(rec(1, agent='a')) + '\n')
    index = DeliveryIndex(tmp_path)
    writes = []
    real = DeliveryIndex.checkpoint

    def counting(self, force=False):
        wrote = real(self, force)
        if wrote:
            writes.append(1)
        return wrote

    monkeypatch.setattr(DeliveryIndex, 'checkpoint', counting)
    index.stop = _Passes(20)
    index.run()
    # One write for the first import; nineteen idle passes write nothing.
    assert len(writes) == 1
    assert index.ready
    assert DeliveryIndex(tmp_path).cache.exists()


def test_checkpoint_writes_only_after_a_change(tmp_path):
    path = tmp_path / 'day.jsonl'
    path.write_text(json.dumps(rec(1)) + '\n')
    index = DeliveryIndex(tmp_path)
    assert index.checkpoint() is False  # nothing indexed yet
    index.scan_file(path)
    assert index.dirty
    assert index.checkpoint() is True
    mtime = index.cache.stat().st_mtime_ns
    assert index.checkpoint() is False
    index.scan_file(path)  # nothing new on disk: offsets do not move
    assert index.checkpoint() is False
    assert index.cache.stat().st_mtime_ns == mtime

    # Offsets moving is a change even when the record changes nothing.
    with path.open('a') as f:
        f.write(json.dumps(rec(1)) + '\n')
    index.scan_file(path)
    assert index.checkpoint() is True


def test_add_marks_dirty_only_for_new_information(tmp_path):
    index = DeliveryIndex(tmp_path)
    index.add(rec(5, agent='live'))
    assert index.checkpoint() is True
    index.add(rec(5, agent='live'))          # same record again
    index.add(rec(1, agent='older'))         # older than what is held
    assert index.checkpoint() is False
    probe = rec(6, 'probe_echo')
    index.add(probe)
    assert index.checkpoint() is True
    index.add(dict(probe))                   # replayed probe deduplicates
    assert index.checkpoint() is False
    index.add(rec(7, agent='newer'))
    assert index.checkpoint() is True


def test_loaded_index_is_clean_and_keeps_records_with_offsets(tmp_path):
    path = tmp_path / 'day.jsonl'
    path.write_text(json.dumps(rec(1, agent='a')) + '\n')
    index = DeliveryIndex(tmp_path)
    index.scan_file(path)
    index.checkpoint()
    loaded = DeliveryIndex(tmp_path)
    loaded.load()
    assert not loaded.dirty
    assert loaded.checkpoint() is False
    saved = json.loads(loaded.cache.read_text())
    assert set(saved) == {'version', 'records', 'offsets', 'complete'}
    assert saved['offsets'][path.name][1] == path.stat().st_size


def test_failed_write_stays_dirty(tmp_path, monkeypatch):
    index = DeliveryIndex(tmp_path)
    index.add(rec(1))
    monkeypatch.setattr(Path, 'write_text', Mock(side_effect=OSError('disk full')))
    try:
        index.checkpoint()
    except OSError:
        pass
    else:
        raise AssertionError('write error must surface')
    assert index.dirty
    monkeypatch.undo()
    assert index.checkpoint() is True


def test_record_added_during_write_is_not_lost(tmp_path, monkeypatch):
    index = DeliveryIndex(tmp_path)
    index.add(rec(1, agent='first'))
    real = Path.write_text

    def slow_write(self, body, *a, **k):
        # Another thread records while this checkpoint is writing.
        index.add(rec(2, agent='second'))
        return real(self, body, *a, **k)

    monkeypatch.setattr(Path, 'write_text', slow_write)
    assert index.checkpoint() is True
    monkeypatch.undo()
    assert index.dirty
    assert index.checkpoint() is True
    assert json.loads(index.cache.read_text())['records']['s1']['static']['agent'] == 'second'


def test_empty_workspace_does_not_scan_current_directory():
    assert delivery._collect_always_files(None) == []


def test_screenshot_polls_do_not_wait_for_or_multiply_scans(monkeypatch):
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    monkeypatch.setattr(screenshots, '_files_cache', {'folder': '/shots', 'at': 0, 'items': []})
    monkeypatch.setattr(screenshots, '_files_scanning', False)
    monkeypatch.setattr(screenshots, 'configured_path', lambda: '/shots')
    def slow(_):
        entered.set()
        assert release.wait(3)
        finished.set()
        return [{'at': time.time(), 'name': 'new.png'}]
    scan = Mock(side_effect=slow)
    monkeypatch.setattr(screenshots, '_scan_recent_files', scan)
    try:
        assert screenshots.recent_files() == []
        assert entered.wait(1)
        for _ in range(50):
            assert screenshots.recent_files() == []
        assert scan.call_count == 1
    finally:
        release.set()
        assert finished.wait(2)
        # Wait for the short cache publication before patches are restored.
        for _ in range(100):
            with screenshots._files_lock:
                if not screenshots._files_scanning:
                    break
            time.sleep(.001)
    assert screenshots.recent_files()[0]['name'] == 'new.png'
