"""Apply deadlines to scan commands and posting reads."""

from collections import defaultdict
from contextlib import redirect_stdout
import json
import os
import signal
import socket
import subprocess
import sys
import time


def process_groups(pid):
    """Include descendants that started new groups, such as the Chrome bridge."""
    groups = {pid}
    try:
        listing = subprocess.check_output(
            ['/bin/ps', '-axo', 'pid=,ppid=,pgid='], text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return groups

    children = defaultdict(list)
    for line in listing.splitlines():
        child, parent, group = map(int, line.split())
        children[parent].append((child, group))

    pending = [pid]
    while pending:
        for child, group in children[pending.pop()]:
            groups.add(group)
            pending.append(child)
    return groups


def terminate_tree(pid, grace=3, session_grace=None):
    """Stop a process and everything it started, then close the Chrome tabs it left.

    A Chrome session in the tree is asked to finish first, so it can close its own tab.
    """
    groups = process_groups(pid)
    # The stop below must run whatever happens to the tab ledger.
    try:
        import chrome_tabs
        if session_grace is None:
            session_grace = chrome_tabs.SESSION_GRACE
        asked = session_grace and chrome_tabs.ask_to_finish(groups, 'The scan step was stopped.')
        if asked:
            chrome_tabs.wait_gone(asked, session_grace)
            groups.update(process_groups(pid))
    except Exception as error:
        print(f'tab cleanup failed before the stop: {error!r}', file=sys.stderr, flush=True)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for group in groups:
            if group <= 1 or group == os.getpgrp():
                continue
            try:
                os.killpg(group, sig)
            except (ProcessLookupError, PermissionError):
                # macOS can return EPERM for a group whose last process is a zombie.
                pass
        if sig == signal.SIGTERM:
            time.sleep(grace)
            groups.update(process_groups(pid))
    try:
        report = chrome_tabs.sweep()
    except Exception as error:
        print(f'tab cleanup failed after the stop: {error!r}', file=sys.stderr, flush=True)
        return {}
    if report:
        print('tab sweep', json.dumps(report), file=sys.stderr, flush=True)
    return report


def stop(process, grace=3, session_grace=None):
    terminate_tree(process.pid, grace, session_grace)
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass


class Interrupted(Exception):
    pass


def interrupt(signum, _frame):
    raise Interrupted(signum)


class LinkWorker:
    """Reuse one reader process, with an absolute deadline for each request."""

    def __init__(self, script, seconds=120, prepare=None):
        self.command = [sys.executable, str(script), '--link-worker']
        self.seconds = seconds
        # Runs in this process before each request, for what must outlive a worker.
        # Its result names what the worker depends on. A new result means a new worker.
        self.prepare = prepare
        self.basis = None
        self.process = None
        self.connection = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def start(self):
        connection, child = socket.socketpair()
        with child:
            try:
                self.process = subprocess.Popen(self.command, stdin=child, stdout=child,
                                                start_new_session=True)
            except OSError:
                connection.close()
                raise
        self.connection = connection

    def request(self, value):
        deadline = time.monotonic() + self.seconds
        try:
            basis = self.prepare() if self.prepare else None
            if self.process is not None and basis != self.basis:
                self.close()
            if self.process is None:
                self.start()
                self.basis = basis
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            self.connection.settimeout(remaining)
            self.connection.sendall((json.dumps(value) + '\n').encode())
            reply = bytearray()
            while not reply.endswith(b'\n'):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self.connection.settimeout(remaining)
                chunk = self.connection.recv(65536)
                if not chunk:
                    raise OSError('Link worker exited without a reply')
                reply.extend(chunk)
            response = json.loads(reply)
        except (socket.timeout, TimeoutError):
            self.close(force=True)
            raise TimeoutError(f'link check timed out after {self.seconds} seconds') from None
        except (OSError, ValueError):
            self.close(force=True)
            raise
        if 'error' in response:
            raise ValueError(response['error'])
        return response['result']

    def close(self, force=False):
        if self.process is None:
            return
        process = self.process
        self.connection.close()
        self.connection = self.process = None
        if not force:
            try:
                process.wait(timeout=3)
                return
            except subprocess.TimeoutExpired:
                pass
        stop(process, grace=0)


def serve_links(check):
    for line in sys.stdin:
        try:
            with redirect_stdout(sys.stderr):
                reply = {'result': check(json.loads(line))}
        except Exception as error:
            reply = {'error': str(error)}
        print(json.dumps(reply), flush=True)


def run(seconds, label, command):
    process = subprocess.Popen(command, start_new_session=True)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, interrupt)

    try:
        status = process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        print(f'{label}: timed out after {seconds} seconds', file=sys.stderr, flush=True)
        stop(process)
        return 124
    except Interrupted as error:
        # A parent deadline is already shutting down the tree.
        stop(process, grace=1, session_grace=0)
        return 128 + error.args[0]
    return status if status >= 0 else 128 - status


if __name__ == '__main__':
    seconds, label, *command = sys.argv[1:]
    sys.exit(run(int(seconds), label, command))
