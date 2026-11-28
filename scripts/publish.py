#!/usr/bin/env python3
"""Generate dashboard aggregates and publish to Supabase Storage.

    python scripts/publish.py [--force] [--dry-run]
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from supabase_client import upload_json, public_url  # noqa: E402

DATA_DIR = PROJECT_ROOT / "docs" / "data"
STATE_FILE = PROJECT_ROOT / "site-data" / ".publish-state.json"
MANIFEST_NAME = "manifest.json"
# Two publishers exist (crontab */5 publish.py and the collector's own); an
# overlap would race on the track mirror and docs/data. One at a time.
LOCK_FILE = PROJECT_ROOT / "data" / ".publish.lock"


def sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()[:16]


def load_state() -> dict[str, str]:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text("utf-8"))
        except (ValueError, OSError):
            pass
    return {}


def save_state(state: dict[str, str]) -> None:
    try:
        STATE_FILE.write_text(json.dumps(state), "utf-8")
    except OSError as exc:
        print(f"[publish] could not save state: {exc}", flush=True)


def collect_files() -> dict[str, bytes]:
    """Every generated JSON from docs/data/, keyed by bucket path."""
    out: dict[str, bytes] = {}
    for path in sorted(DATA_DIR.rglob("*.json")):
        rel = path.relative_to(DATA_DIR).as_posix()
        if rel == MANIFEST_NAME or rel.startswith("."):
            continue
        out[rel] = path.read_bytes()
    return out


def build_manifest(files: dict[str, bytes]) -> bytes:
    return json.dumps(
        {"generated_at": datetime.now(timezone.utc).isoformat(),
         "files": {name: sha(body) for name, body in files.items()}},
        separators=(",", ":"),
    ).encode("utf-8")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


DETAIL_MAX_CHARS = 800


def _output_tail(*streams: str | bytes | None) -> str:
    """Last lines of generate_data's stdout + stderr, for the failure event.

    generate_data prints DB errors to stdout ("[supabase_db] ... failed: <why>")
    and only the guard message to stderr, so logging stderr alone threw the
    cause away (664 'track_flags read failed' runs in Nov 2026 with no reason).
    Bounded and kept on the one JSON line so updater.log and ops_monitor's
    line parser are unaffected. TimeoutExpired may hand over bytes or None.
    """
    text = "\n".join(
        (s.decode("utf-8", "replace") if isinstance(s, bytes) else s)
        for s in streams if s
    )
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return " | ".join(lines[-6:])[-DETAIL_MAX_CHARS:]


def generate_and_publish(
    force: bool = False, dry_run: bool = False, local: bool = False
) -> dict[str, int]:
    """Regenerate aggregates and upload changed files, unless another
    publish holds the lock (then skip: the running one covers this cycle)."""
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock = LOCK_FILE.open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        print("[publish] skipped: another publish is running", flush=True)
        return {"changed": 0, "uploaded": 0, "bytes": 0}
    try:
        return _generate_and_publish(force, dry_run, local)
    finally:
        lock.close()   # closing releases the flock


def _generate_and_publish(force: bool, dry_run: bool, local: bool) -> dict[str, int]:
    """Regenerate aggregates and upload changed files."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    gen_script = str(PROJECT_ROOT / "scripts" / "generate_data.py")
    try:
        result = subprocess.run(
            [sys.executable, gen_script],
            cwd=str(PROJECT_ROOT),
            capture_output=True, text=True, timeout=300,
        )
    except subprocess.TimeoutExpired as exc:
        # Used to escape as a bare traceback with no time on it (16 of them on
        # 2026-11-04); log it as one dated failed run instead.
        print("[publish] generate failed: timed out after 300 s", flush=True)
        print(json.dumps({"ts": _now_iso(), "event": "publish_generate_failed",
                          "detail": _output_tail(exc.stdout, exc.stderr)}), flush=True)
        return {"changed": 0, "uploaded": 0, "bytes": 0}
    if result.returncode != 0:
        print(f"[publish] generate failed: {result.stderr[:200]}", flush=True)
        # Machine-readable, timestamped run outcome for scripts/ops_monitor.py
        # (the text line above carries no time, so a failure could not be dated).
        print(json.dumps({"ts": _now_iso(), "event": "publish_generate_failed",
                          "detail": _output_tail(result.stdout, result.stderr)}), flush=True)
        return {"changed": 0, "uploaded": 0, "bytes": 0}

    files = collect_files()
    state = {} if force else load_state()
    manifest = {name: sha(body) for name, body in files.items()}
    changed = [n for n, h in manifest.items() if state.get(n) != h]

    if local:
        (DATA_DIR / MANIFEST_NAME).write_bytes(build_manifest(files))
        print(f"[publish] --local: wrote {DATA_DIR/MANIFEST_NAME} ({len(files)} files)")
        return {"changed": len(changed), "uploaded": 0, "bytes": 0}

    if dry_run:
        total = sum(len(files[n]) for n in changed)
        print(f"[publish] --dry-run: {len(changed)}/{len(files)} changed ({total:,} bytes)")
        for n in changed:
            print(f"    {n}  ({len(files[n]):,} b)")
        return {"changed": len(changed), "uploaded": 0, "bytes": total}

    uploaded, sent_bytes = 0, 0
    new_state = dict(state)
    for name in changed:
        if upload_json(name, files[name]):
            new_state[name] = manifest[name]
            uploaded += 1
            sent_bytes += len(files[name])

    if uploaded or force:
        upload_json(MANIFEST_NAME, build_manifest(files))

    save_state(new_state)
    print(json.dumps({
        "ts": _now_iso(),
        "event": "published",
        "changed": len(changed),
        "uploaded": uploaded,
        "bytes": sent_bytes,
        "total_files": len(files),
    }), flush=True)
    return {"changed": len(changed), "uploaded": uploaded, "bytes": sent_bytes}


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate and publish dashboard aggregates")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--local", action="store_true")
    args = ap.parse_args()
    result = generate_and_publish(force=args.force, dry_run=args.dry_run, local=args.local)
    if not args.dry_run and result["uploaded"]:
        print(f"\nDashboard data: {public_url(MANIFEST_NAME)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
