import errno
import os
import pickle
import sys
import tempfile
import threading
import time
from unittest.mock import Mock, patch

import pytest

import tests.skip
from celery import states, uuid
from celery.app.task import Context
from celery.backends import filesystem
from celery.backends.base import COMPRESSED_PAYLOAD_MAGIC, ChordUnlockClaim
from celery.backends.filesystem import FilesystemBackend
from celery.exceptions import ImproperlyConfigured


@tests.skip.if_win32
class test_FilesystemBackend:
    def setup_method(self):
        self.directory = tempfile.mkdtemp()
        self.url = "file://" + self.directory
        self.path = self.directory.encode("ascii")

    def test_a_path_is_required(self):
        with pytest.raises(ImproperlyConfigured):
            FilesystemBackend(app=self.app)

    def test_a_path_in_url(self):
        tb = FilesystemBackend(app=self.app, url=self.url)
        assert tb.path == self.path

    @pytest.mark.parametrize(
        "url,expected_error_message",
        [
            ("file:///non-existing", filesystem.E_PATH_INVALID),
            ("url://non-conforming", filesystem.E_PATH_NON_CONFORMING_SCHEME),
            (None, filesystem.E_NO_PATH_SET),
        ],
    )
    def test_raises_meaningful_errors_for_invalid_urls(self, url, expected_error_message):
        with pytest.raises(ImproperlyConfigured, match=expected_error_message):
            FilesystemBackend(app=self.app, url=url)

    def test_localhost_is_removed_from_url(self):
        url = "file://localhost" + self.directory
        tb = FilesystemBackend(app=self.app, url=url)
        assert tb.path == self.path

    def test_a_compressed_result_survives_a_round_trip_through_a_real_directory(self):
        self.app.conf.result_compression = "gzip"
        tb = FilesystemBackend(app=self.app, url=self.url)
        tid = uuid()
        tb.mark_as_done(tid, 42)
        assert tb.get(tb.get_key_for_task(tid)).startswith(COMPRESSED_PAYLOAD_MAGIC)
        assert tb.get_result(tid) == 42

    def test_missing_task_is_PENDING(self):
        tb = FilesystemBackend(app=self.app, url=self.url)
        assert tb.get_state("xxx-does-not-exist") == states.PENDING

    def test_mark_as_done_writes_file(self):
        tb = FilesystemBackend(app=self.app, url=self.url)
        tb.mark_as_done(uuid(), 42)
        assert len(os.listdir(self.directory)) == 1

    def test_done_task_is_SUCCESS(self):
        tb = FilesystemBackend(app=self.app, url=self.url)
        tid = uuid()
        tb.mark_as_done(tid, 42)
        assert tb.get_state(tid) == states.SUCCESS

    def test_correct_result(self):
        data = {"foo": "bar"}

        tb = FilesystemBackend(app=self.app, url=self.url)
        tid = uuid()
        tb.mark_as_done(tid, data)
        assert tb.get_result(tid) == data

    def test_get_many(self):
        data = {uuid(): "foo", uuid(): "bar", uuid(): "baz"}

        tb = FilesystemBackend(app=self.app, url=self.url)
        for key, value in data.items():
            tb.mark_as_done(key, value)

        for key, result in tb.get_many(data.keys()):
            assert result["result"] == data[key]

    def test_forget_deletes_file(self):
        tb = FilesystemBackend(app=self.app, url=self.url)
        tid = uuid()
        tb.mark_as_done(tid, 42)
        tb.forget(tid)
        assert len(os.listdir(self.directory)) == 0

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_pickleable(self):
        tb = FilesystemBackend(app=self.app, url=self.url, serializer="pickle")
        assert pickle.loads(pickle.dumps(tb))

    @pytest.mark.usefixtures("depends_on_current_app")
    def test_pickling_keeps_expires(self):
        tb = FilesystemBackend(app=self.app, url=self.url, expires=123)
        assert pickle.loads(pickle.dumps(tb)).expires == 123

    async def test_a_missing_result_can_be_forgotten(self):
        tb = FilesystemBackend(app=self.app, url=self.url)
        tb.forget(uuid())
        await tb.aforget(uuid())
        tb.delete_group(uuid())

    def test_cleanup_skips_a_file_that_was_deleted_meanwhile(self):
        tb = FilesystemBackend(app=self.app, url=self.url, expires=60)
        gone, expired = (tb.get_key_for_task(tid) for tid in ("gone", "expired"))
        tb.set(expired, "x")
        os.utime(tb._filename(expired), (0, 0))

        with patch("celery.backends.filesystem.os.listdir", return_value=[gone, expired]):
            tb.cleanup()

        assert os.listdir(tb.path) == []

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Test can fail on Windows/FAT due to low granularity of st_mtime"
    )
    def test_cleanup(self):
        tb = FilesystemBackend(app=self.app, url=self.url)
        yesterday_task_ids = [uuid() for i in range(10)]
        today_task_ids = [uuid() for i in range(10)]
        for tid in yesterday_task_ids:
            tb.mark_as_done(tid, 42)
        day_length = 0.2
        time.sleep(day_length)  # let FS mark some difference in mtimes
        for tid in today_task_ids:
            tb.mark_as_done(tid, 42)
        with patch.object(tb, "expires", 0):
            tb.cleanup()
        # test that zero expiration time prevents any cleanup
        filenames = set(os.listdir(tb.path))
        assert all(tb.get_key_for_task(tid) in filenames for tid in yesterday_task_ids + today_task_ids)
        # test that non-zero expiration time enables cleanup by file mtime
        with patch.object(tb, "expires", day_length):
            tb.cleanup()
        filenames = set(os.listdir(tb.path))
        assert not any(tb.get_key_for_task(tid) in filenames for tid in yesterday_task_ids)
        assert all(tb.get_key_for_task(tid) in filenames for tid in today_task_ids)

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Test can fail on Windows/FAT due to low granularity of st_mtime"
    )
    @pytest.mark.parametrize("timezone", ["Europe/Berlin", "Pacific/Kiritimati", "UTC"])
    def test_cleanup_keeps_fresh_results_in_any_timezone(self, timezone):
        self.app.conf.timezone = timezone
        self.app.conf.enable_utc = False
        tb = FilesystemBackend(app=self.app, url=self.url)
        task_id = uuid()
        tb.mark_as_done(task_id, 42)

        with patch.object(tb, "expires", 3600):
            tb.cleanup()

        assert tb.get_key_for_task(task_id) in set(os.listdir(tb.path))

    def test_add_does_not_overwrite_an_existing_key(self):
        tb = FilesystemBackend(app=self.app, url=self.url)

        assert tb.add(b"key", "first")
        assert not tb.add(b"key", "second")
        assert tb.get(b"key") == b"first"
        assert os.listdir(tb.path) == [b"key"]

    def test_a_write_that_fails_part_way_leaves_the_old_value(self):
        tb = FilesystemBackend(app=self.app, url=self.url)
        tb.set(b"key", "old")

        with patch("celery.backends.filesystem.ensure_bytes", side_effect=OSError("disk full")):
            with pytest.raises(OSError, match="disk full"):
                tb.set(b"key", "new")

        assert tb.get(b"key") == b"old"
        assert os.listdir(tb.path) == [b"key"]

    def test_only_one_run_takes_over_a_lapsed_chord_unlock_claim(self):
        tb = FilesystemBackend(app=self.app, url=self.url)
        group_id = uuid()
        assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.CLAIMED
        lapsed = tb.get(tb.get_key_for_chord(group_id, ".unlock"))

        with (
            patch("celery.backends.base.time.time", return_value=time.time() + tb.chord_unlock_claim_lease + 1),
            patch.object(tb, "get", return_value=lapsed),
        ):
            outcomes = [tb.try_claim_chord_unlock(group_id), tb.try_claim_chord_unlock(group_id)]

        assert outcomes == [ChordUnlockClaim.CLAIMED, ChordUnlockClaim.IN_PROGRESS]

    @pytest.mark.parametrize("hard_links", [True, False])
    def test_only_one_chord_unlock_run_finishes_a_chord(self, hard_links, monkeypatch):
        if not hard_links:
            monkeypatch.setattr(os, "link", Mock(side_effect=PermissionError(errno.EPERM, "not permitted")))
        tb = FilesystemBackend(app=self.app, url=self.url)
        group_id = uuid()

        assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.CLAIMED
        assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.IN_PROGRESS
        tb.mark_chord_unlock_dispatched(group_id)
        assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.DISPATCHED

    def test_the_outcome_of_a_header_task_with_ignore_result_goes_with_the_chord(self):
        tb = self.app._backend_cache = FilesystemBackend(app=self.app, url=self.url)
        body = self.app.signature("body")
        body.delay = Mock(name="body.delay")
        ignored, stored = uuid(), uuid()
        for task_id, ignore_result, retval in (ignored, True, 1), (stored, False, 2):
            request = Context(id=task_id, group="gid", chord=body, ignore_result=ignore_result)
            tb.mark_as_done(task_id, retval, request=request, store_result=not ignore_result)
        assert tb.get_state(ignored) == states.SUCCESS

        self.app.tasks["celery.chord_unlock"]("gid", body, result=[(ignored, None), (stored, None)])

        body.delay.assert_called_once_with([1, 2])
        left = [tb.get_key_for_chord("gid", ".unlock"), tb.get_key_for_task(stored)]
        assert sorted(os.listdir(tb.path)) == sorted(left)

    def test_a_chord_unlock_run_takes_over_the_claim_of_a_lost_run(self):
        tb = FilesystemBackend(app=self.app, url=self.url)
        group_id = uuid()
        assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.CLAIMED

        with patch("celery.backends.base.time.time", return_value=time.time() + tb.chord_unlock_claim_lease + 1):
            assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.CLAIMED
            assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.IN_PROGRESS

    def test_a_claim_without_a_time_yet_is_held_for_one_lease(self):
        tb = FilesystemBackend(app=self.app, url=self.url)
        group_id = uuid()
        tb.set(tb.get_key_for_chord(group_id, ".unlock"), "")

        assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.IN_PROGRESS

        with patch("celery.backends.base.time.time", return_value=time.time() + tb.chord_unlock_claim_lease + 1):
            assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.CLAIMED

    def test_a_chord_sent_again_starts_afresh_only_after_its_last_run_ended(self, monkeypatch):
        monkeypatch.setattr("celery.backends.base._CHORD_END_TIMEOUT", 0.01)
        self.app.tasks["celery.chord_unlock"] = Mock()
        tb = FilesystemBackend(app=self.app, url=self.url)
        group_id = uuid()
        header = (group_id, [self.app.AsyncResult("header-task", backend=tb)])
        body = self.app.signature("body", queue="q")
        tb.mark_as_failure("header-task", KeyError("first run"))
        assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.CLAIMED

        tb.apply_chord(header, body)

        assert tb.get_state("header-task") == states.FAILURE
        assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.IN_PROGRESS

        tb.mark_chord_unlock_dispatched(group_id)
        tb.apply_chord(header, body)

        assert tb.get_state("header-task") == states.PENDING
        assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.CLAIMED

    def test_a_chord_sent_again_waits_for_its_last_run_to_end(self):
        self.app.tasks["celery.chord_unlock"] = Mock()
        tb = FilesystemBackend(app=self.app, url=self.url)
        group_id = uuid()
        tb.mark_as_failure("header-task", KeyError("first run"))
        assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.CLAIMED

        end_of_last_run = threading.Timer(0.05, tb.mark_chord_unlock_dispatched, [group_id])
        end_of_last_run.start()
        tb.apply_chord((group_id, [self.app.AsyncResult("header-task", backend=tb)]), self.app.signature("body"))
        end_of_last_run.join()

        assert tb.get_state("header-task") == states.PENDING
        assert tb.try_claim_chord_unlock(group_id) == ChordUnlockClaim.CLAIMED
