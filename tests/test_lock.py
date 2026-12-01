"""Tests for the shared Windows lock protocol (contender queue and protected user holds)."""

import os
import subprocess
import sys
import time
from unittest.mock import patch

import pytest

from vitakit.downgrade import lock

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows-only lock protocol')


@pytest.fixture
def lock_env(make_port, monkeypatch):
    root = make_port()
    folder = root / 'work'
    folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(lock, 'WORK', folder, raising=False)
    monkeypatch.setattr(lock, 'SHARED_DEVICE_LOCK', folder / 'vita-device.lock')
    monkeypatch.setattr(lock, 'POLL_SECONDS', 0.02)
    return root, folder


def test_protected_device_holder(lock_env):
    with patch.object(lock, 'process_start', return_value=None):
        for holder in ('user: on the console', 'uSeR: testing', 'console: waiting for USER'):
            lock.path('vita-device').write_text(f'{holder} 12:00\npid 1234 1\n', encoding='utf-8')
            assert not lock.stale('vita-device')
            lock.clear_stale('vita-device')
            assert lock.take('vita-device', 'agent', 0) == lock.NOT_TAKEN
            assert lock.release('vita-device', 'agent') == 1
            assert lock.path('vita-device').exists()
        # The user can still explicitly release their own dead hold.
        lock.path('vita-device').write_text('user: on the console 12:00\npid 1234 1\n', encoding='utf-8')
        assert lock.release('vita-device', 'user') == 0
        assert not lock.path('vita-device').exists()


def test_inherited_lock_name_cannot_override_a_protected_holder(lock_env, monkeypatch):
    device = lock.path('vita-device')
    monkeypatch.setenv('EXAMPLE_LOCKS', 'vita-device')
    monkeypatch.setenv('EXAMPLE_DEVICE_LOCK_PID', '42 2')
    device.write_text('user: manual hold 12:00\n', encoding='utf-8')
    assert not lock.ours('vita-device')
    device.write_text('user: another session 12:00\npid 41 1\n', encoding='utf-8')
    assert not lock.ours('vita-device')
    device.write_text('user: this session 12:00\npid 42 2\n', encoding='utf-8')
    with patch.object(lock, 'process_start', return_value=2):
        assert lock.ours('vita-device')


def test_uncertain_pid_is_kept_and_dead_pid_is_replaced(lock_env):
    target = lock.path('pc-build')
    target.write_text('previous: legacy run 12:00\npid 1234 1\n', encoding='utf-8')
    with patch.object(lock, 'process_start', side_effect=PermissionError):
        assert lock.take('pc-build', 'next', 0) == lock.NOT_TAKEN
    with patch.object(lock, 'process_start', return_value=lock.UNKNOWN):
        assert lock.take('pc-build', 'next', 0) == lock.NOT_TAKEN
    with patch.object(lock, 'process_start', return_value=None):
        assert lock.take('pc-build', 'next', 0) == 0
    assert lock.holder_of('pc-build').startswith('next ')
    assert lock.release('pc-build', 'next') == 0


def test_release_only_the_expected_file(lock_env):
    target = lock.path('pc-build')
    target.write_text(f'agent: live run 12:00\npid {os.getpid()} {lock.process_start(os.getpid())}\n', encoding='utf-8')
    with patch.object(lock.os, 'getpid', return_value=1234):
        assert lock.release('pc-build', 'agent') == 1
    assert lock.release('pc-build', 'agent') == 0
    target.write_text('agent: legacy manual hold 12:00\n', encoding='utf-8')
    assert lock.release('pc-build', 'agent') == 0


def test_release_uses_the_whole_lock_file(lock_env):
    holder = 'agent: ' + 5000 * 'x'
    assert lock.take('pc-build', holder, 0, process=True) == 0
    assert lock.process_of('pc-build')[0] == os.getpid()
    assert lock.release('pc-build', holder) == 0


def test_reader_and_pc_build_share_the_domain(lock_env):
    assert lock.take('vita-build', 'reader', 0, reader=True) == 0
    assert lock.take('pc-build', 'publisher', 0) == 0
    assert lock.take('vita-build', 'writer', 0) == lock.NOT_TAKEN
    assert lock.release('vita-build', 'reader') == 0
    assert lock.release('pc-build', 'publisher') == 0


def test_run_supervises_command_and_releases(lock_env):
    root, folder = lock_env
    script = (
        'import sys; from pathlib import Path; from vitakit.downgrade import lock; '
        'lock.WORK = Path(sys.argv[1]); '
        'sys.exit(lock.run("pc-build", "test wrapper", 0, [sys.executable, "-c", '
        '\'import os; assert os.environ.get("EXAMPLE_LOCK") == "pc-build"; raise SystemExit(9)\']))'
    )
    env = {**os.environ, 'VITAKIT_PORT_ROOT': str(root)}
    result = subprocess.run([sys.executable, '-c', script, str(folder)], env=env, timeout=15, check=False)
    assert result.returncode == 9
    assert not lock.path('pc-build').exists()


def test_waiter_precedes_new_taker_in_other_process(lock_env):
    root, folder = lock_env
    assert lock.take('pc-build', 'initial', 0) == 0
    # Force the registered waiter to remain between polls when we release the initial holder.
    script = (
        'import sys; from pathlib import Path; from vitakit.downgrade import lock; '
        'lock.WORK = Path(sys.argv[1]); lock.POLL_SECONDS = 0.5; '
        'sys.exit(lock.take("vita-build", "earlier", 10))'
    )
    env = {**os.environ, 'VITAKIT_PORT_ROOT': str(root)}
    with subprocess.Popen([sys.executable, '-c', script, str(folder)], env=env) as waiter:
        try:
            queue = folder / 'vita-build.lock.queue'
            deadline = time.monotonic() + 5
            while not list(queue.glob('*.wait')) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert list(queue.glob('*.wait'))
            assert lock.release('pc-build', 'initial') == 0
            assert lock.take('pc-build', 'late', 0) == lock.NOT_TAKEN
            assert waiter.wait(timeout=5) == 0
            assert lock.holder_of('vita-build').startswith('earlier ')
        finally:
            if waiter.poll() is None:
                waiter.kill()


def test_device_lock_contender_queue_and_waiters(lock_env):
    root, folder = lock_env
    device = folder / 'vita-device.lock'
    assert lock.take('vita-device', 'initial: run 1', 0) == 0
    script = (
        'import sys; from pathlib import Path; from vitakit.downgrade import lock; '
        'lock.SHARED_DEVICE_LOCK = Path(sys.argv[1]); lock.POLL_SECONDS = 0.4; '
        'sys.exit(lock.take("vita-device", "queued: run 2", 10))'
    )
    env = {**os.environ, 'VITAKIT_PORT_ROOT': str(root)}
    with subprocess.Popen([sys.executable, '-c', script, str(device)], env=env) as waiter:
        try:
            queue = folder / 'vita-device.lock.queue'
            deadline = time.monotonic() + 5
            while not list(queue.glob('*.wait')) and time.monotonic() < deadline:
                time.sleep(0.01)
            tickets = lock.waiters('vita-device')
            assert len(tickets) == 1
            assert tickets[0].endswith('-0-vita-device.wait')
            assert lock.release('vita-device', 'initial') == 0
            # Late contender must yield to the queued waiter even though the lock file is briefly free.
            assert lock.take('vita-device', 'jumper: rude', 0) == lock.NOT_TAKEN
            assert waiter.wait(timeout=5) == 0
            assert lock.holder_of('vita-device').startswith('queued: run 2 ')
            assert lock.waiters('vita-device') == []
        finally:
            if waiter.poll() is None:
                waiter.kill()


def test_stale_wait_ticket_does_not_block(lock_env):
    _, folder = lock_env
    queue = folder / 'vita-device.lock.queue'
    queue.mkdir(parents=True, exist_ok=True)
    stale_ticket = queue / '00000000000000000001-999999-1-0-vita-device.wait'
    stale_ticket.touch()
    with patch.object(lock, 'process_start', return_value=lock.GONE):
        assert lock.waiters('vita-device') == []
        assert lock.take('vita-device', 'agent: next', 0) == 0
    assert not stale_ticket.exists()
    assert lock.release('vita-device', 'agent') == 0
