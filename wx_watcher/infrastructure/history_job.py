"""Small, thread-safe progress channel. Never store source messages here."""

from concurrent.futures import CancelledError
from threading import Event, Lock


class ExportControl:
    def __init__(self, job):
        self.job = job
        self.lock = Lock()
        self.event = Event()
        self.sealed = False
        self.update(phase="preparing")

    def update(self, **values):
        with self.lock:
            self.job["progress"] = {**self.job.get("progress", {}), **values}

    def check(self):
        if self.event.is_set():
            raise CancelledError

    def cancel(self):
        with self.lock:
            if self.sealed:
                return False
            self.event.set()
            self.job["progress"] = {**self.job["progress"], "cancelling": True}
            return True

    def publishing(self):
        with self.lock:
            self.check()
            self.sealed = True
