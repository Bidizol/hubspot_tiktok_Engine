"""Exclusive per-video lock tests; filesystem only, no network calls."""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SPEC = importlib.util.spec_from_file_location(
    "isolated_keyword_runner_lock", ROOT / "run_mercedes_keyword_test.py"
)
runner = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(runner)


def test_lock_is_exclusive_and_owner_can_release(tmp_path):
    lock_path = tmp_path / "video.lock"
    first = runner.acquire_run_lock(
        lock_path, run_id="run-1", pid=101, hostname="test-host"
    )

    assert first["run_id"] == "run-1"
    assert first["video_id"] == runner.VIDEO_ID
    assert lock_path.exists()

    try:
        runner.acquire_run_lock(lock_path, run_id="run-2")
    except FileExistsError:
        pass
    else:
        raise AssertionError("A second run acquired an already-held lock")

    assert runner.release_run_lock(lock_path, "run-1") is True
    assert not lock_path.exists()


def test_non_owner_cannot_release_another_runs_lock(tmp_path):
    lock_path = tmp_path / "video.lock"
    runner.acquire_run_lock(lock_path, run_id="owner")

    assert runner.release_run_lock(lock_path, "not-owner") is False
    assert lock_path.exists()
    assert runner.release_run_lock(lock_path, "owner") is True


def test_existing_unreadable_or_stale_lock_is_not_stolen(tmp_path):
    lock_path = tmp_path / "video.lock"
    lock_path.write_text("{not valid json", encoding="utf-8")

    try:
        runner.acquire_run_lock(lock_path, run_id="new-run")
    except FileExistsError:
        pass
    else:
        raise AssertionError("An existing lock must never be overwritten")

    assert lock_path.read_text(encoding="utf-8") == "{not valid json"


def test_lock_file_permissions_are_restricted(tmp_path):
    lock_path = tmp_path / "video.lock"
    runner.acquire_run_lock(lock_path, run_id="private-run")
    assert lock_path.stat().st_mode & 0o777 == 0o600
    assert runner.release_run_lock(lock_path, "private-run") is True
