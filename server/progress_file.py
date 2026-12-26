# The player's progress file: one JSON object that is never lost to a failed write.
#
# Copy this file unchanged beside any server that keeps its progress in one JSON file. It uses only
# the standard library and knows nothing about a game. For a progress file named state.json:
#
#   state.json                 the progress
#   state.backup.json          the same progress, written after each good save
#   state.previous.json        the progress when the server last started, for when both of these are damaged
#   state.lock                 empty; held open by the server that uses this progress
#   state.unsaved.json         a change that could not be put into state.json yet
#   state.damaged-<time>.json  a damaged state.json, kept when a good copy took its place
#   state.unsaved-<time>.json  a change that was not used, because state.json was newer
#   state.backup-<time>.json   a backup with other progress than the state.json that a start found
#
# A save writes a new file, flushes it to the disk and swaps it in. If that fails (another program
# holds the file, the disk is full), the change stays in memory, read() returns it, and it is tried
# again by the next write(), by flush_all() while the server runs, and by flush_all(last=True) at the end.
# It is never written over a file that another program changed in the meantime.
#
# Only a file that is missing or cannot be read as JSON is replaced. One that reads but looks wrong to the
# game's own checks stays: a changed card list can be the cause, and an older copy would drop progress.
# A missing state.json is restored too. To start over, call start_over(path) while no server runs.
#
# All calls must come from one thread, and only one server may use a progress file at a time: call
# hold(path) once when the server starts, before the first read.
#
# A server that can still answer "failed" to the game calls take_back(old state) when write() returns False.
import errno
import hashlib
import json
import os
import time

READ_TRIES = 5
READ_PAUSE = 0.05
WRITE_TRIES = 6
WRITE_PAUSE = 0.05

try:
    import msvcrt
except ImportError:
    msvcrt = None
    import fcntl

_files = {}
_locks = {}
_log = None
_waiting_lines = []


class StateUnreadable(Exception):
    """The progress file exists but could not be read, and no good backup could take its place.

    The text names the file only: players share it, and a folder can hold their name. The whole path is in .path."""
    def __init__(self, text, path=None):
        super().__init__(text)
        self.path = path


def log_to(log):
    """Send messages to this function. Earlier messages are kept until there is one."""
    global _log
    _log = log
    while log is not None and _waiting_lines:
        log(_waiting_lines.pop(0))


def _say(text):
    if _log is None:
        _waiting_lines.append(text)
        del _waiting_lines[:-20]
    else:
        try:
            _log(text)
        except (OSError, ValueError):
            pass                    # The log can be closed, or on the same full disk. The save goes on.


def progress(path):
    path = os.path.abspath(path)
    if path not in _files:
        _files[path] = ProgressFile(path)
    return _files[path]


def hold(path, wait=10):
    """Keep other servers away from this progress file until this process ends, however it ends.

    Raises StateUnreadable if that is not possible within this many seconds."""
    path = os.path.abspath(path)
    if path in _locks:
        return
    name = os.path.splitext(path)[0] + '.lock'
    end = time.monotonic() + wait
    while True:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            file = open(name, 'ab')
            file.seek(0)            # Windows locks from the current position.
            break
        except OSError as error:
            if time.monotonic() >= end:
                raise StateUnreadable(
                    f'The progress file {os.path.basename(path)} cannot be used safely: {os.path.basename(name)} '
                    f'beside it could not be opened ({_why(error)}). Close other programs that may be using '
                    'that folder, then start again.', path) from None
            time.sleep(.1)
    while True:
        try:
            if msvcrt:
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _locks[path] = file
            return
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN):     # not "somebody else has it"
                _say(f'progress: this drive has no file locks ({_why(error)}). The server goes on without one; '
                     'do not start a second one with the same progress')
                _locks[path] = file
                return
            if time.monotonic() >= end:
                file.close()
                raise StateUnreadable(f'The progress file {os.path.basename(path)} is still in use by another '
                                      'server. Close it, then start again.', path) from None
            time.sleep(.1)


def start_over(path):
    """Put the progress and every copy of it aside, so that the next start is a new one.

    Raises OSError if one cannot be moved. Then nothing has changed."""
    item = ProgressFile(os.path.abspath(path))
    stamp = time.strftime('%Y%m%d-%H%M%S', time.gmtime())
    # The newest progress must be found again if the computer stops halfway. So the older copies go before a good
    # file, but after a damaged one. A waiting change goes last, because it is newer than the file.
    order = [item.previous, item.backup, item.path, item.unsaved]
    try:
        with open(item.path, 'rb') as file:
            _parse(file.read())
    except (OSError, ValueError, RecursionError):
        order = [item.path, item.previous, item.backup, item.unsaved]
    moved = []
    try:
        for name in order:
            if os.path.exists(name):
                stem, suffix = os.path.splitext(name)
                target = f'{stem}.before-reset-{stamp}{suffix}'
                os.rename(name, target)
                moved.append((name, target))
    except OSError:
        for name, target in reversed(moved):
            os.rename(target, name)
        raise
    _files.pop(item.path, None)


def let_go():
    """The server is done with its progress files. Call it after flush_all(last=True)."""
    while _locks:
        _locks.popitem()[1].close()


def flush_all(wait=0, last=False):
    """Try again to write what is only in memory. True if nothing is left."""
    return all([item.flush(wait, last) for item in list(_files.values())])


def forget():
    """For tests: act like a newly started server."""
    _files.clear()
    let_go()
    _waiting_lines.clear()


def _parse(data):
    # An editor may add a byte order mark. That is not damage.
    state = json.loads(data.decode('utf-8-sig'))
    if not isinstance(state, dict):
        raise ValueError('it does not hold a progress record')
    return state


def _dump(state):
    return json.dumps(state, indent=1).encode('utf-8')


def _record(base, data):
    """What the unsaved file holds: the progress, and the digest of the good file it follows."""
    return b'{"base": "' + (base or '').encode('ascii') + b'", "state": ' + data + b'}'


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _in_use(error):
    return isinstance(error, PermissionError) or getattr(error, 'winerror', None) in (5, 32, 33)


def _why(error):
    """The reason without the folder: players share these messages, and a folder can hold a name."""
    return getattr(error, 'strerror', None) or str(error)


def _put(path, data, tries=1):
    """Swap a complete file in. The error, or None. The old file stays whole if this fails."""
    error = None
    for attempt in range(tries):
        if attempt:
            time.sleep(WRITE_PAUSE)
        temporary = path + '.part'
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(temporary, 'wb') as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
            return None
        except OSError as failure:
            error = failure
            _remove(temporary)
            if not _in_use(failure):
                break
    return error


class ProgressFile:
    def __init__(self, path):
        self.path, self.name = path, os.path.basename(path)
        stem, self.suffix = os.path.splitext(path)
        self.stem = stem
        self.backup = stem + '.backup' + self.suffix
        self.previous = stem + '.previous' + self.suffix
        self.unsaved = stem + '.unsaved' + self.suffix
        self.waiting = None         # the newest progress, while it is not in the file
        self.waiting_kept = False   # ... but is in the unsaved file
        self.backup_due = None      # progress that is in the file but not in the backup
        self.found = None           # what this start found in the file, until a backup with other progress is kept
        self.known = None           # the newest progress this server read or wrote
        self.locked = False         # the last read failed, although this server knows the progress
        self.side = None            # digest of the unsaved file, while there is one to remove
        self.disk = None            # what the file holds: a digest, or '' without a file
        self.base = None            # the good file that the newest progress follows; not the damaged one
        self.start_due = None       # the progress of this start, until it is in the previous file
        self.started = False
        self.end_told = False

    # ------------------------------------------------------------ reading
    def read(self, tries=READ_TRIES, pause=READ_PAUSE):
        """The newest progress; {} for a first run. Raises StateUnreadable."""
        if self.waiting is not None:
            return _parse(self.waiting)
        if self.locked:
            tries = 1               # The game must not wait for every read of a locked file.
        failure = damaged = None
        for attempt in range(tries):
            if attempt:
                time.sleep(pause)
            damaged = None
            try:
                with open(self.path, 'rb') as file:
                    data = file.read()
            except FileNotFoundError:
                if self.known is not None:
                    return _parse(self.known)   # it disappeared while the server runs; the next save writes it
                return self._recover(None, None)
            except OSError as error:
                failure = error
                continue
            try:
                state = _parse(data)
                break
            except (ValueError, RecursionError) as error:
                failure, damaged = error, data
        else:
            if damaged is None and self.known is not None:
                self.locked = True
                return _parse(self.known)       # locked for now, but this server knows what is in it
            if damaged is None:
                raise StateUnreadable(
                    f'The progress file {self.name} exists but cannot be read ({_why(failure)}). It was left '
                    'untouched. Close other programs that may be using it, then start again.', self.path)
            return self._recover(damaged, failure)
        self.disk = self.base = _digest(data)
        self.known, self.locked = data, False
        if not self.started:
            state = self._start(data, state)
        return state

    def _start(self, data, state):
        """The first good read: pick up what an earlier run could not finish."""
        found = self._read_unsaved()
        self.started = True
        self._remove_parts()
        self.start_due = data
        self.found = self.disk
        if found is not None:
            base, newer, _ = found
            if base == self.disk:
                _say('progress: the last change of the previous run was not in the progress file; it is now used')
                self.start_due = _dump(newer)
                self.write(newer)
                return newer
            # The file changed after that failed save, so the file is the newer one.
            self._set_aside(self.unsaved)
            self.side = None
        try:
            with open(self.backup, 'rb') as file:
                current = _digest(file.read()) == self.disk
        except OSError:
            current = False
        if current:
            self.found = None       # compared, nothing to keep
        else:                       # The last run ended before it wrote the backup.
            self._back_up(data)
        self._keep_start()
        return state

    def _keep_start(self):
        """Only after the progress itself is in the file: until then the older copy may still be needed."""
        if self.start_due is not None and _put(self.previous, self.start_due) is None:
            self.start_due = None

    def _remove_parts(self):
        for path in (self.path, self.backup, self.unsaved, self.previous):
            _remove(path + '.part')

    def _read_unsaved(self):
        """(digest of the file it was based on, progress, time), or None. Raises StateUnreadable if locked."""
        for attempt in range(READ_TRIES):
            if attempt:
                time.sleep(READ_PAUSE)
            try:
                with open(self.unsaved, 'rb') as file:
                    data, written = file.read(), os.fstat(file.fileno()).st_mtime_ns
                break
            except FileNotFoundError:
                return None
            except OSError as error:
                failure = error
        else:
            raise StateUnreadable(
                f'The progress file {self.name} has a newer change in {os.path.basename(self.unsaved)}, '
                f'which cannot be read ({_why(failure)}). '
                'Close other programs that may be using it, then start again.', self.path)
        try:
            record = _parse(data)
            if isinstance(record.get('base'), str) and isinstance(record.get('state'), dict):
                self.side = _digest(data)
                return record['base'], record['state'], written
        except (ValueError, RecursionError):
            pass
        self._set_aside(self.unsaved)
        return None

    def _dated(self, path):
        stem, suffix = os.path.splitext(path)
        name = f'{stem}-{time.strftime("%Y%m%d-%H%M%S", time.gmtime())}'
        number, target = 1, name + suffix
        while os.path.exists(target):
            number += 1
            target = f'{name}-{number}{suffix}'
        return target

    def _set_aside(self, path):
        if not os.path.exists(path):
            return
        target = self._dated(path)
        try:
            os.rename(path, target)
            _say(f'progress: kept an older file as {os.path.basename(target)}')
        except OSError as error:
            _say(f'progress: {os.path.basename(path)} could not be moved out of the way ({_why(error)})')

    def _keep_copy(self, path, data):
        """The same for a file that stays in place until the repair has worked and then is written over."""
        target = self._dated(path)
        error = _put(target, data)
        if error is not None:
            raise StateUnreadable(
                f'The progress file {self.name} is missing or damaged. A good copy exists, but '
                f'{os.path.basename(path)} holds other progress and could not be copied first ({_why(error)}). '
                'Free some disk space, then start again.', self.path)
        _say(f'progress: kept an older file as {os.path.basename(target)}')

    def _recover(self, damaged, failure):
        """The file is damaged, or missing (damaged is None). Use the newest good copy; keep a damaged file too."""
        if self.known is not None:
            state = _parse(self.known)
        else:
            found = self._newest_copy(damaged, failure)
            if found is None:       # neither a file nor a copy: a new start
                self.disk = self.base = ''
                self.started = True
                self._remove_parts()
                return {}
            state, self.base = found
            self.start_due = _dump(state)
        name = os.path.basename(self.path)
        if damaged is None:
            _say(f'progress: {name} was missing. The last good copy took its place. '
                 f'To start over, move every file whose name starts with "{os.path.basename(self.stem)}." to another folder.')
        else:
            kept = self._dated(self.stem + '.damaged' + self.suffix)
            error = _put(kept, damaged)
            if error is not None:
                raise StateUnreadable(
                    f'The progress file {self.name} is damaged ({_why(failure)}). A good backup exists, but the '
                    f'damaged file could not be copied first ({_why(error)}). Free some disk space, then start '
                    'again.', self.path)
            _say(f'progress: the progress file was damaged ({_why(failure)}). A good copy took its place; '
                 f'the damaged file was kept as {os.path.basename(kept)}')
        self.started = True
        self.disk = '' if damaged is None else _digest(damaged)
        self.write(state)
        return state

    def _read_copy(self, path):
        """(its data, its progress, time, None); no data if it is missing, and the problem if it is damaged.

        Raises StateUnreadable if it is locked: it may hold the newest progress, so do not go on without it."""
        for attempt in range(READ_TRIES):
            if attempt:
                time.sleep(READ_PAUSE)
            try:
                with open(path, 'rb') as file:
                    data, written = file.read(), os.fstat(file.fileno()).st_mtime_ns
                break
            except FileNotFoundError:
                return None, None, 0, None
            except OSError as error:
                failure = error
        else:
            raise StateUnreadable(
                f'The progress file {self.name} is missing or damaged, and its copy {os.path.basename(path)} '
                f'cannot be read ({_why(failure)}). Close other programs that may be using it, then start again.',
                self.path)
        try:
            return data, _parse(data), written, None
        except (ValueError, RecursionError) as error:
            return data, None, written, error

    def _newest_copy(self, damaged, failure):
        """(the newest progress in a copy, digest of the good file it follows). None if there is no progress at all.

        The copies themselves stay in place, because the repair can still fail."""
        found = self._read_unsaved()
        data, backup, written, problem = self._read_copy(self.backup)
        if found is not None and backup is not None and found[0] != _digest(data):
            # They do not follow each other, so the times decide. The other one is kept too.
            if found[2] > written:
                self._keep_copy(self.backup, data)
            else:
                self._keep_copy(self.unsaved, _record(found[0], _dump(found[1])))
                found = None
        if found is not None:
            return found[1], found[0]
        if backup is not None:
            return backup, _digest(data)
        older_data, older, _, older_problem = self._read_copy(self.previous)
        if older is not None:
            if data is not None:
                self._keep_copy(self.backup, data)
            _say('progress: the backup is damaged or missing too. The progress of the last start is used; '
                 'what was earned after it is gone')
            return older, _digest(older_data)
        problem = problem or older_problem
        if damaged is None and problem is None:
            return None
        if damaged is None:
            raise StateUnreadable(
                f'The progress file {self.name} is missing and its backup cannot be used ({_why(problem)}). Restore '
                'a copy of your own. Or, to start over, move every file whose name starts with '
                f'"{os.path.basename(self.stem)}." to another folder.', self.path)
        raise StateUnreadable(
            f'The progress file {self.name} is damaged ({_why(failure)}) and there is no good backup. '
            'It was left untouched. Restore a copy of your own, then start again.', self.path)

    # ------------------------------------------------------------ writing
    def write(self, state):
        """Save the whole progress. If it does not get into the file, it is kept and tried again.

        True if it is on the disk: in the file, or in the unsaved file that the next start uses.
        False if it is only in memory, or was put aside because another program changed the file. Then kept()
        is True and read() returns that file."""
        data = _dump(state)
        # While saves fail, each one gets a single try, so that the game does not wait for all of them.
        tries = WRITE_TRIES if self.waiting is None else 1
        failing = self.waiting is not None
        self.known, self.waiting, self.waiting_kept = data, data, False
        self._store(tries, failing)
        return self.kept() and self.known is data

    def take_back(self, state):
        """Return to the progress before a change that write() could not keep and the game will hear has failed.

        If another program changed the file, the change is out already, and that file stays."""
        if not self.kept():
            self.write(state)

    def kept(self):
        """False while the newest change is only in memory."""
        return self.waiting is None or self.waiting_kept

    def _store(self, tries, failing):
        data = self.waiting
        error = None
        if failing or self.locked:
            # Some time has passed, so somebody else may have written the file.
            error, other = self._changed_by_others()
            if other is not None and other != data:
                if self._give_way(other):
                    return True
                self._keep_unsaved(data)    # So it is not lost, but the next start uses the other file.
                return False
        if error is None:
            error = _put(self.path, data, tries)
        if error is None:
            self.waiting, self.waiting_kept, self.locked = None, False, False
            self.disk = self.base = _digest(data)
            self.started = True
            self._remove_unsaved()
            if failing:
                _say('progress: saved again; no change was lost')
            self._back_up(data)
            return True
        if not self.waiting_kept:
            self.waiting_kept = self._keep_unsaved(data)
        if not failing:
            _say(f'progress: a change could not be saved ({_why(error)}). It is kept and will be tried again. '
                 f'Close other programs that use {os.path.basename(self.path)}, and check for free disk space')
        return False

    def _changed_by_others(self):
        """(error, None) if the file cannot be read, (None, its data) if it holds other progress."""
        if self.disk is None:
            return None, None
        try:
            with open(self.path, 'rb') as file:
                data = file.read()
            if _digest(data) == self.disk:
                return None, None
            _parse(data)
        except FileNotFoundError:
            return None, None
        except OSError as error:
            return error, None
        except (ValueError, RecursionError):
            return None, None       # Damage is no progress. The waiting change repairs it.
        return None, data

    def _give_way(self, other):
        """Another server or the player wrote newer progress. Use that, and keep the waiting change beside it."""
        kept = self._dated(self.unsaved)
        if _put(kept, _record(self.base, self.waiting)) is not None:
            return False
        _say(f'progress: {os.path.basename(self.path)} was changed by another program while a save was waiting. '
             f'That file is used; the waiting change was kept as {os.path.basename(kept)}')
        self._remove_unsaved()
        self.known = other
        self.disk = self.base = _digest(other)
        self.waiting, self.waiting_kept, self.locked = None, False, False
        self._back_up(other)
        return True

    def _keep_unsaved(self, data):
        if self.disk is None:
            return False            # never read, so nobody could tell later which file is newer
        record = _record(self.base, data)
        try:
            with open(self.unsaved, 'rb') as file:
                if file.read() == record:
                    self.side = _digest(record)
                    return True     # It is there already. A full disk could not take it again.
        except OSError:
            pass
        if _put(self.unsaved, record) is not None:
            return False
        self.side = _digest(record)
        return True

    def _remove_unsaved(self):
        """Remove the unsaved file if it is ours. If that fails, flush() tries again."""
        if self.side is None:
            return
        try:
            with open(self.unsaved, 'rb') as file:
                ours = _digest(file.read()) == self.side
            if ours:
                os.unlink(self.unsaved)
        except FileNotFoundError:
            pass
        except OSError:
            return
        self.side = None

    def _spare_backup(self, data):
        """An older version can have started without the file, or somebody put another one there. Then the backup may hold
        all the progress, and the first backup of this run must not replace it. The error if it could not be kept."""
        if self.found is None:
            return None
        try:
            with open(self.backup, 'rb') as file:
                older = file.read()
            if _digest(older) not in (self.found, _digest(data)) and _parse(older):
                target = self._dated(self.backup)
                error = _put(target, older)
                if error is not None:
                    return error
                _say(f'progress: the backup held other progress than {self.name}. It was kept as {os.path.basename(target)}')
        except FileNotFoundError:
            pass
        except OSError as error:
            return error
        except (ValueError, RecursionError):
            pass                    # damaged, nothing to keep
        self.found = None
        return None

    def _back_up(self, data):
        failed_before = self.backup_due is not None
        error = self._spare_backup(data) or _put(self.backup, data)
        self.backup_due = data if error is not None else None
        if error is not None and not failed_before:
            _say(f'progress: saved, but the backup could not be written ({_why(error)}); it will be tried again')
        if error is None:
            self._keep_start()

    def flush(self, wait=0, last=False):
        end = time.monotonic() + (0 if self.end_told else wait)
        while self.waiting is not None:
            if self._store(1, True):
                break
            if time.monotonic() >= end:
                break
            time.sleep(WRITE_PAUSE)
        if self.waiting is None:
            self._remove_unsaved()
            if self.backup_due is not None:
                self._back_up(self.backup_due)
        if last and self.waiting is not None and not self.end_told:
            self.end_told = True
            if self.waiting_kept:
                _say(f'progress: the last change is in {os.path.basename(self.unsaved)}. The next start will use it')
            else:
                _say('progress: THE LAST CHANGE WAS LOST. It could not be written to the disk before the server ended')
        return self.waiting is None
