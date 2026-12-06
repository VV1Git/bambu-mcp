"""Wrapper around Bambu Studio's command-line mode.

Each run happens in its own temporary folder (the CLI writes result.json into its working
directory), and only ever reads/writes files we pass it. A second headless process does not
touch the Bambu Studio window you have open, or its saved settings.
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from .debuglog import log as log_mod, setup as _log_setup

_log_setup()

BAMBU = Path("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio")


class SlicerError(RuntimeError):
    pass


def run_cli(args: list[str], timeout: int = 900) -> dict:
    if not BAMBU.exists():
        raise SlicerError(f"Bambu Studio not found at {BAMBU}")
    with tempfile.TemporaryDirectory(prefix="bambu_mcp_") as tmp:
        p = subprocess.run([str(BAMBU), *args], cwd=tmp, capture_output=True, text=True, timeout=timeout)
        result = {}
        rj = Path(tmp) / "result.json"
        if rj.exists():
            try:
                result = json.loads(rj.read_text())
            except Exception:
                pass
        log = (p.stdout or "") + (p.stderr or "")
        if p.returncode != 0:
            errs = [l for l in log.splitlines() if "error" in l.lower()][-6:]
            msg = result.get("error_string") or "\n".join(errs) or log[-800:]
            raise SlicerError(f"Bambu Studio CLI failed (code {p.returncode}): {msg}")
        # Keep the tail where it is useful -- the debug log -- rather than on a dict no caller reads.
        log_mod.getChild("cli").debug("args=%s rc=%s tail=%s", args[:3], p.returncode, log[-1500:])
        return result


def create_project(mesh_paths: list[Path], machine: Path, process: Path, filaments: list[Path], out: Path,
                   arrange: bool = True, orient: bool = False) -> Path:
    args = ["--load-settings", f"{machine};{process}", "--load-filaments", ";".join(str(f) for f in filaments)]
    if arrange:
        args += ["--arrange", "1"]
    if orient:
        args += ["--orient", "1"]
    args += ["--export-3mf", str(out), *[str(m) for m in mesh_paths]]
    run_cli(args)
    return out


def transform_project(project: Path, out: Path, arrange: bool = False, orient: bool = False) -> Path:
    args = []
    if arrange:
        args += ["--arrange", "1"]
    if orient:
        args += ["--orient", "1"]
    args += ["--export-3mf", str(out), str(project)]
    run_cli(args)
    return out


def slice_project(project: Path, out: Path, plate: int = 0) -> dict:
    """Slice (plate 0 = all plates) into a .gcode.3mf and summarise the result."""
    args = ["--slice", str(plate), "--export-3mf", str(out), str(project)]
    res = run_cli(args)
    summary = summarize_sliced(out)
    summary["cli"] = {k: v for k, v in res.items() if k in ("error_string", "return_code")}
    return summary


def summarize_sliced(path: Path) -> dict:
    out = {"file": str(path), "plates": []}
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        if "Metadata/slice_info.config" not in names:
            return out
        root = ET.fromstring(z.read("Metadata/slice_info.config"))
        for pl in root.findall("plate"):
            md = {m.get("key"): m.get("value") for m in pl.findall("metadata")}
            idx = md.get("index")
            secs = int(float(md.get("prediction") or 0))
            info = {
                "plate": int(idx) if idx else None,
                "print_time": _hms(secs),
                "print_time_seconds": secs,
                "filament_grams": float(md.get("weight") or 0),
                "supports_generated": md.get("support_used") == "true",
                "objects": [o.get("name") for o in pl.findall("object")],
                "filaments": [{"type": f.get("type"), "color": f.get("color"), "grams": float(f.get("used_g") or 0),
                               "meters": float(f.get("used_m") or 0)} for f in pl.findall("filament")],
                "warnings": [{"msg": w.get("msg"), "level": w.get("level")} for w in pl.findall("warning")],
                "objects_outside_bed": md.get("outside") == "true",
            }
            gname = f"Metadata/plate_{idx}.gcode"
            if gname in names:
                g = z.read(gname).decode(errors="ignore")
                m = re.search(r"total layer number: (\d+)", g[:6000])
                if m:
                    info["layers"] = int(m.group(1))
                # slice_info's support flag is unreliable; count actual support extrusion instead
                info["supports_generated"] = "; FEATURE: Support" in g
                info["support_layers"] = g.count("; FEATURE: Support\n")
            out["plates"].append(info)
    return out


def _hms(s: int) -> str:
    h, rem = divmod(s, 3600)
    m, _ = divmod(rem, 60)
    return f"{h}h {m}m" if h else f"{m}m"


def copy_thumbnail(sliced: Path, plate: int, dest: Path) -> Path | None:
    with zipfile.ZipFile(sliced) as z:
        name = f"Metadata/plate_{plate}.png"
        if name in z.namelist():
            dest.write_bytes(z.read(name))
            return dest
    return None


def studio_gui_instances() -> list[tuple[int, str | None]]:
    """Open Bambu Studio windows (not our headless slicing runs): (pid, file it was started with or None)."""
    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    found: list[tuple[int, str | None]] = []
    for line in out.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if not cmd.startswith(str(BAMBU)) or not pid.isdigit():
            continue
        rest = cmd[len(str(BAMBU)):].strip()
        if rest.startswith("--"):
            continue
        found.append((int(pid), rest or None))
    return found


def studio_is_running() -> bool:
    return bool(studio_gui_instances())


# ---------------------------------------------------------------- open in the running Studio
# Loads a file into the Studio window that is already open, instead of letting macOS/Studio spawn a
# brand-new app instance for every file (which used to pile up many windows, each with a stale slice).
#
# It drives Studio's own File > Open Project... dialog. The delicate parts, and how each is handled:
#   * "is something in the way?" is decided by whether File > Open Project... is ENABLED, not by guessing
#     from window subroles. A firmware notice, the account window or a Preferences window are AXDialogs the
#     user can leave sitting open, and none of them stops the File menu; a genuinely app-modal prompt
#     disables the whole menu. The menu is the app's own answer, so we ask it.
#   * the file chooser itself is an AXDialog named "Open" -- OUR dialog, not a question for the user. A
#     leftover one from an earlier attempt is reused (while it is up, Open Project... is disabled, so
#     reuse is the only way through), and its own "Go to the folder" sheet is never mistaken for a prompt.
#   * a real question (Studio's "save changes?") can appear before the chooser or after the file is picked.
#     Either way it is left for the user -- nothing is ever answered for them -- and its actual title is
#     reported so the message can name it.
#   * keystrokes go to whatever app is frontmost SYSTEM-wide, so frontmost is waited for and re-checked
#     immediately before typing rather than assumed after a flat delay.
#   * success is confirmed by the main window's title becoming the project we asked for, not by the chooser
#     merely closing: Studio puts the save prompt up AFTER accepting the path, so "the chooser closed" used
#     to be reported as a successful load when nothing had loaded.
_LOAD_SCRIPT = r'''
-- "" = clear | "open_panel" = our file chooser | "modal:<title>" = a prompt that holds the app
-- A dialog the user can leave open (not AXMain) is NOT treated as blocking; the File menu decides that.
on dialogState(p)
  tell application "System Events"
    repeat with w in (windows of p)
      set nm to ""
      try
        set nm to name of w
      end try
      set sr to ""
      try
        set sr to subrole of w
      end try
      set isDlg to (sr is "AXDialog" or sr is "AXSystemDialog")
      -- our own chooser, checked BEFORE its sheets: its "Go to the folder" sheet is not a user prompt
      if isDlg and nm is "Open" then return "open_panel"
      try
        if (count of sheets of w) > 0 then
          set sn to ""
          try
            set sn to name of item 1 of (sheets of w)
          end try
          if sn is "" then set sn to "a prompt on " & nm
          return "modal:" & sn
        end if
      end try
      if isDlg then
        set isMain to false
        try
          set isMain to (value of attribute "AXMain" of w) as boolean
        end try
        if isMain then
          if nm is "" then set nm to "an unnamed dialog"
          return "modal:" & nm
        end if
      end if
    end repeat
  end tell
  return ""
end dialogState

-- Title of the biggest ordinary window: Studio names it after the loaded project.
on mainTitle(p)
  tell application "System Events"
    set best to ""
    set bestArea to -1
    repeat with w in (windows of p)
      set sr to ""
      try
        set sr to subrole of w
      end try
      if sr is not "AXDialog" and sr is not "AXSystemDialog" then
        try
          set sz to size of w
          set a to (item 1 of sz) * (item 2 of sz)
          if a > bestArea then
            set bestArea to a
            set best to name of w
          end if
        end try
      end if
    end repeat
    return best
  end tell
end mainTitle

on openItem(p)
  tell application "System Events"
    return menu item "Open Project..." of menu 1 of menu bar item "File" of menu bar 1 of p
  end tell
end openItem

on run argv
  set thePid to (item 1 of argv) as integer
  set filePath to item 2 of argv
  set wantTitle to item 3 of argv
  set fastPath to (item 4 of argv) is "1"
  tell application "System Events"
    set p to first process whose unix id is thePid

    -- Already showing the project we were asked to open? Just bring it forward. Only when the title is
    -- distinctive enough to identify a project (an unsliced project.3mf is titled "project" for every one).
    if fastPath and ((my mainTitle(p)) contains wantTitle) then
      set frontmost of p to true
      return "already_open:" & (my mainTitle(p))
    end if

    set dlg to my dialogState(p)

    -- Bring Studio forward and WAIT for it: every keystroke below goes to the system-frontmost app.
    set frontmost of p to true
    repeat 20 times
      if frontmost of p then exit repeat
      delay 0.1
    end repeat
    if not (frontmost of p) then return "error: Bambu Studio would not come to the front"

    -- Reuse a chooser that is already up (ours, from an earlier attempt); otherwise open one.
    if dlg is not "open_panel" then
      set canOpen to true
      try
        set canOpen to enabled of (my openItem(p))
      end try
      if not canOpen then return "blocked:" & (my dialogState(p))
      try
        click (my openItem(p))
      on error errm
        return "blocked:" & (my dialogState(p)) & " [" & errm & "]"
      end try
      set dlg to "timeout"
      repeat 40 times
        delay 0.2
        set s to my dialogState(p)
        if s is not "" then
          set dlg to s
          exit repeat
        end if
      end repeat
      if dlg starts with "modal:" then return "needs_answer:" & (text 7 thru -1 of dlg)
      if dlg is not "open_panel" then return "error: the Open dialog never appeared (Studio may be busy)"
    end if

    if not (frontmost of p) then return "error: Bambu Studio lost focus before the path could be entered"

    -- Open the chooser's "Go to the folder" sheet and WAIT for it, rather than typing into thin air.
    keystroke "g" using {command down, shift down}
    set sheetUp to false
    repeat 30 times
      try
        if (count of sheets of (first window of p whose subrole is "AXDialog")) > 0 then
          set sheetUp to true
          exit repeat
        end if
      end try
      delay 0.1
    end repeat
    if not sheetUp then return "error: the chooser's Go-to-folder field never appeared"

    keystroke filePath
    delay 0.4
    key code 36
    delay 0.7
    if (my dialogState(p)) is "open_panel" then key code 36

    -- Confirm the project really loaded. A prompt here (typically "save changes?") means it did NOT.
    repeat 80 times
      delay 0.25
      set s to my dialogState(p)
      if s starts with "modal:" then return "needs_answer:" & (text 7 thru -1 of s)
      if s is "" and ((my mainTitle(p)) contains wantTitle) then return "loaded:" & (my mainTitle(p))
    end repeat

    set s to my dialogState(p)
    if s is "open_panel" then return "error: the Open dialog did not accept the path"
    return "error: Studio did not load the project (window still says " & (my mainTitle(p)) & ")"
  end tell
end run
'''


def _expected_title(path: Path) -> tuple[str, bool]:
    """What Studio will title the window once `path` is loaded, and whether that title actually identifies
    this project. A sliced "Foo.gcode.3mf" shows as "Foo.gcode" -- distinctive. But every workspace project
    is stored as <project>/project.3mf, so an unsliced hand-off is titled just "project" for all of them:
    good enough to confirm a load we just performed, useless for deciding a window is *already* the right
    one, so the already-open fast path is switched off for it."""
    name = path.name[:-4] if path.name.endswith(".3mf") else path.name
    return name[:40], name != "project"


def _frontmost_pid() -> int:
    r = subprocess.run(["osascript", "-e",
                        'tell application "System Events" to get unix id of '
                        '(first process whose frontmost is true)'],
                       capture_output=True, text=True)
    out = r.stdout.strip()
    return int(out) if out.isdigit() else 0


def _load_in_running_studio(pid: int, path: Path) -> str:
    want, fast = _expected_title(path)
    try:
        r = subprocess.run(["osascript", "-", str(pid), str(path), want, "1" if fast else "0"],
                           input=_LOAD_SCRIPT, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        log_mod.getChild("open_in_studio").warning("pid=%s path=%s TIMED OUT", pid, path)
        return "error: timed out driving Bambu Studio"
    log_mod.getChild("open_in_studio").info("pid=%s path=%s want=%r fast=%s rc=%s out=%r err=%r",
                                        pid, path, want, fast, r.returncode, r.stdout.strip(),
                                        r.stderr.strip()[-400:])
    if r.returncode != 0:
        tail = (r.stderr.strip().splitlines() or ["osascript failed"])[-1]
        if "-25211" in tail or "assistive" in tail or "-1719" in tail:
            return ("error: macOS is blocking automation of Bambu Studio -- allow it under System "
                    "Settings > Privacy & Security > Accessibility")
        return "error: " + tail
    return r.stdout.strip()


def open_in_studio(path: Path) -> tuple[str, str]:
    """Open `path` in Bambu Studio without ever creating a second Studio instance. (On macOS, Studio starts
    a brand-new app instance for every file it is asked to open while a project is loaded, which used to
    pile up many windows.)

    Returns (status, detail):
      'opened'       no Studio was running; launched it with the file
      'already_open' that project is already the one on screen; brought it forward
      'loaded'       loaded into the running Studio (detail = the window title it now shows)
      'needs_answer' Studio is asking the user something (detail = the real prompt's title); nothing was
                     answered for them and the file was NOT loaded
      'blocked'      Studio would not accept File > Open Project right now (detail = what is in the way)
      'revealed'     Studio could not be driven at all (detail = why); the file is selected in Finder
    """
    running = studio_gui_instances()
    if not running:
        subprocess.run(["open", "-a", "BambuStudio", str(path)], check=True)
        return "opened", ""

    # Drive the copy the user is actually looking at; else one started with this file; else the oldest.
    pids = [p for p, _ in running]
    front = _frontmost_pid()
    pid = front if front in pids else next((p for p, f in running if f == str(path)), running[0][0])

    result = _load_in_running_studio(pid, path)
    status, _, detail = result.partition(":")
    log_mod.getChild("open_in_studio").info("instances=%d pid=%d status=%s detail=%r",
                                        len(running), pid, status, detail)
    if status in ("loaded", "already_open", "needs_answer", "blocked"):
        if len(running) > 1:
            detail = (detail + " | " if detail else "") + \
                     f"{len(running)} Bambu Studio windows are open; make sure you press Print in this one"
        return status, detail

    subprocess.run(["open", "-R", str(path)], check=True)
    return "revealed", result.removeprefix("error: ")
