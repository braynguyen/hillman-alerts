import io
import sqlite3
import unittest
from contextlib import redirect_stderr
from threading import Event
from unittest.mock import Mock, patch

from server import poll_availability


class PollingTests(unittest.TestCase):
    def test_polling_continues_after_a_temporary_database_lock(self):
        for code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            with self.subTest(code=code):
                lock_error = sqlite3.OperationalError("database is locked")
                lock_error.sqlite_errorcode = code
                changed = Mock(spec=Event)
                stopped = Mock(spec=Event)
                stopped.is_set.side_effect = [False, False, True]

                with (
                    patch("server.refresh", side_effect=[lock_error, None]) as refresh,
                    redirect_stderr(io.StringIO()) as stderr,
                ):
                    poll_availability(Mock(), Mock(), changed, stopped, 5, None)

                self.assertEqual(refresh.call_count, 2)
                self.assertEqual(changed.wait.call_count, 2)
                self.assertIn("Retrying at the next check", stderr.getvalue())
