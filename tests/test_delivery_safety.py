"""Stop-time delivery guards: never paste into a later focus or clipboard."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def _coordinator(tmp_path, *, after_copy=None):
    from delivery import DeliveryCoordinator, TargetSnapshot, VerifiedClipboard

    state = {"text": "", "target": TargetSnapshot(101, 202, "edit", True, True, True),
             "pastes": 0}

    def copy(text):
        state["text"] = text
        if after_copy:
            after_copy(state)

    def dispatch():
        state["pastes"] += 1
        return True

    coordinator = DeliveryCoordinator(
        clipboard=VerifiedClipboard(copy=copy, paste=lambda: state["text"],
                                    retry_delays=(0.0,)),
        inspect_target=lambda: state["target"], dispatch_paste=dispatch,
        ledger_dir=tmp_path / "pending",
    )
    return coordinator, state


def test_focus_change_during_clipboard_write_never_receives_paste(tmp_path):
    from delivery import TargetSnapshot

    def change(state):
        state["target"] = TargetSnapshot(303, 404, "other", True, True, True)

    coordinator, state = _coordinator(tmp_path, after_copy=change)
    result = coordinator.deliver("保留完整文字", start_target=None, session_id="focus-race")
    assert state["pastes"] == 0
    assert result.clipboard_verified
    assert result.reason == "target_changed"
    assert (tmp_path / "pending" / "focus-race.json").is_file()


def test_dispatch_alone_is_never_confirmed_insertion(tmp_path):
    coordinator, state = _coordinator(tmp_path)
    result = coordinator.deliver("已发送不等于已输入", start_target=None, session_id="unverified")
    assert state["pastes"] == 1
    assert result.paste_dispatched
    assert result.landed_confirmed is False
    assert result.output_status == "clipboard_verified_paste_dispatched"


def test_clipboard_competition_after_readback_never_pastes_other_text(tmp_path):
    coordinator, state = _coordinator(tmp_path)
    reads = 0

    def read():
        nonlocal reads
        reads += 1
        return state["text"] if reads == 1 else "另一个程序的新内容"

    coordinator.clipboard._paste = read
    result = coordinator.deliver("我的文字", start_target=None, session_id="clipboard-race")
    assert state["pastes"] == 0
    assert result.reason == "clipboard_changed"
    assert not result.clipboard_verified
    assert result.recovery_saved
    assert result.output_status == "recovery_saved_clipboard_unavailable"
    assert (tmp_path / "pending" / "clipboard-race.json").is_file()


def test_focus_change_while_transcribing_preserves_stop_target(tmp_path):
    from delivery import TargetSnapshot

    coordinator, state = _coordinator(tmp_path)
    stop = state["target"]
    state["target"] = TargetSnapshot(303, 404, "other", True, True, True)
    result = coordinator.deliver("停止时的文字", start_target=None, stop_target=stop,
                                 session_id="transcription-focus-race")
    assert state["pastes"] == 0
    assert result.reason == "target_changed"


@pytest.mark.parametrize("reason", ["password", "disabled", "read_only"])
def test_positive_nonwritable_evidence_blocks_paste(reason):
    from delivery import TargetSnapshot

    target = TargetSnapshot(101, 202, "edit", False, True, True,
                            rejection_reason=reason)
    assert not target.paste_decision_from(None).allowed
    assert target.paste_decision_from(None).reason == reason


def test_history_keeps_confirmation_separate_from_dispatch(tmp_path):
    from history_store import HistoryStore

    history = HistoryStore(tmp_path / "history.jsonl")
    history.append(corrected_text="终稿", paste_dispatched=True, landed_confirmed=False)
    assert history.read_recent(1)[0]["landed_confirmed"] is False


def test_unknown_integrity_is_reported_separately_from_higher_integrity():
    from delivery import TargetSnapshot

    unknown = TargetSnapshot(101, 202, "edit", True, None, True)
    assert unknown.paste_decision_from(None).reason == "target_integrity_unknown"


@pytest.mark.parametrize("changed", [
    {"document_id": 2}, {"selection_start": 4}, {"selection_end": 7},
    {"document_length": 20},
])
def test_same_window_editor_changes_do_not_receive_stale_dictation(changed):
    from dataclasses import replace
    from delivery import TargetSnapshot

    stop = TargetSnapshot(101, 202, "editor", True, True, True,
                          document_id=1, selection_start=3, selection_end=3,
                          document_length=10)
    assert not replace(stop, **changed).same_input_context(stop)
    assert replace(stop).same_input_context(stop)


def _slow_reading_coordinator(tmp_path, foreground, recent=()):
    from delivery import DeliveryCoordinator, TargetSnapshot, VerifiedClipboard

    state = {"text": "", "pastes": 0}

    def copy(text):
        state["text"] = text

    def dispatch():
        state["pastes"] += 1
        return True

    unread = TargetSnapshot(None, None, "", False, False, False)  # UIA missed its deadline
    coordinator = DeliveryCoordinator(
        clipboard=VerifiedClipboard(copy=copy, paste=lambda: state["text"],
                                    retry_delays=(0.0,)),
        inspect_target=lambda: unread, dispatch_paste=dispatch,
        ledger_dir=tmp_path / "pending",
        inspect_foreground=foreground,
        recent_targets=lambda: recent,
    )
    return coordinator, state


def test_slow_focus_reading_in_same_window_still_pastes(tmp_path):
    """Long browser page + busy CPU: a missed UIA deadline is not a focus change."""
    from delivery import TargetSnapshot

    window = TargetSnapshot(101, 202, "", False, True, True, provider="win32",
                            focus_window_handle=303)
    coordinator, state = _slow_reading_coordinator(tmp_path, lambda: window)
    result = coordinator.deliver("长页面也要上屏", start_target=None, stop_target=window,
                                 session_id="slow-reading")
    assert state["pastes"] == 1
    assert result.paste_dispatched


def test_slow_focus_reading_after_window_switch_never_pastes(tmp_path):
    from delivery import TargetSnapshot

    stop = TargetSnapshot(101, 202, "", False, True, True, provider="win32",
                          focus_window_handle=303)
    moved = TargetSnapshot(404, 505, "", False, True, True, provider="win32",
                           focus_window_handle=606)
    coordinator, state = _slow_reading_coordinator(tmp_path, lambda: moved)
    result = coordinator.deliver("别贴错窗口", start_target=None, stop_target=stop,
                                 session_id="slow-reading-moved")
    assert state["pastes"] == 0
    assert result.reason == "target_changed"


def test_slow_focus_reading_keeps_fail_closed_without_window_snapshot(tmp_path):
    from delivery import TargetSnapshot

    stop = TargetSnapshot(101, 202, "", False, True, True, provider="win32")
    coordinator, state = _slow_reading_coordinator(tmp_path, None)
    result = coordinator.deliver("没有窗口快照", start_target=None, stop_target=stop,
                                 session_id="slow-reading-none")
    assert state["pastes"] == 0
    assert result.reason == "target_changed"


@pytest.mark.parametrize("uia_reading", [
    {"rejection_reason": "password"},
    {"rejection_reason": "own_process"},
    {"ime_composing": True},
])
def test_slow_focus_reading_keeps_refusals_only_uia_can_see(tmp_path, uia_reading):
    """A password box on a heavy page stays refused even when UIA times out at delivery."""
    from dataclasses import replace
    from delivery import TargetSnapshot

    window = TargetSnapshot(101, 202, "", False, True, True, provider="win32",
                            focus_window_handle=303)
    recorded = replace(TargetSnapshot(101, 202, "uia:EditControl:runtime:1", False, True, True,
                                      provider="uia", focus_window_handle=303), **uia_reading)
    coordinator, state = _slow_reading_coordinator(tmp_path, lambda: window, recent=(recorded,))
    result = coordinator.deliver("不要进密码框", start_target=None, stop_target=window,
                                 session_id="slow-reading-refusal")
    assert state["pastes"] == 0
    assert not result.paste_dispatched


def test_slow_focus_reading_ignores_refusal_from_another_window(tmp_path):
    from delivery import TargetSnapshot

    window = TargetSnapshot(101, 202, "", False, True, True, provider="win32",
                            focus_window_handle=303)
    elsewhere = TargetSnapshot(909, 808, "uia:EditControl:runtime:2", False, True, True,
                               provider="uia", rejection_reason="password")
    coordinator, state = _slow_reading_coordinator(tmp_path, lambda: window, recent=(elsewhere,))
    coordinator.deliver("别的窗口的密码框不相干", start_target=None, stop_target=window,
                        session_id="slow-reading-other")
    assert state["pastes"] == 1


def test_slow_focus_reading_goes_through_checked_dispatch(tmp_path):
    from delivery import PasteDispatchResult, TargetSnapshot

    window = TargetSnapshot(101, 202, "", False, True, True, provider="win32",
                            focus_window_handle=303)
    coordinator, state = _slow_reading_coordinator(tmp_path, lambda: window)
    seen = []

    def checked(target, text):
        seen.append(target)
        return PasteDispatchResult(True, "paste_dispatched")

    coordinator.dispatch_checked_paste = checked
    result = coordinator.deliver("走带守卫的粘贴", start_target=None, stop_target=window,
                                 session_id="slow-reading-checked")
    assert result.paste_dispatched
    assert seen and seen[0].same_input_context(window)
