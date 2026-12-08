"""Measure whether dictated text really lands in common Windows input boxes.

Runs the same delivery path as the app (OutputHandler: start target, stop
target, delivery decision, paste) against Notepad and browser input boxes,
then reads the text back from the target. Windows only; used by
.github/workflows/paste-probe.yml on a GitHub-hosted runner.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

PAGE = """<!doctype html><meta charset="utf-8"><title>VF-READY</title>
<body style="margin:0">
<script>
const kind = location.hash.slice(1);
let box;
if (kind === "heavy") {
  // Like a long AI chat page: tens of thousands of nodes above the input box.
  const log = document.createElement("div");
  for (let i = 0; i < 4000; i++) {
    const item = document.createElement("article");
    item.innerHTML = "<h3>Message " + i + "</h3><p>" + "lorem ipsum dolor sit amet ".repeat(8) +
      "</p><ul><li><a href='#'>copy</a></li><li><button>retry</button></li></ul>";
    log.appendChild(item);
  }
  document.body.appendChild(log);
}
if (kind === "rich" || kind === "heavy") {
  box = document.createElement("div");
  box.contentEditable = "true";
  box.setAttribute("role", "textbox");
} else {
  box = document.createElement("textarea");
}
box.style.cssText = kind === "heavy" ? "position:fixed;inset:0;background:#fff;font-size:20px" : "width:100vw;height:100vh;font-size:20px;border:0";
document.body.appendChild(box);
const read = () => box.value !== undefined ? box.value : box.innerText;
const sync = () => { document.title = "VF:" + read().trim(); };
box.addEventListener("input", sync);
setInterval(sync, 100);
setTimeout(() => box.focus(), 50);
</script>"""

user32 = ctypes.windll.user32 if sys.platform == "win32" else None


def window_title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return buffer.value


def find_window(predicate, timeout=45.0) -> int:
    found = []
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def visit(hwnd, _):
        if user32.IsWindowVisible(hwnd) and predicate(window_title(hwnd)):
            found.append(int(hwnd))
            return False
        return True

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found.clear()
        user32.EnumWindows(proc(visit), 0)
        if found:
            return found[0]
        time.sleep(0.2)
    return 0


def bring_to_front_and_click(hwnd: int):
    import uiautomation as auto

    control = auto.ControlFromHandle(hwnd)
    control.SetActive()
    time.sleep(0.3)
    rect = control.BoundingRectangle
    auto.Click((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
    time.sleep(0.5)


def notepad_text(hwnd: int) -> str:
    import uiautomation as auto

    window = auto.ControlFromHandle(hwnd)
    for control, _depth in auto.WalkControl(window, maxDepth=8):
        if control.ControlTypeName in {"EditControl", "DocumentControl"}:
            try:
                pattern = control.GetValuePattern()
                if pattern is not None:
                    return pattern.Value
            except Exception:
                pass
            try:
                return control.GetTextPattern().DocumentRange.GetText(-1)
            except Exception:
                pass
    return ""


def browser_executable(name: str) -> str:
    candidates = {
        "edge": [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ],
        "chrome": [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ],
    }[name]
    return next((path for path in candidates if os.path.exists(path)), "")


def _burn(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        pass


def run_case(handler, name, launch, readback, settle=0.4, load=False):
    text = f"VoiceFlow 上屏测试 {uuid.uuid4().hex[:6]}"
    process, hwnd = launch()
    record = {"case": name, "text": text}
    if not hwnd:
        record.update(status="window_not_found")
        return record, process
    bring_to_front_and_click(hwnd)
    started = time.monotonic()
    start_target = handler.capture_target(wait=True)
    record["start_inspect_s"] = round(time.monotonic() - started, 3)
    record["start_provider"] = start_target.provider
    record["start_known"] = start_target.known
    record["start_integrity"] = start_target.integrity_compatible
    record["start_ime"] = start_target.ime_composing
    time.sleep(0.6)  # speaking
    stop_target = handler.capture_stop_target()
    pool = None
    if load:  # recognition keeps every core busy while delivery starts
        import multiprocessing
        pool = multiprocessing.Pool(os.cpu_count() or 4)
        pool.map_async(_burn, [3.0] * (os.cpu_count() or 4))
    time.sleep(settle)  # final recognition
    started = time.monotonic()
    result = handler.deliver(
        text,
        start_target=start_target,
        session_id=f"probe-{uuid.uuid4().hex}",
        stop_target=stop_target,
    )
    record["deliver_s"] = round(time.monotonic() - started, 3)
    if pool is not None:
        pool.terminate()
    record["reason"] = result.reason
    record["paste_dispatched"] = result.paste_dispatched
    landed = ""
    deadline = time.monotonic() + 5.0  # a busy browser may apply the paste late
    while time.monotonic() < deadline:
        landed = readback(hwnd)
        if text in landed:
            break
        time.sleep(0.2)
    record["landed_after_s"] = round(time.monotonic() - started, 2)
    record["landed"] = text in landed
    record["readback_tail"] = landed[-80:]
    return record, process


def main() -> int:
    if sys.platform != "win32":
        print("Windows only")
        return 2
    from output_handler import OutputHandler

    work = Path(tempfile.mkdtemp(prefix="vf-probe-"))
    page = work / "probe.html"
    page.write_text(PAGE, encoding="utf-8")
    handler = OutputHandler(base_dir=work)

    def notepad():
        process = subprocess.Popen(["notepad.exe"])
        return process, find_window(lambda title: "Notepad" in title or "记事本" in title)

    def browser(kind, variant):
        def launch():
            exe = browser_executable(kind)
            if not exe:
                return None, 0
            profile = work / f"{kind}-{variant}-profile"
            process = subprocess.Popen([
                exe, "--new-window", "--no-first-run", "--no-default-browser-check",
                "--disable-features=Translate", f"--user-data-dir={profile}",
                page.as_uri() + "#" + variant,
            ])
            return process, find_window(lambda title: title.startswith(("VF-READY", "VF:")))
        return launch

    def title_readback(hwnd):
        title = window_title(hwnd)
        return title[3:].split(" - ")[0] if title.startswith("VF:") else ""

    cases = [("notepad", notepad, notepad_text, False)]
    for kind in ("edge", "chrome"):
        for variant in ("textarea", "rich", "heavy"):
            cases.append((f"{kind}-{variant}", browser(kind, variant), title_readback, False))
        cases.append((f"{kind}-heavy-busy", browser(kind, "heavy"), title_readback, True))
    cases.append(("notepad-busy", notepad, notepad_text, True))

    records = []
    for name, launch, readback, load in cases:
        process = None
        try:
            record, process = run_case(handler, name, launch, readback, load=load)
        except Exception as error:  # keep measuring the other targets
            record = {"case": name, "status": f"error: {error!r}"}
        print(json.dumps(record, ensure_ascii=False), flush=True)
        records.append(record)
        if process is not None:
            process.kill()
            time.sleep(1.0)
    handler.shutdown()
    shutil.rmtree(work, ignore_errors=True)

    out = os.environ.get("PROBE_OUTPUT")
    if out:
        Path(out).write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    failed = [record["case"] for record in records if not record.get("landed")]
    print("NOT LANDED:", failed or "none")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
