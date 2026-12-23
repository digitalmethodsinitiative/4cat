"""
Tests for running external programs from a worker.
"""
import sys
import time
from unittest.mock import MagicMock

import pytest

from backend.lib import worker as module
from backend.lib.worker import BasicWorker
from common.lib.exceptions import WorkerInterruptedException

# a program that runs for longer than any of these tests should take
SLOW_PROGRAM = [sys.executable, "-c", "import time; time.sleep(60)"]


class Worker(BasicWorker):
    type = "test-worker"

    def __init__(self):
        # skip the normal set-up, which needs a job and a database
        self.log = MagicMock()
        self.interrupted = self.INTERRUPT_NONE

    def work(self):
        pass


@pytest.fixture
def started(monkeypatch):
    """Keep track of the processes that are started."""
    processes = []

    class RecordedPopen(module.subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            processes.append(self)

    monkeypatch.setattr(module.subprocess, "Popen", RecordedPopen)
    return processes


def test_output_is_returned():
    result = Worker().run_interruptable_process([sys.executable, "-c", "print('hello')"])
    assert result.returncode == 0
    assert result.stdout.strip() == b"hello"


def test_the_command_runs_in_the_given_folder(tmp_path):
    result = Worker().run_interruptable_process(
        [sys.executable, "-c", "import os; print(os.path.basename(os.getcwd()))"], cwd=tmp_path)
    assert result.stdout.decode().strip() == tmp_path.name


def test_the_function_is_called_while_waiting():
    calls = []
    result = Worker().run_interruptable_process(
        [sys.executable, "-c", "import time; time.sleep(1.5); print('done')"], while_waiting=lambda: calls.append(1))
    assert len(calls) > 1
    # the output is still complete
    assert result.stdout.strip() == b"done"


def test_an_exception_while_waiting_stops_the_process(started, tmp_path):
    def stop():
        raise ValueError("enough")

    folder = tmp_path / "temporary"
    folder.mkdir()
    start = time.time()
    with pytest.raises(ValueError, match="enough"):
        Worker().run_interruptable_process(SLOW_PROGRAM, while_waiting=stop, cleanup_paths=[folder])

    assert time.time() - start < 30
    assert started[0].poll() is not None
    assert not folder.exists()


@pytest.mark.parametrize("while_waiting", [None, lambda: 1 / 0])
def test_canceling_stops_the_process(started, while_waiting):
    """Canceling counts for more than anything that goes wrong while waiting."""
    worker = Worker()
    worker.interrupted = worker.INTERRUPT_CANCEL
    with pytest.raises(WorkerInterruptedException, match="canceled"):
        worker.run_interruptable_process(SLOW_PROGRAM, exception_message="canceled", while_waiting=while_waiting)
    assert started[0].poll() is not None


def test_a_timeout_stops_the_process(started):
    with pytest.raises(WorkerInterruptedException):
        Worker().run_interruptable_process(SLOW_PROGRAM, timeout=1)
    assert started[0].poll() is not None
