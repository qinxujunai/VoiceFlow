"""Verified clipboard-first delivery with conservative paste dispatch."""

from __future__ import annotations

import os
import logging
import time
import uuid
from pathlib import Path

import pyperclip
import yaml

from delivery import (
    DeliveryCoordinator,
    DeliveryResult,
    FocusMonitor,
    TargetSnapshot,
    VerifiedClipboard,
    inspect_current_target,
    inspect_foreground_target,
    PasteDispatchResult,
    dispatch_windows_paste,
)
from platform_utils import paste_modifier


logger = logging.getLogger("voiceflow.delivery")


class OutputHandler:
    """Store text first, verify it, then dispatch paste only to a stable target."""

    def __init__(
        self,
        config_path=None,
        base_dir=None,
        overlay=None,
        focus_monitor=None,
    ):
        if config_path is None:
            config_path = os.path.join(
                os.path.dirname(os.path.dirname(__file__)),
                "config.yaml",
            )
        with open(config_path, "r", encoding="utf-8") as stream:
            config = yaml.safe_load(stream)

        out_cfg = config.get("output", {})
        self.auto_space = bool(out_cfg.get("auto_space", False))
        self.auto_period = bool(out_cfg.get("auto_period", False))
        self.base_dir = Path(
            base_dir
            or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        self.history_file = str(self.base_dir / "logs" / "history.txt")
        self.overlay = overlay
        self.last_text = ""
        self._focus_monitor = focus_monitor or FocusMonitor(
            inspector=inspect_current_target,
        )
        warmup = getattr(self._focus_monitor, "warmup", None)
        if warmup is not None:
            warmup()
        self._coordinator = DeliveryCoordinator(
            clipboard=VerifiedClipboard(copy=pyperclip.copy, paste=pyperclip.paste),
            inspect_target=lambda: self._focus_monitor.observe().snapshot,
            dispatch_paste=self._dispatch_paste,
            ledger_dir=self.base_dir / "delivery-pending",
            dispatch_checked_paste=self._dispatch_checked_paste,
            verify_insertion=self._verify_insertion,
            inspect_foreground=inspect_foreground_target,
            recent_targets=self._recent_targets,
        )

    def _recent_targets(self) -> tuple[TargetSnapshot, ...]:
        trace = getattr(self._focus_monitor, "trace", None)
        if trace is None:
            return ()
        return tuple(observation.snapshot for observation in trace())

    def capture_target(self, *, wait: bool = True) -> TargetSnapshot:
        if wait:
            return self._focus_monitor.start_tracking().snapshot
        return self._focus_monitor.start_tracking(wait=False).snapshot

    def capture_stop_target(self) -> TargetSnapshot:
        return inspect_foreground_target()

    def deliver(
        self,
        text,
        *,
        start_target: TargetSnapshot | None,
        session_id: str,
        allow_paste: bool = True,
        stop_target: TargetSnapshot | None = None,
    ) -> DeliveryResult:
        prepared = self._prepare_text(text)
        self.last_text = prepared
        try:
            result = self._coordinator.deliver(
                prepared,
                start_target=start_target,
                session_id=session_id,
                allow_paste=allow_paste,
                stop_target=stop_target,
            )
            self._log_focus_trace(session_id)
            return result
        finally:
            self._focus_monitor.stop_tracking()

    def cancel_target_tracking(self):
        self._focus_monitor.stop_tracking()

    def shutdown(self):
        self._focus_monitor.shutdown()

    def _log_focus_trace(self, session_id):
        trace_reader = getattr(self._focus_monitor, "trace", None)
        if trace_reader is None:
            return
        trace = trace_reader()
        if not trace:
            return
        classifications = ",".join(
            observation.classification.value for observation in trace[-16:]
        )
        controls = ",".join(
            observation.control_type or "unknown" for observation in trace[-16:]
        )
        last = trace[-1]
        logger.info(
            "delivery focus trace session=%s samples=%s classes=%s controls=%s "
            "stop_pid=%s stop_window=%s",
            session_id,
            len(trace),
            classifications,
            controls,
            last.process_id,
            last.window_handle,
        )

    def output(self, text, *, start_target=None, session_id=None):
        if not text:
            return "empty"
        delivery_id = session_id or f"legacy-{uuid.uuid4().hex}"
        result = self.deliver(
            text,
            start_target=start_target or self.capture_target(),
            session_id=delivery_id,
        )
        if result.clipboard_verified:
            self.acknowledge_delivery(delivery_id)
        return result.output_status

    def copy_only(self, text, *, session_id=None):
        if not text:
            return "empty"
        delivery_id = session_id or f"copy-{uuid.uuid4().hex}"
        result = self.deliver(
            text,
            start_target=None,
            session_id=delivery_id,
            allow_paste=False,
        )
        if result.clipboard_verified:
            self.acknowledge_delivery(delivery_id)
        return result.output_status

    def acknowledge_delivery(self, session_id):
        return self._coordinator.acknowledge(str(session_id))

    def clear_pending(self, *, session_ids=None, text=None):
        return self._coordinator.clear_pending(session_ids=session_ids, text=text)

    def recover_pending(self):
        return self._coordinator.recover_pending_to_clipboard()

    def repeat_last(self):
        if not self.last_text:
            return "empty"
        return self.copy_only(self.last_text)

    def _prepare_text(self, text):
        return str(text)

    def _dispatch_paste(self) -> bool:
        if os.name == "nt":
            raise RuntimeError("Windows paste requires the checked delivery path")
        # Import only when delivery needs it. PyAutoGUI changes process DPI
        # awareness at import time, which otherwise races Qt's per-monitor setup.
        import pyautogui

        pyautogui.PAUSE = 0.01
        pyautogui.FAILSAFE = False
        pyautogui.hotkey(paste_modifier(), "v")
        return True

    def _dispatch_checked_paste(self, target, text) -> PasteDispatchResult:
        if os.name != "nt":
            return PasteDispatchResult(self._dispatch_paste(), "paste_dispatched")
        terminal_class = target.foreground_class.casefold()
        terminal = terminal_class in {"cascadia_hosting_window_class", "consolewindowclass"}
        if terminal and any(character in text for character in "\r\n\u2028\u2029"):
            return PasteDispatchResult(False, "terminal_multiline")
        return dispatch_windows_paste(
            terminal=terminal_class == "cascadia_hosting_window_class",
            guard=lambda: (
                inspect_foreground_target().same_input_context(target)
                and self._coordinator.clipboard.still_contains(text)
            ),
        )

    def _verify_insertion(self, target, text) -> bool:
        verify = getattr(self._focus_monitor, "verify_insertion", None)
        return verify(target, text) if verify is not None else False

    def _paste(self, text):
        """Compatibility wrapper; status still means dispatched, never landed."""
        target = self.capture_target()
        return self.deliver(
            text,
            start_target=target,
            session_id=f"legacy-{uuid.uuid4().hex}",
        ).paste_dispatched

    def _fallback(self, text):
        """Persist legacy callers without claiming clipboard success."""
        path = Path(self.history_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"[{timestamp}] {text}\n")
        return False
