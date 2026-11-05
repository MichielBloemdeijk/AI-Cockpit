"""Android evidence must wait for real client work and append delivery."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


def module():
    path = Path(__file__).resolve().parents[2] / "android/scripts/verify-announcements.py"
    spec = importlib.util.spec_from_file_location("android_client_progress", path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def test_android_waits_for_quiet_client_completion():
    progress = module().client_activity
    rows = [{"epoch_ms": 1, "stream": "incoming", "event": {
        "type": "session.delegation.created", "delegation": {"target": "client", "id": "d"}}}]
    assert progress(rows)[0]
    rows.append({"epoch_ms": 2, "stream": "client_experiment", "event": {"type": "responses.completed"}})
    assert progress(rows)[0]
    rows.append({"epoch_ms": 3, "stream": "client_experiment", "event": {
        "type": "delegation.completed_without_speech", "delegation_id": "d"}})
    assert progress(rows) == (False, 3)


def test_android_keeps_notes_and_other_delegation_pending():
    progress = module().client_activity
    rows = [{"epoch_ms": 1, "stream": "incoming", "event": {
        "type": "session.delegation.created", "delegation": {"target": "client", "id": "d"}}},
        {"epoch_ms": 2, "stream": "outgoing", "event": {
            "type": "session.thinking.append", "event_id": "notes", "delegation_id": None}},
        {"epoch_ms": 3, "stream": "incoming", "event": {
            "type": "session.thinking.appended", "client_event_id": "notes"}}]
    assert progress(rows)[0]
    rows.extend([
        {"epoch_ms": 4, "stream": "outgoing", "event": {
            "type": "session.commentary.append", "event_id": "answer", "delegation_id": "d"}},
        {"epoch_ms": 5, "stream": "incoming", "event": {
            "type": "session.commentary.appended", "client_event_id": "answer"}},
    ])
    assert progress(rows) == (False, 5)


@pytest.mark.parametrize("initial,final,corrected", [(1000, 1000, False), (500, 1000, True)])
def test_emulator_clock_is_corrected_before_provider_setup(initial, final, corrected):
    stamps = iter([str(initial), str(final)])
    calls = []
    def adb(*args):
        calls.append(args)
        return next(stamps) if "date" in args else ""
    result = module().calibrate_emulator_clock(SimpleNamespace(adb=adb), "owned-emulator", clock=lambda: 1)
    assert result["corrected"] is corrected
    assert any("set-time" in call for call in calls) is corrected


def test_bad_emulator_clock_blocks_billed_setup():
    def adb(*args):
        return "500" if "date" in args else ""
    with pytest.raises(ValueError, match="no provider call"):
        module().calibrate_emulator_clock(SimpleNamespace(adb=adb), "owned-emulator", clock=lambda: 1)
