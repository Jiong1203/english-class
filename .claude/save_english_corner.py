#!/usr/bin/env python3
"""
Stop hook: Extract "English Corner" sections from session transcript
and append to a dated markdown file under english-class/src/.
Runs globally across all Claude projects.

Every invocation saves *every* English Corner in the session that has not
been saved yet, keyed by the assistant message's UUID. Saving only the
latest one was lossy: when the hook fired before the final assistant
message reached the transcript (or did not fire at all, e.g. an
interrupted turn), that corner was skipped and then shadowed forever by
the next one. Now a missed corner is picked up by the next invocation.

Safeguards against re-dumping history:
  * a UUID saved under any session is never saved again (forked/resumed
    sessions copy earlier messages into a new transcript);
  * for a session seen for the first time, corners older than
    NEW_SESSION_WINDOW are ignored.

Each machine appends to its own English_YYYYMMDD.<machine>.md, with the
machine label read from .claude/machine_id (gitignored, auto-created). Two
machines therefore never touch the same file, so syncing through git never
conflicts. index.json / entries.json are derived and gitignored.

Errors are written to .claude/hook_error.log, because the hook command
discards stderr.
"""

import json
import os
import re
import secrets
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path


HERE = Path(__file__).resolve().parent
OUTPUT_DIR = HERE.parent / "src"
STATE_FILE = HERE / "save_state.json"
LOCK_FILE = HERE / "save_state.lock"
ERROR_LOG = HERE / "hook_error.log"
MACHINE_FILE = HERE / "machine_id"
MACHINE_RE = re.compile(r"^[a-z0-9-]{1,32}$")
CORNER_RE = re.compile(r"\*\*English Corner:\*\*([\s\S]+)$")

# The Stop hook can run before the turn's last assistant message is flushed
# to the transcript. When nothing new is found, re-read a few times.
RETRY_DELAYS = (0.5, 1.0, 1.5)
NEW_SESSION_WINDOW = timedelta(hours=6)
STATE_RETENTION = timedelta(days=60)
LOCK_TIMEOUT = 10.0
LOCK_STALE = 60.0


def machine_id() -> str:
    """Short per-machine label used in daily filenames.

    Rename it by editing .claude/machine_id (lowercase letters, digits, '-').
    A random label is generated on first run so no hostname or account name
    ever ends up in the public repo.
    """
    try:
        label = MACHINE_FILE.read_text(encoding="utf-8").strip().lower()
        if MACHINE_RE.match(label):
            return label
    except OSError:
        pass
    label = f"pc-{secrets.token_hex(2)}"
    MACHINE_FILE.write_text(label + "\n", encoding="utf-8")
    return label


def find_transcript(session_id: str) -> Path | None:
    projects_dir = Path.home() / ".claude" / "projects"
    if not projects_dir.exists():
        return None
    for transcript in projects_dir.glob(f"*/{session_id}.jsonl"):
        return transcript
    return None


def parse_time(value: str) -> datetime | None:
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def extract_corners(transcript_path: Path) -> list[tuple[str, datetime | None, str]]:
    """Return (uuid, timestamp, corner_text) for every assistant message
    that contains an English Corner block, in transcript order."""
    corners: list[tuple[str, datetime | None, str]] = []
    seen: set[str] = set()
    with open(transcript_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue  # possibly a half-written last line

            if entry.get("type") != "assistant":
                continue
            uuid = entry.get("uuid", "")
            if not uuid or uuid in seen:
                continue

            content = entry.get("message", {}).get("content", [])
            if not isinstance(content, list):
                continue

            for block in content:
                if not isinstance(block, dict) or block.get("type") != "text":
                    continue
                match = CORNER_RE.search(block.get("text", ""))
                if not match:
                    continue
                seen.add(uuid)
                corners.append((
                    uuid,
                    parse_time(entry.get("timestamp", "")),
                    f"**English Corner:**{match.group(1)}".strip(),
                ))
                break

    return corners


# ---------------------------------------------------------------- state

class StateLock:
    """Cross-process lock so two sessions ending together cannot lose each
    other's state update (a lost update would mean duplicated corners)."""

    def __enter__(self):
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            try:
                fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - LOCK_FILE.stat().st_mtime > LOCK_STALE:
                        LOCK_FILE.unlink()
                        continue
                except OSError:
                    continue
                if time.monotonic() > deadline:
                    raise TimeoutError("save_state.lock is held too long")
                time.sleep(0.1)

    def __exit__(self, *exc):
        try:
            LOCK_FILE.unlink()
        except OSError:
            pass


def load_state() -> dict:
    """State: {session_id: {"saved": [uuid, ...], "updated": iso}}.

    The legacy format {session_id: last_saved_uuid} is still accepted; see
    upgrade_legacy_entry.
    """
    if not STATE_FILE.exists():
        return {}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state: dict) -> None:
    cutoff = datetime.now(timezone.utc) - STATE_RETENTION
    for sid in list(state):
        entry = state[sid]
        if isinstance(entry, dict):
            updated = parse_time(entry.get("updated", ""))
            if updated and updated < cutoff:
                del state[sid]
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def upgrade_legacy_entry(last_uuid: str, corners: list) -> list[str]:
    """Legacy state only kept the last saved uuid; everything up to it was
    saved (or deliberately given up), so treat it all as saved."""
    uuids = [c[0] for c in corners]
    if last_uuid in uuids:
        return uuids[: uuids.index(last_uuid) + 1]
    return uuids


# ---------------------------------------------------------------- output

def save_corners(corners: list[str], session_id: str) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    now = datetime.now()
    date_str = now.strftime("%Y%m%d")
    output_file = OUTPUT_DIR / f"English_{date_str}.{machine_id()}.md"

    is_new = not output_file.exists()
    timestamp = now.strftime("%H:%M:%S")

    with open(output_file, "a", encoding="utf-8") as f:
        if is_new:
            f.write(f"# English Corner — {now.strftime('%Y-%m-%d')}\n\n")
        else:
            f.write("\n---\n\n")

        f.write(f"> Session: `{session_id[:8]}` · {timestamp}\n\n")
        f.write("\n\n---\n\n".join(corners))
        f.write("\n")

    rebuild_entries()


def rebuild_entries() -> None:
    """Regenerate src/index.json and src/entries.json for local preview.

    Imported lazily and stdout-silenced so a parser bug or stray print
    never blocks/contaminates the Stop hook.
    """
    import contextlib
    import io
    try:
        sys.path.insert(0, str(HERE))
        import build_entries  # noqa: WPS433 (intentional lazy import)
        with contextlib.redirect_stdout(io.StringIO()):
            build_entries.main()
    except Exception:
        log_error()


def log_error() -> None:
    try:
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(f"--- {datetime.now().isoformat(timespec='seconds')}\n")
            f.write(traceback.format_exc())
    except Exception:
        pass


# ---------------------------------------------------------------- main

def pending_corners(session_id: str, transcript: Path, state: dict):
    """Return (all_corners, saved_uuids, unsaved_corners) for this session."""
    corners = extract_corners(transcript)

    entry = state.get(session_id)
    if isinstance(entry, str):
        saved = upgrade_legacy_entry(entry, corners)
    elif isinstance(entry, dict):
        saved = list(entry.get("saved", []))
    else:
        saved = []

    saved_anywhere = set(saved)
    for other in state.values():
        if isinstance(other, dict):
            saved_anywhere.update(other.get("saved", []))
        elif isinstance(other, str):
            saved_anywhere.add(other)

    cutoff = None
    if entry is None:
        cutoff = datetime.now(timezone.utc) - NEW_SESSION_WINDOW

    unsaved = []
    for uuid, ts, text in corners:
        if uuid in saved_anywhere:
            continue
        if cutoff is not None and ts is not None and ts < cutoff:
            saved.append(uuid)  # too old for a new session: never save it
            continue
        unsaved.append((uuid, text))
    return corners, saved, unsaved


def run(session_id: str) -> None:
    transcript = find_transcript(session_id)
    if not transcript:
        return

    for delay in (0.0, *RETRY_DELAYS):
        if delay:
            time.sleep(delay)
        with StateLock():
            state = load_state()
            _, saved, unsaved = pending_corners(session_id, transcript, state)
            if unsaved:
                save_corners([text for _, text in unsaved], session_id)
                saved.extend(uuid for uuid, _ in unsaved)
            if unsaved or not isinstance(state.get(session_id), dict):
                state[session_id] = {
                    "saved": saved,
                    "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }
                save_state(state)
            if unsaved:
                return


def main():
    try:
        hook_data = json.loads(sys.stdin.read())
        session_id = hook_data.get("session_id", "")
    except Exception:
        sys.exit(0)

    if not session_id:
        sys.exit(0)

    try:
        run(session_id)
    except Exception:
        log_error()
    sys.exit(0)


if __name__ == "__main__":
    main()
