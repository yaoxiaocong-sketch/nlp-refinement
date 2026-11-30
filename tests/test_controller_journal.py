from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from nlp_refinement.controller_journal import ControllerJournal


class ControllerJournalTests(unittest.TestCase):
    def test_crash_recovery_abandons_only_unfinished_attempts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = ControllerJournal(Path(directory) / "state" / "controller.db")
            with journal.exclusive():
                session_id = journal.start_session(batch_id="batch_123456789abc", project_key="a" * 64, now=10)
                planned = journal.plan_attempt(
                    session_id=session_id,
                    run_id="run_123456789abc",
                    role="reviewer",
                    inline_handoff={
                        "contract_sha256": "a" * 64,
                        "handoff_sha256": "b" * 64,
                        "prompt_sha256": "c" * 64,
                        "prompt_utf8_bytes": 123,
                    },
                    now=11,
                )
                journal.mark_dispatched(planned, child_thread_id="thread-1", now=12)

            with journal.exclusive():
                self.assertEqual(
                    journal.abandon_inflight_for_batch("batch_123456789abc", now=20), [planned],
                )
                attempt = journal.list_attempts(session_id)[0]

        self.assertEqual(attempt["state"], "ABANDONED")
        self.assertEqual(attempt["outcome"], "controller-restarted")
        self.assertEqual(attempt["child_thread_id"], "thread-1")

    def test_finished_attempt_is_not_abandoned_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            journal = ControllerJournal(Path(directory) / "state" / "controller.db")
            with journal.exclusive():
                session_id = journal.start_session(batch_id="batch_123456789abc", project_key="a" * 64, now=10)
                attempt_id = journal.plan_attempt(
                    session_id=session_id,
                    run_id="run_123456789abc",
                    role="reviewer",
                    inline_handoff={
                        "contract_sha256": "a" * 64,
                        "handoff_sha256": "b" * 64,
                        "prompt_sha256": "c" * 64,
                        "prompt_utf8_bytes": 123,
                    },
                    now=11,
                )
                journal.mark_dispatched(attempt_id, child_thread_id="thread-1", now=12)
                journal.finish_attempt(attempt_id, outcome="host-final", now=13)
                journal.finish_session(session_id, state="COMPLETE", now=14)

            with journal.exclusive():
                self.assertEqual(journal.abandon_inflight_for_batch("batch_123456789abc", now=20), [])
                attempt = journal.list_attempts(session_id)[0]

        self.assertEqual(attempt["state"], "FINISHED")
        self.assertEqual(attempt["outcome"], "host-final")
