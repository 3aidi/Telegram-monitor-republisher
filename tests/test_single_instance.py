"""Tests: TestSingleInstanceGuard (split from test_system.py, asserts unchanged)."""

from tests._common import *  # noqa: F401,F403
from tests._common import _P5FakeBot, _P5FakeEvent, _P5FakeFwdFrom, _P5FakeMsg, _P5FakeUserClient, _utf16_to_char  # noqa: F401


class TestSingleInstanceGuard(unittest.TestCase):
    """On POSIX the guard must actually hold a lock, so a second instance exits."""

    def setUp(self):
        import main as main_mod

        self.main_mod = main_mod
        self._old_log = main_mod.LOG_FILE
        self._old_handle = main_mod._instance_mutex_handle
        self._dir = tempfile.mkdtemp(prefix="guard_")
        main_mod.LOG_FILE = os.path.join(self._dir, "monitor.log")
        main_mod._instance_mutex_handle = None

    def tearDown(self):
        import main as main_mod

        handle = main_mod._instance_mutex_handle
        if handle is not None and hasattr(handle, "close"):
            try:
                handle.close()
            except Exception:
                pass
        main_mod._instance_mutex_handle = self._old_handle
        main_mod.LOG_FILE = self._old_log
        shutil.rmtree(self._dir, ignore_errors=True)

    @unittest.skipIf(os.name == "nt", "POSIX flock guard")
    def test_second_instance_exits(self):
        self.main_mod.arm_single_instance_guard()
        lock_path = os.path.join(self._dir, self.main_mod._INSTANCE_LOCK_FILE)
        self.assertTrue(os.path.exists(lock_path))
        with self.assertRaises(SystemExit):
            self.main_mod.arm_single_instance_guard()

    @unittest.skipIf(os.name == "nt", "POSIX flock guard")
    def test_lock_file_records_the_pid(self):
        self.main_mod.arm_single_instance_guard()
        lock_path = os.path.join(self._dir, self.main_mod._INSTANCE_LOCK_FILE)
        with open(lock_path) as fh:
            self.assertEqual(fh.read().strip(), str(os.getpid()))
