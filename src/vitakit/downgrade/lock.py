"""Take, release or hold a lock in work/ atomically, so jobs that run at the same time (builds, console runs)
don't collide.

    uv run -m vitakit.downgrade.lock take <name> "<holder: purpose>" [--wait SECONDS]
    uv run -m vitakit.downgrade.lock release <name> "<holder>"                         # removes it only if you hold it
    uv run -m vitakit.downgrade.lock run <name> "<holder: purpose>" [--wait SECONDS] -- <command...>
    uv run -m vitakit.downgrade.lock wait <name> [--wait SECONDS]   # exit 0 once it is free (not taken)
    uv run -m vitakit.downgrade.lock status

<name> is vita-device, vita-build or pc-build. --wait is how long take, run and wait wait for the lock;
the default, 0, fails at once and says who holds it and since when. All three exit 75 when the lock
stayed held. Taking publishes a complete lock file without replacing an existing one. Conflicting takers
queue in arrival order (<lock>.queue/*.wait). Release checks that the file still names you before removing it.

Only one pipeline.py runs at a time, whatever the platform: a build lock (vita-build, pc-build)
counts as taken only while the other one is free; if the other appears right after, ours is
released again and the wait goes on. vita.py's sync, install and seed (and run, before it quits the
game) hold vita-build too while they read the PS Vita build, so no build rewrites the files they
upload. They hold it as a reader (a "reader" line in the lock file): a reader and pc-build don't wait
for each other, since a PC build never writes the PS Vita build; a vita-build taker (a build or
quickcode) waits for the reader as for any holder, and wait vita-build too. So a job that writes the
PS Vita build (pipeline.py build, package) runs under vita-build, never
pc-build: pipeline.py stops otherwise. "Reader" is only about pc-build: two readers still exclude
each other, as two holders of one lock do (a seed during a 30-minute install waits, then stops).

`run` takes the lock, runs the command and releases the lock however the command ends; it exits
with the command's code, 130 after Ctrl+C, or 75 if the lock was not taken in time. Ctrl+C reaches
the command too, and run waits for it to end its own way (vita.py finishes the file it is sending:
an FTP transfer cut off mid-way hangs the console's FTP server); Ctrl+Break ends both at once. The
command and everything it starts run in a Windows job that ends with lock.py: if lock.py is killed
(a shell or an agent's tool stopping it), the Unity editor it started doesn't go on building
unsupervised, and the lock, which names lock.py's process, counts as free once that process is gone
(take removes it). The command sees <PREFIX>_LOCKS (port.toml's env_prefix),
the names of all the runs it is in, which pipeline.py and vita.py check (held_here, ours: a sync inside
`lock.py run vita-build` is the build's own), and <PREFIX>_LOCK=<name>, the innermost run's, which build.py
checks. A stage that writes the PS Vita build runs under vita-build (pipeline.check_lock). For example, a project and
a build of it:

    uv run -m vitakit.downgrade.lock run vita-build "user: rebuild" --wait 3600 -- \\
        bash -c "uv run tools/downgrade/pipeline.py project && uv run tools/downgrade/pipeline.py build"

The time spent waiting counts against whatever limits the caller's own run time.

A person at the console holds vita-device under a holder matching "user\\b" (any case) or containing "USER";
jobs use their own names, wait for a person as for any holder, and never clear a user hold as stale even if its
process has ended.
"""

import argparse
import ctypes
import math
import msvcrt
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from vitakit import home, port
from vitakit.downgrade import winapi

LOCKS = ('vita-device', 'vita-build', 'pc-build')
BUILD_LOCKS = ('vita-build', 'pc-build')
NOT_TAKEN = 75  # exit code of take, run and wait when the lock stayed held (EX_TEMPFAIL)
INTERRUPTED = 130  # exit code of `run` after Ctrl+C
POLL_SECONDS = 5


# The PS Vita is one console shared by every port on this PC: their vita-device locks are this one file,
# in the shared kit home outside every project, so a run of one port's vita.py waits for, and never quits,
# another port's. The build locks stay each project's own.
# VITA_DEVICE_LOCK overrides the path (the same for every port).
SHARED_DEVICE_LOCK = Path(os.environ.get('VITA_DEVICE_LOCK') or home.tool('vita-device.lock'))


def variable(suffix):
    """The port's variable for the locks: <PREFIX>_LOCKS (the runs this process is in), <PREFIX>_LOCK (the innermost),
    <PREFIX>_HOLDER (a holder that took a lock with take)."""
    return port.current().env_name(suffix)


def __getattr__(name):
    if name == 'WORK':  # the folder the build locks are in (the port's work/), as the ports' lock.py had it
        return port.current().work
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def work_dir():
    return globals()['WORK'] if 'WORK' in globals() else port.current().work


def path(name):
    if name not in LOCKS:
        sys.exit(f'unknown lock {name!r}; one of {", ".join(LOCKS)}')
    if name == 'vita-device':
        return SHARED_DEVICE_LOCK
    return work_dir() / f'{name}.lock'


def text_of(name):
    """The lock file's text, or None when it is free. UTF-8, as take writes it (the locale's code page
    before 21 Oct: a holder with a non-ASCII name never matched in release). PermissionError: a lock
    file being deleted (clear_stale) can't be opened for that moment."""
    try:
        return path(name).read_text(encoding='utf-8', errors='replace')
    except (FileNotFoundError, PermissionError):
        return None


def first_line(text):
    lines = (text or '').strip().splitlines()
    return lines[0] if lines else None


def holder_of(name):
    """The lock's first line ("<holder: purpose> HH:MM"), or None when it is free."""
    return first_line(text_of(name))


def pid_line(text):
    found = re.search(r'^pid (\d+) (\d+)$', text or '', re.MULTILINE)
    return (int(found[1]), int(found[2])) if found else None


def process_of(name):
    """(pid, start time) of the lock.py process holding the lock with run (its second line), or None."""
    return pid_line(text_of(name))


GONE, UNKNOWN = 'gone', 'unknown'  # process_start's answers besides a start time


def process_start(pid):
    """A running process's start time (a Windows FILETIME); GONE when no process has that pid (or it has exited);
    UNKNOWN when Windows doesn't say (access denied, a failed query): a live process can't be told from a dead one
    then. Before (Nov 2026) every failure was None, which stale_text took for an ended owner, so a lock whose owner
    this account couldn't query was removed under a live job."""
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.GetProcessTimes.argtypes = [ctypes.c_void_p, *[ctypes.c_void_p] * 4]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # ERROR_INVALID_PARAMETER: no process has that pid. Anything else (ERROR_ACCESS_DENIED above all) is a
        # process that exists, or may.
        return GONE if ctypes.get_last_error() == 87 else UNKNOWN
    try:
        code, times = ctypes.c_ulong(), [ctypes.c_ulonglong() for _ in range(4)]
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return UNKNOWN
        if code.value != 259:  # not STILL_ACTIVE: it has exited (a handle elsewhere keeps its pid)
            return GONE
        if not kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return UNKNOWN
        return times[0].value
    finally:
        kernel32.CloseHandle(handle)


def stale_text(text):
    """Whether a lock's text names a run whose lock.py process has ended (killed before it could release the
    lock): no process has its pid, or the process with it started at another time (the pid was reused). Its
    command ended with it (run's job). A process Windows won't describe (UNKNOWN or OSError) keeps the lock: an
    inconclusive answer is never a reason to remove it."""
    holder = pid_line(text)
    if holder is None:
        return False
    try:
        start = process_start(holder[0])
    except OSError:
        return False
    return start in (GONE, None) or (start != UNKNOWN and start != holder[1])


def user_holder(text):
    """Whether a lock's text names a person at the console ("user\\b" at the start, any case, or "USER" anywhere)."""
    holder = first_line(text) or ''
    return re.match(r'user\b', holder, re.I) is not None or 'USER' in holder


def may_clear(name, text):
    """Whether a lock may be removed as stale: a protected user hold on vita-device is never auto-cleared."""
    return (name != 'vita-device' or not user_holder(text)) and stale_text(text)


def stale(name):
    return may_clear(name, text_of(name))


GENERIC_READ, DELETE = 0x80000000, 0x00010000
SHARE_ALL = 0x7  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
SHARE_READ_DELETE = 0x5
OPEN_EXISTING = 3
FILE_DISPOSITION_INFO = 4  # FileDispositionInfo
INVALID_HANDLE = ctypes.c_void_p(-1).value


def clear_stale(name):
    """Remove the lock if it is stale (and not a protected user hold on vita-device). Only the file that was judged
    stale goes (delete_judged). Before (21 Oct) it was read, then unlinked by name: two waiters could both find the
    same stale lock, the first remove it and take the lock, and the second then remove that new lock and take it too."""
    text, outcome = delete_judged(name, lambda text: may_clear(name, text))
    if outcome == DELETED:
        print(f'{name}: removed the lock of {first_line(text)}, whose lock.py process has ended', flush=True)


FREE, KEPT, DELETED, BUSY = 'free', 'kept', 'deleted', 'busy'  # delete_judged's outcomes


class FILE_STANDARD_INFO(ctypes.Structure):
    _fields_ = [
        ('AllocationSize', ctypes.c_longlong),
        ('EndOfFile', ctypes.c_longlong),
        ('NumberOfLinks', ctypes.c_uint32),
        ('DeletePending', ctypes.c_ubyte),
        ('Directory', ctypes.c_ubyte),
    ]


FILE_STANDARD_INFO_CLASS = 1  # FileStandardInfo


def delete_judged(name, judge, attempts=1, pause=0.05):
    """(text, outcome): the lock file is opened, read and judged (judge(text)) through one handle, and if
    the judge says so deleted through a second one ReOpenFile makes from it: the same file, whatever the
    name has become meanwhile, so a lock taken by another job after the read is never the one deleted. The
    first handle shares everything, so a reader (holder_of) never fails on it; the second exists only for
    a file to delete, and is refused while another job reads the file without delete sharing (BUSY).
    FREE when there is no lock file (or it is being deleted), KEPT when the judge said no.

    attempts: how many times to try again after BUSY, every pause seconds, on the same handle. Before
    (Nov 2026) release reopened the lock by name for each try and judged it by its owner's name only: if
    the lock was released meanwhile (a second release of the same holder) and taken again under that
    name, the retry deleted the new lock. Through the one handle a retry can only ever delete the file
    judged first; once that file is gone (deleted by another job) the outcome is FREE."""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = ctypes.c_void_p
    uint, pointer = ctypes.c_uint32, ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [ctypes.c_wchar_p, uint, uint, pointer, uint, uint, pointer]
    kernel32.ReOpenFile.restype = pointer
    kernel32.ReOpenFile.argtypes = [pointer, uint, uint, uint]
    kernel32.ReadFile.argtypes = [pointer, pointer, uint, pointer, pointer]
    kernel32.SetFileInformationByHandle.argtypes = [pointer, ctypes.c_int, pointer, uint]
    kernel32.GetFileInformationByHandleEx.argtypes = [pointer, ctypes.c_int, pointer, uint]
    kernel32.SetFilePointerEx.argtypes = [pointer, ctypes.c_longlong, pointer, uint]
    kernel32.CloseHandle.argtypes = [pointer]
    handle = kernel32.CreateFileW(str(path(name)), GENERIC_READ, SHARE_ALL, None, OPEN_EXISTING, 0, None)
    if handle in (None, INVALID_HANDLE):
        return None, FREE  # free, or being deleted

    def gone():
        info = FILE_STANDARD_INFO()
        ok = kernel32.GetFileInformationByHandleEx(
            handle, FILE_STANDARD_INFO_CLASS, ctypes.byref(info), ctypes.sizeof(info)
        )
        return bool(ok) and (info.DeletePending or info.NumberOfLinks == 0)

    try:
        text = None
        for attempt in range(attempts):
            if attempt:
                time.sleep(pause)
            if gone():
                return text, FREE  # another job deleted this very file meanwhile
            if text is None:
                buffer, size = ctypes.create_string_buffer(4096), ctypes.c_ulong()
                kernel32.SetFilePointerEx(handle, 0, None, 0)
                parts = []
                while True:
                    if not kernel32.ReadFile(handle, buffer, len(buffer), ctypes.byref(size), None):
                        parts = None
                        break
                    if not size.value:
                        break
                    parts.append(buffer.raw[: size.value])
                if parts is None:
                    continue
                text = b''.join(parts).decode('utf-8', errors='replace').replace('\r\n', '\n')  # as read_text
                if not judge(text):
                    return text, KEPT
            deleting = kernel32.ReOpenFile(handle, GENERIC_READ | DELETE, SHARE_READ_DELETE, 0)
            if deleting in (None, INVALID_HANDLE):
                continue
            try:
                delete = ctypes.c_ubyte(1)  # FILE_DISPOSITION_INFO.DeleteFile: the file goes when the handles close
                if kernel32.SetFileInformationByHandle(deleting, FILE_DISPOSITION_INFO, ctypes.byref(delete), 1):
                    return text, DELETED
            finally:
                kernel32.CloseHandle(deleting)
        return text, BUSY
    finally:
        kernel32.CloseHandle(handle)


def remove(lock):
    """Delete our own lock file. Windows refuses while another job reads it (holder_of, for a moment):
    try again for a second or two."""
    for attempt in range(40):
        try:
            lock.unlink(missing_ok=True)
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.05)
        else:
            return


def other_build_locks(name):
    """The locks that must be free for name to count as taken: the other build lock of a build lock."""
    return [other for other in BUILD_LOCKS if other != name] if name in BUILD_LOCKS else []


READER = 'reader'  # the lock file's line of a reader's lock (take's reader)


def building(name):
    """Whether name is held by anything but a reader: the other build lock as take and wait see it. A
    file just created and not written yet, or being deleted, counts as held (the next poll looks again)."""
    return path(name).exists() and not re.search(rf'^{READER}$', text_of(name) or '', re.MULTILINE)


def holding(name):
    """Who holds the lock, since when and for how long ("<holder: purpose> HH:MM (N min)"), or "free"."""
    text = holder_of(name)
    try:
        minutes = f' ({(time.time() - path(name).stat().st_mtime) / 60:.0f} min)'
    except FileNotFoundError:
        minutes = ''
    return f'{text}{minutes}' if text else 'free'


def held_by(name):
    return f'{name} held by: {holding(name)}'


def queue_path(name):
    """The contender queue directory for `name` (`<lock>.queue`; build locks share vita-build's queue)."""
    domain = path('vita-build') if name in BUILD_LOCKS else path(name)
    return domain.with_suffix(domain.suffix + '.queue')


def waiters(name):
    """Live wait ticket names in `name`'s queue, in arrival order (stale tickets ignored)."""
    queue = queue_path(name)
    if not queue.exists():
        return []
    live = []
    for entry in sorted(queue.glob('*.wait')):
        parts = entry.stem.split('-', 4)
        if len(parts) != 5 or parts[4] != name:
            continue
        if not stale_text(f'pid {parts[1]} {parts[2]}'):
            live.append(entry.name)
    return live


@contextmanager
def admission(name, wait, reader, end):
    """Register once in `<lock>.queue/*.wait`, so a later conflicting taker cannot jump ahead between polls."""
    queue = queue_path(name)
    queue.mkdir(parents=True, exist_ok=True)
    ticket = None
    try:
        while ticket is None:
            # Serialize registration and checking. Windows releases this byte lock on process exit.
            with (queue / 'admission').open('a+b') as gate:
                gate.seek(0)
                try:
                    msvcrt.locking(gate.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as error:
                    if error.errno not in (13, 36):
                        raise
                else:
                    try:
                        stamp = time.monotonic_ns()
                        if wait > 0:
                            start = process_start(os.getpid())
                            ticket = queue / f'{stamp:020d}-{os.getpid()}-{start}-{int(reader)}-{name}.wait'
                            ticket.touch(exist_ok=False)
                        else:
                            stamp = None
                            ticket = False
                        earlier = queued_ahead(queue, stamp, name, reader)
                    finally:
                        gate.seek(0)
                        msvcrt.locking(gate.fileno(), msvcrt.LK_UNLCK, 1)
                    break
            if time.monotonic() >= end:
                yield False, queue, True
                return
            time.sleep(min(0.05, max(0, end - time.monotonic())))
        yield ticket, queue, earlier
    finally:
        if ticket:
            ticket.unlink(missing_ok=True)


def queued_ahead(queue, stamp, name, reader):
    """Whether an earlier live conflicting ticket is ahead of `stamp` in `queue` (stale tickets are removed)."""
    for entry in sorted(queue.glob('*.wait')):
        parts = entry.stem.split('-', 4)
        if len(parts) != 5:
            continue
        when, pid, start, reading, other = parts
        if stamp is not None and int(when) >= stamp:
            break
        if other != name and (reader or reading == '1'):
            continue
        if stale_text(f'pid {pid} {start}'):
            entry.unlink(missing_ok=True)
        elif entry.exists():
            return True
    return False


def publish(lock, text):
    """Publish complete contents at once. On Windows rename fails if the destination exists."""
    with tempfile.NamedTemporaryFile(dir=lock.parent, delete=False) as file:
        file.write(text.encode('utf-8'))
    pending = Path(file.name)
    try:
        pending.rename(lock)
    finally:
        pending.unlink(missing_ok=True)


def take(name, holder, wait, process=False, reader=False):
    """process: name this process in the lock (run), so a lock it can no longer release counts as free.
    reader: a job that only reads what the build lock guards (vita.py's sync of the PS Vita build): it
    doesn't wait for the other build lock, and the other doesn't wait for it (building)."""
    lock = path(name)
    # A fresh clone has no work/ yet (build.py takes vita-build before setup makes it), and the shared
    # vita-device lock's folder may not exist either.
    lock.parent.mkdir(parents=True, exist_ok=True)
    others = [] if reader else other_build_locks(name)
    if not math.isfinite(wait) or wait < 0:
        sys.exit('--wait must be a finite, non-negative number')
    if not owner(holder) or len(holder.splitlines()) != 1 or not holder.isprintable():
        sys.exit('holder must be one printable line with a name')
    end = time.monotonic() + wait
    own = f'pid {os.getpid()} {process_start(os.getpid())}\n' if process else ''
    own += f'{READER}\n' if reader else ''
    waiting = False
    with admission(name, wait, reader, end) as (ticket, queue, queued):
        while True:
            if not queued:
                for other in [name, *others]:
                    clear_stale(other)
                busy = next((other for other in others if building(other)), None)
                if busy is None:
                    try:
                        publish(lock, f'{holder} {time.strftime("%H:%M")}\n{own}')
                    except (FileExistsError, PermissionError):  # old lock exists or is being deleted
                        busy = name
                    else:
                        busy = next((other for other in others if building(other)), None)
                        if busy is None:
                            return 0
                        remove(lock)  # the other build lock was taken in between: one pipeline at a time
            message = 'earlier waiter' if queued else held_by(busy)
            remaining = end - time.monotonic()
            if remaining <= 0:
                print(f'{name}: {message}', flush=True)
                return NOT_TAKEN
            if not waiting:
                waiting = True
                print(f'{message}; waiting up to {wait:.0f} s for {name}', flush=True)
            time.sleep(min(POLL_SECONDS, remaining))
            if not ticket:
                return NOT_TAKEN
            queued = queued_ahead(queue, int(ticket.name.split('-', 1)[0]), name, reader)


def wait_free(name, wait):
    """Wait until name could be taken (it and, for a build lock, the other one free) without taking
    it: 0, or NOT_TAKEN after wait seconds. Another job may take it before the caller does. A reader
    holding the other build lock doesn't count (take's reader), one holding name does."""
    if not math.isfinite(wait) or wait < 0:
        sys.exit('--wait must be a finite, non-negative number')
    end = time.monotonic() + wait
    others = other_build_locks(name)
    waiting = False
    while True:
        for other in [name, *others]:
            clear_stale(other)
        busy = name if path(name).exists() else next((other for other in others if building(other)), None)
        if busy is None:
            return 0
        if time.monotonic() >= end:
            print(held_by(busy), flush=True)
            return NOT_TAKEN
        if not waiting:
            waiting = True
            print(f'{held_by(busy)}; waiting up to {wait:.0f} s', flush=True)
        time.sleep(max(0.0, min(POLL_SECONDS, end - time.monotonic())))


def owner(text):
    """The name before the purpose in a holder ("me: purpose") or a lock's text ("me: purpose 16:09")."""
    return re.sub(r' \d{1,2}:\d\d$', '', text.strip()).split(':')[0].strip()


PERSON = 'user'  # the holder name a person at the console uses ("user: <purpose>", any case)


def is_person(text):
    """Whether a holder or a lock's text names a person (PERSON), not a job."""
    return owner(text).lower() == PERSON


def release(name, holder):
    """Remove the lock if holder holds it (and for a process-bound lock, this process owns it, unless it is a dead
    protected user hold on vita-device). Checked and deleted through one handle (delete_judged): read, then unlinked
    by name, a release could delete the lock another job took in between (after a second release of the same holder,
    say)."""
    # The whole name must match: "a" must not release "ab: ..." (or "" anyone's lock).
    mine = owner(holder)

    def ours_to_release(text):
        held = first_line(text)
        process = pid_line(text)
        return (
            held is not None
            and bool(mine)
            and owner(held) == mine
            and (
                process is None
                or (process[0] == os.getpid() and process[1] == process_start(os.getpid()))
                or (name == 'vita-device' and user_holder(text) and stale_text(text))
            )
        )

    text, outcome = delete_judged(name, ours_to_release, attempts=40)
    if outcome in (FREE, DELETED):
        return 0
    if outcome == KEPT:
        if first_line(text) is None:
            return 0  # an empty file: nobody's yet (as when free)
        print(f'{name} is held by someone else: {first_line(text)}')
        return 1
    print(f'{name}: could not remove the lock; another job kept it open')
    return 1


def held_here():
    """The locks the runs this process is in hold: <PREFIX>_LOCKS, which each run extends (`lock.py run
    vita-build -- ... lock.py run vita-device -- vita.py sync` holds both)."""
    return [name for name in dict.fromkeys(os.environ.get(variable('LOCKS'), '').split(',')) if name]


def ours(name):
    """Whether this process may act as the lock's holder: a run it is in holds it (held_here, verified by
    <PREFIX>_DEVICE_LOCK_PID or ancestry when vita-device has a protected user hold), <PREFIX>_HOLDER names the holder
    of a manual lock taken with take, or the lock names a `run` whose lock.py process is an ancestor of this one
    (held_by_ancestor: another port's lock.py run, whose variables aren't ours)."""
    text = text_of(name)
    if name in held_here():
        if name == 'vita-device' and user_holder(text):
            receipt = pid_line('pid ' + os.environ.get(variable('DEVICE_LOCK_PID'), ''))
            if receipt is not None and receipt == pid_line(text) and not stale_text(text):
                return True
            return held_by_ancestor(name)
        return True
    mine = os.environ.get(variable('HOLDER'), '')
    held = first_line(text)
    if held and mine and pid_line(text) is None and owner(mine) == owner(held):
        return True
    return held_by_ancestor(name)


def held_by_ancestor(name):
    """Whether the lock names a run (its pid line) whose lock.py process is this process or one of its
    ancestors, started when the lock says: the session this process is part of holds the lock. Any port's
    lock.py run writes that line, so this is how a console tool checks ownership whichever port's lock.py
    took it (its holder's name, "port: ...", says nothing about who runs now)."""
    holder = process_of(name)
    if holder is None:
        return False
    pid, start = holder
    return any(p == pid and process_start(p) == start for p in ancestors())


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ('dwSize', ctypes.c_uint32),
        ('cntUsage', ctypes.c_uint32),
        ('th32ProcessID', ctypes.c_uint32),
        ('th32DefaultHeapID', ctypes.c_size_t),
        ('th32ModuleID', ctypes.c_uint32),
        ('cntThreads', ctypes.c_uint32),
        ('th32ParentProcessID', ctypes.c_uint32),
        ('pcPriClassBase', ctypes.c_long),
        ('dwFlags', ctypes.c_uint32),
        ('szExeFile', ctypes.c_wchar * 260),
    ]


def ancestors():
    """This process's pid and its ancestors' (parent first), as far as the chain holds: a parent that
    started after its child is a reused pid, not the parent, and ends it."""
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snapshot in (None, INVALID_HANDLE):
        return [os.getpid()]
    parents = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        more = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            more = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    chain, pid = [os.getpid()], os.getpid()
    while len(chain) < 64:
        parent = parents.get(pid)
        if not parent or parent in chain:
            break
        child_start, parent_start = process_start(pid), process_start(parent)
        if not isinstance(child_start, int) or not isinstance(parent_start, int) or parent_start > child_start:
            break
        chain.append(parent)
        pid = parent
    return chain


def require_ours(name, tool):
    """Stop with a message unless this process's session holds the lock (ours): for the console tools that
    must run inside `lock.py run vita-device` and act only while their own session holds it."""
    if not ours(name):
        sys.exit(
            f"{tool}: the {name} lock is not this session's (it holds: {holding(name)}). Run inside "
            f'`lock.py run {name} "<you>: <purpose>" --wait <s> -- ...`.'
        )


def run(name, holder, wait, command):
    if not command:
        sys.exit('run: no command after --')
    join_job_ending_with_this_process()
    if take(name, holder, wait, process=True) != 0:
        return NOT_TAKEN
    try:
        locks = ','.join(dict.fromkeys([*held_here(), name]))
        env = {**os.environ, variable('LOCK'): name, variable('LOCKS'): locks}
        if name == 'vita-device':
            env[variable('DEVICE_LOCK_PID')] = f'{os.getpid()} {process_start(os.getpid())}'
        return run_to_end(command, env)
    finally:
        release(name, holder)


def run_to_end(command, env):
    """Run the command and wait for it, also after Ctrl+C: the console sends Ctrl+C to the command as
    well, which ends it in its own time (subprocess.run would kill it a quarter of a second later, in
    the middle of a console transfer). The command's exit code, or INTERRUPTED after a Ctrl+C."""
    process = subprocess.Popen(command, env=env)
    interrupted = False
    while True:
        try:
            code = process.wait()
        except KeyboardInterrupt:
            interrupted = True
            print('lock.py: waiting for the command to end (Ctrl+Break stops both at once)', flush=True)
        else:
            return INTERRUPTED if interrupted else code


_job_handle = None


def join_job_ending_with_this_process():
    """Put this process in a Windows job that kills its processes when its last handle closes. The
    only handle is this process's, never closed, so whatever the command starts (the pipeline, the
    Unity editor it runs) ends when lock.py ends, however that happens: a killed lock.py would leave
    its Unity editor building."""
    global _job_handle
    if _job_handle is not None:
        return
    kernel32 = winapi.kernel32
    try:
        job = winapi.kill_on_close_job()
        winapi.check(kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()), 'AssignProcessToJobObject')
        _job_handle = job
    except OSError as error:
        print(f'lock.py: could not put the command in a job ({error}); it can outlive lock.py')


def main(argv):
    sys.stdout.reconfigure(errors='replace')  # a holder's name the console's code page lacks
    command = argv[argv.index('--') + 1 :] if '--' in argv else []
    argv = argv[: argv.index('--')] if '--' in argv else argv
    parser = argparse.ArgumentParser(
        prog='python -m vitakit.downgrade.lock',
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('action', choices=['take', 'release', 'run', 'wait', 'status'])
    parser.add_argument('name', nargs='?', choices=LOCKS)
    parser.add_argument('holder', nargs='?', help='"<name>: <purpose>"; release needs only the name')
    parser.add_argument(
        '--wait',
        dest='wait',
        type=float,
        default=0,
        metavar='SECONDS',
        help='take, run, wait: how long to wait for the lock (default 0: fail at once)',
    )
    args = parser.parse_args(argv)
    if args.action == 'status':
        for name in LOCKS:
            note = ' (stale: its lock.py has ended; the next take removes it)' if stale(name) else ''
            waiting = waiters(name)
            queued = f' ({len(waiting)} waiting)' if waiting else ''
            print(f'{name:12} {holding(name)}{note}{queued}')
        return 0
    if args.action == 'wait':
        if args.name is None:
            parser.error('wait needs a lock name')
        return wait_free(args.name, args.wait)
    if args.holder is None:
        parser.error(f'{args.action} needs a lock name and a holder')
    if args.action == 'take':
        return take(args.name, args.holder, args.wait)
    if args.action == 'release':
        return release(args.name, args.holder)
    return run(args.name, args.holder, args.wait, command)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
