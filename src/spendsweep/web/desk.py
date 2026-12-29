"""Runs a fix or a scan in the background, because it can take longer than a browser waits."""

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal


@dataclass
class Job:
    title: str
    resource_id: str = ""
    kind: Literal["fix", "scan"] = "fix"
    lines: list[str] = field(default_factory=list)  # what the guards and the fix said
    state: Literal["running", "done", "refused", "failed"] = "running"
    result: str = ""
    action_id: str = ""


class Desk:
    """One job at a time. The newest one stays here so that its page can be opened again."""

    def __init__(self) -> None:
        self.job: Job | None = None
        self.thread: threading.Thread | None = None
        self._starting = threading.Lock()

    @property
    def busy(self) -> bool:
        return self.job is not None and self.job.state == "running"

    def start(self, job: Job, work: Callable[[Job], None]) -> bool:
        """False when another job is still running."""
        with self._starting:
            if self.busy:
                return False
            self.job = job
            # daemon: Ctrl+C must work. What it leaves behind, the next fix finishes or reports.
            self.thread = threading.Thread(target=self._run, args=(job, work), daemon=True)
            self.thread.start()
            return True

    @staticmethod
    def _run(job: Job, work: Callable[[Job], None]) -> None:
        try:
            work(job)
        finally:
            if job.state == "running":  # an error nobody expected; Python prints it
                job.result = (
                    "Something unexpected went wrong; the terminal shows the details. Look at "
                    "the resource in AWS and at `spendsweep backups list`."
                )
                job.state = "failed"
