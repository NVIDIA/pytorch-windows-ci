"""Bound a test-file process for its whole life, not just while a test runs.

Put this directory on ``PYTHONPATH`` and ``site`` imports it during interpreter
startup - before the test module is imported, before pytest is configured, and
still armed after pytest's last test finishes. That window is the point: it is
the one place a bound can sit and cover every phase of a test file.

Note [Why a fourth bound was needed]
    Three bounds already applied to a shard, and each one misses this:

    * ``pytest-timeout`` (``PYTEST_ADDOPTS``) arms around a test item's
      setup/call/teardown and is disarmed everywhere else - during import and
      collection, and after the final test while the interpreter and the CUDA
      context tear down.
    * ``run_test.py``'s own 30min per-file subprocess timeout would cover the
      whole invocation, but it cannot kill anything on Windows. Its expiry path
      calls ``p.send_signal(signal.SIGINT)``, and ``Popen.send_signal`` on
      Windows accepts only ``SIGTERM`` / ``CTRL_C_EVENT`` / ``CTRL_BREAK_EVENT``
      - ``SIGINT`` (2) raises ``ValueError``, which escapes before the
      ``p.kill()`` below it, leaving the handler's ``finally: p.wait()`` blocked
      forever on a live child. That is an upstream defect, not a setting we got
      wrong. (Absence corroborates it: ``retry_shell``'s "Command took >Nmin,
      returning 124" appears in none of ~9800 collected shard logs.)
    * the workflow's own watchdog does work, but it kills the shard. Every test
      that had not run yet is lost with it.

    Two of the shards lost to a hang froze in exactly the gap this closes: one
    ``test_meta`` printed its complete session summary and then never exited,
    and one ``test_sparse_csr`` logged "Retrying single test..." with the
    replacement pytest never reaching "test session starts". Both are stuck
    processes rather than truncated logs - ``run_test.py`` renames a file's
    ``*_toprint.log`` only once the subprocess returns, and both kept that name.

Note [Two timers, because either one alone has a hole]
    :func:`_arm` starts both a Python timer and faulthandler's C-level one, at
    slightly different deadlines, because their failure modes are complementary:

    * A ``threading.Timer`` can run arbitrary Python - so it can kill the whole
      process *tree*, which matters because pytest-xdist workers are children
      and an orphan holds the step's stdout pipe open (that alone can wedge a
      step even after the parent dies). But it needs the GIL. A C call that
      blocks while holding the GIL starves it, and never releasing the GIL is
      exactly the shape of the CUDA-driver deadlocks that started this.
    * ``faulthandler.dump_traceback_later(exit=True)`` runs on a native thread
      and fires regardless of the GIL, so it is immune to that. But its
      ``_exit()`` only ends *this* process and leaves children orphaned.

    So the Python timer goes first and does the thorough job; faulthandler is
    armed ``_BACKSTOP_GRACE_SEC`` later and only gets to act if the first was
    starved.

Deliberately inert unless ``PER_PROCESS_TIMEOUT_SEC`` is set to a positive
number, and deliberately silent when it arms. A ``sitecustomize`` is imported by
*every* python process in the job, so a stray print here would be several
hundred lines of noise per shard; the workflow echoes the setting once instead.
Nothing in here may raise either, for the same reason - a sitecustomize that
throws breaks every python invocation on the runner, so the whole body is
guarded.

Note [Recording that it armed, without the noise]
    Staying silent leaves the bound unfalsifiable from a healthy run: if it
    never fires, nothing in the log distinguishes "armed in every test process"
    from "never imported at all". The first CI run hit exactly that - the step
    could show the file was on ``PYTHONPATH``, but nothing showed a *test*
    process had picked it up.

    So when ``PER_PROCESS_TIMEOUT_LOG`` names a file, each process appends one
    JSON line to it - one on arming, one more if it fires. The shard then
    reports the count once, and the file rides along in the test-reports
    artifact for after the fact.

    The extension is deliberate. ``scripts/test-summary/parse_failures.py``
    scans the test-reports tree with ``rglob("*.log")`` and ``rglob("*.txt")``
    looking for failures, so naming this ``.log`` would feed it to the failure
    parser. ``.jsonl`` is ignored by it, and matches what runner-diagnostics
    already writes.

Note [One more process after a transient DLL load failure]
    On some nights a few test processes on the x86 runners can't load any DLL by
    name and die importing torch, while the next process is fine. ``run_test.py``
    retries failing tests, but not a file that never reached pytest, so each one
    fails its shard. Nothing inside the broken process can repair it, so an armed
    process that dies of exactly that error runs the same command once more and
    exits with its code.

    It lives here rather than in a patch to ``run_test.py`` because upstream edits
    that file often and the patch would stop applying. Drop it once
    pytorch/pytorch retries this itself.

    ``run_test.py`` prints a file's log only if the file failed, so a retry that
    worked would go unseen. It is recorded as ``dll_load_retry`` and the shard
    reports the count.
"""

import os
import sys

_ENV_VAR = "PER_PROCESS_TIMEOUT_SEC"
_RECORD_ENV = "PER_PROCESS_TIMEOUT_LOG"

# How long after the Python timer to let faulthandler's native timer fire. Only
# reached if the Python timer was starved of the GIL, so it needs to be long
# enough that a healthy timer has certainly finished, and short relative to the
# per-shard watchdog.
_BACKSTOP_GRACE_SEC = 60.0

# The end of "DLL load failed while importing <module>: The handle is invalid."
# The module is whichever DLL comes first, usually _C but also _ctypes.
_DLL_LOAD_ERROR = ": The handle is invalid"
_DLL_RETRY_ENV = "DLL_LOAD_RETRIED"


def _configured_bound(environ=None):
    """Return the configured bound in seconds, or ``0.0`` when disabled.

    Anything unparseable is treated as "off" rather than raising: this runs at
    interpreter startup for every python process in the job, so a typo in the
    workflow must not be able to break the whole shard.
    """
    raw = (environ if environ is not None else os.environ).get(_ENV_VAR, "")
    try:
        seconds = float(str(raw).strip())
    except (TypeError, ValueError):
        return 0.0
    return seconds if seconds > 0 else 0.0


def _is_test_file_process(argv):
    """Is this the interpreter running a pytorch test file?

    ``run_test.py`` invokes each test file as ``python test_foo.py ...``, so
    ``argv[0]`` names the file. The parent orchestrator is ``run_test.py``
    itself and must never be armed - killing it would take down the shard,
    which is the outcome this whole module exists to avoid. pytest-xdist
    workers are not matched either; they are children of a matched process and
    the tree kill collects them.
    """
    if not argv or not argv[0]:
        return False
    name = os.path.basename(str(argv[0]))
    return name.startswith("test_") and name.endswith(".py")


def _record(event, seconds, path=None, **extra):
    """Append one JSON line about this process. Returns True if it was written.

    See Note [Recording that it armed, without the noise]. Best-effort by
    design: a diagnostic that could break a shard would be a bad trade, so
    every failure path here is silent.

    Note [O_APPEND is not atomic on Windows]
        Hundreds of test-file processes share this file across a shard, so the
        write has to tolerate concurrency. On POSIX one ``os.write`` to an
        ``O_APPEND`` descriptor is enough - the kernel places it at the end
        under a lock. The Windows CRT instead implements ``_O_APPEND`` as a
        seek-to-end followed by a write, with nothing between them, so two
        processes can resolve the same offset and the second silently
        overwrites the first. Measured: 8 concurrent writers of 40 records each
        landed 244 of 320, some of them torn mid-line.

        So on Windows take an explicit lock on the first byte first, which
        ``LockFile`` permits even past end-of-file, and use it purely as a
        mutex around the append. ``LK_LOCK`` retries for about 10s before
        giving up, which is far more patience than a one-line write needs.

    The parent directory is deliberately not created here: the test step
    already made it, and racing hundreds of processes to create a directory is
    a worse failure than skipping the record.
    """
    target = path if path is not None else os.environ.get(_RECORD_ENV, "")
    target = str(target).strip()
    if not target:
        return False
    try:
        import json
        import time

        line = json.dumps({
            "event": event,
            "pid": os.getpid(),
            "bound_sec": seconds,
            "script": os.path.basename(str(sys.argv[0])) if sys.argv else "",
            "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            **extra,
        }, sort_keys=True) + "\n"
        payload = line.encode("utf-8")

        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                try:
                    os.lseek(fd, 0, os.SEEK_END)
                    os.write(fd, payload)
                finally:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                os.write(fd, payload)
        finally:
            os.close(fd)
        return True
    except Exception:
        return False


def _kill_tree(pid):
    """Kill ``pid`` and its descendants. Returns True if a killer was launched.

    ``taskkill /T`` is what makes this worth doing over a plain ``_exit()``:
    ``/T`` takes the children too, so no orphaned xdist worker is left holding
    the test step's stdout pipe.
    """
    import subprocess

    if sys.platform == "win32":
        cmd = ["taskkill", "/T", "/F", "/PID", str(pid)]
    else:
        cmd = ["kill", "-9", "--", f"-{pid}"]
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        return True
    except Exception:
        return False


def _report(seconds, stream=None):
    """Announce the timeout and dump every thread's stack.

    The stacks are the whole point of reporting before dying: a shard lost to a
    hang otherwise records no failure and no stack at all, which is what made
    the original hangs so expensive to diagnose.
    """
    import faulthandler

    out = stream if stream is not None else sys.stderr
    try:
        out.write(
            f"\n::error::PER_PROCESS_TIMEOUT: {os.path.basename(str(sys.argv[0]))} "
            f"made no progress within {seconds:.0f}s of wall clock. This process "
            f"is being killed so the shard can continue with the remaining test "
            f"files. All thread stacks follow.\n"
        )
        out.flush()
    except Exception:
        pass
    try:
        faulthandler.dump_traceback(file=out, all_threads=True)
        out.flush()
    except Exception:
        pass


def _arm(seconds, argv=None, stream=None, record_path=None):
    """Arm both timers. Returns the ``threading.Timer`` so tests can inspect it.

    See Note [Two timers, because either one alone has a hole].
    """
    import threading

    def _fire():
        # Record before the stacks: the kill below ends this process, and a
        # dropped record is the difference between "a file was killed" and no
        # evidence at all.
        _record("fired", seconds, path=record_path)
        _report(seconds, stream=stream)
        if not _kill_tree(os.getpid()):
            os._exit(1)

    timer = threading.Timer(seconds, _fire)
    timer.daemon = True  # must never hold up a healthy interpreter exit
    timer.name = "per-process-timeout"
    timer.start()
    _record("armed", seconds, path=record_path)

    try:
        import faulthandler

        faulthandler.dump_traceback_later(
            seconds + _BACKSTOP_GRACE_SEC, exit=True
        )
    except Exception:
        pass

    return timer


def _start_dll_load_trace():
    """Return a function that says what closed the ``\\KnownDlls`` handle.

    See dll_load_trace.py. If ``ctypes`` can't load, the handle was already gone.
    """
    if os.environ.get("DLL_LOAD_TRACE") != "1":
        return dict
    try:
        import dll_load_trace

        return dll_load_trace.Trace().report
    except Exception as e:
        error = f"trace did not start: {type(e).__name__}: {e}"
        return lambda: {"known_dlls": error}


def _retry_on_dll_load_error(timer, seconds):
    """See Note [One more process after a transient DLL load failure]."""
    if _DLL_RETRY_ENV in os.environ:
        return
    # Copied now, before the test file or torch changes it.
    env = {**os.environ, _DLL_RETRY_ENV: "1"}
    previous = sys.excepthook
    trace_report = _start_dll_load_trace()

    def hook(exc_type, exc, tb):
        previous(exc_type, exc, tb)
        if not issubclass(exc_type, ImportError) or _DLL_LOAD_ERROR not in str(exc):
            return
        trace = trace_report()
        import faulthandler
        import subprocess

        print(
            f"Retrying {sys.argv[0]} once: transient DLL load failure",
            file=sys.stderr,
            flush=True,
        )
        _record("dll_load_retry", seconds, **trace)
        # The new process arms its own bound.
        timer.cancel()
        faulthandler.cancel_dump_traceback_later()
        rc = subprocess.call([sys.executable, *sys.orig_argv[1:]], env=env)
        # os._exit takes a signed int; a Windows crash code is above that range.
        os._exit(rc - 2**32 if rc >= 2**31 else rc)

    sys.excepthook = hook


def _main(argv=None, environ=None, stream=None, record_path=None):
    """Arm the bound if this process qualifies. Returns the timer, or ``None``."""
    seconds = _configured_bound(environ)
    if not seconds:
        return None
    if not _is_test_file_process(sys.argv if argv is None else argv):
        return None
    return _arm(seconds, stream=stream, record_path=record_path)


try:
    _timer = _main()
    if _timer is not None:
        _retry_on_dll_load_error(_timer, _configured_bound())
except Exception:
    # A sitecustomize that raises breaks every python process on the runner.
    # Losing the bound is recoverable - the per-shard watchdog still applies.
    pass
