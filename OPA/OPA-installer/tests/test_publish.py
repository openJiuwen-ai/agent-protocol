"""Exercise the installer's final rename without modifying an installed instance."""
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import lifecycle


def test_publish_retries_only_transient_windows_errors(tmp_path, monkeypatch):
    stage, home = Mock(), tmp_path / "new"
    pause = Mock()
    monkeypatch.setattr(lifecycle.time, "sleep", pause)
    locked = PermissionError()
    locked.winerror = 5
    stage.rename.side_effect = [locked, None]
    lifecycle.publish_instance(stage, home)
    pause.assert_called_once()
    assert stage.rename.call_count == 2

    stage.rename.reset_mock()
    stage.rename.side_effect = locked
    with pytest.raises(PermissionError):
        lifecycle.publish_instance(stage, home)
    assert stage.rename.call_count == 6

    stage.rename.reset_mock()
    stage.rename.side_effect = PermissionError()
    with pytest.raises(PermissionError):
        lifecycle.publish_instance(stage, home)
    assert stage.rename.call_count == 1


def test_publish_preserves_instance_created_during_retry(tmp_path, monkeypatch):
    stage, home = Mock(), tmp_path / "another"
    locked = PermissionError()
    locked.winerror = 32
    stage.rename.side_effect = locked
    monkeypatch.setattr(lifecycle.time, "sleep", lambda _: home.mkdir())
    with pytest.raises(FileExistsError):
        lifecycle.publish_instance(stage, home)
    stage.rename.assert_called_once_with(home)
    assert home.is_dir()
