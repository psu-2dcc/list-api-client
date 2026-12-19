"""Upload a local folder tree to a LiST sample activity, keeping each file's folder.

Walks LOCAL_FOLDER and sends its files to POST sample-activities/{id}/files/upload-many, one request series per
directory. The directory's path below LOCAL_FOLDER is the request's ``Folder`` (files directly in LOCAL_FOLDER are
sent without one). Requests carry at most 10 files and about 100 MB (the server's limits). Running it again is safe:
the same name from the same folder replaces the earlier file. A request is stored all or none; a failed one is
reported and the script goes on.

A server without upload-many (404 or 405) gets the files one at a time through files/upload, which takes the same
Folder field; that path is not all or none.

ACTIVITY is the numeric activity id, or a Characterization ID (any non-numeric value). A Characterization ID is
looked up among the activities of --sample SAMPLE (label or id), in-situ ones included: the activity whose
charId (or label, name, ...) equals it, ignoring case. No match, or more than one, lists the candidates.

Usage:
  python examples/upload_folder.py 1234 "/data/XRD4_MBE1-250224A-SI_250227" [--dry-run]
  python examples/upload_folder.py XRD4_MBE1-250224A-SI_250227 "/data/XRD4_MBE1-250224A-SI_250227" --sample MBE1-250224A-SI
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from listapi import ListApiError, ids  # noqa: E402
from listapi.cli import add_auth_arguments, sign_in_from_args  # noqa: E402

MAX_FILES_PER_REQUEST = 10
MAX_BYTES_PER_REQUEST = 100 * 1024 * 1024
_ID_FIELDS = ("charId", "characterizationId", "characterizationID", "label", "name", "activityLabel", "externalId")


def collect(root: Path) -> dict[str, list[Path]]:
    """Files per folder: "" for the root, else the "/"-separated path below it."""
    folders: dict[str, list[Path]] = {}
    for directory, subdirectories, names in os.walk(root):
        subdirectories.sort()
        files = [Path(directory, n) for n in sorted(names) if Path(directory, n).is_file()]
        if files:
            folders["/".join(Path(directory).relative_to(root).parts)] = files
    return folders


def split_into_batches(files: list[Path]) -> list[list[Path]]:
    """At most 10 files and ~100 MB per batch, no file name twice in one (the server refuses that)."""
    batches, current, size, names = [], [], 0, set()
    for file in files:
        file_size, name = file.stat().st_size, file.name.lower()
        if current and (len(current) >= MAX_FILES_PER_REQUEST or size + file_size > MAX_BYTES_PER_REQUEST or name in names):
            batches.append(current)
            current, size, names = [], 0, set()
        current.append(file)
        size += file_size
        names.add(name)
    if current:
        batches.append(current)
    return batches


def _flatten(rows: list[dict]) -> list[dict]:
    """The activities and, recursively, their in-situ characterizations (nested in the list response)."""
    out: list[dict] = []
    for row in rows:
        out.append(row)
        out.extend(_flatten([r for r in row.get("inSituCharacterizations") or [] if isinstance(r, dict)]))
    return out


def resolve_activity(client, activity: str, sample: str | None) -> int:
    """Numeric ids pass through; anything else is a Characterization ID looked up on ``sample``."""
    if activity.isdigit():
        return int(activity)
    if not sample:
        raise ValueError(f"{activity!r} is not a numeric id: give --sample SAMPLE to look it up as a Characterization ID")
    rows = _flatten(client.activities(sample))
    wanted = activity.strip().lower()
    hits = [r for r in rows if any(str(r.get(f) or "").strip().lower() == wanted for f in _ID_FIELDS)]
    if len(hits) != 1:
        lines = [f"Characterization ID {activity!r} {'is ambiguous' if hits else 'not found'} on sample {sample}."]
        for r in hits or rows:
            fields = ", ".join(f"{f}={r[f]}" for f in _ID_FIELDS if r.get(f))
            lines.append(f"  {ids.activity_id(r)}  {fields}")
        raise ValueError("\n".join(lines))
    return ids.activity_id(hits[0])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("activity", help="activity id, or a Characterization ID (needs --sample)")
    parser.add_argument("local_folder", type=Path)
    parser.add_argument("--sample", default=None, help="sample label or id, to look up a Characterization ID")
    parser.add_argument("--dry-run", action="store_true", help="only list what would be uploaded")
    add_auth_arguments(parser)
    args = parser.parse_args()
    if not args.local_folder.is_dir():
        parser.error(f"{args.local_folder} is not a folder")

    folders = collect(args.local_folder)
    total = sum(len(files) for files in folders.values())
    if total == 0:
        print("No files found.")
        return 0

    client = None
    activity_id = args.activity
    if not args.dry_run or not args.activity.isdigit():
        try:
            client = sign_in_from_args(args)
            activity_id = resolve_activity(client, args.activity, args.sample)
        except (ListApiError, ValueError) as e:
            print(e, file=sys.stderr)
            return 1
        if args.dry_run:
            print(f"Activity {activity_id}")
            client = None

    for folder, files in folders.items():
        seen: dict[str, str] = {}
        for f in files:
            other = seen.setdefault(f.name.lower(), f.name)
            if other != f.name:
                print(f"Warning: {folder or '(top folder)'}: {other!r} and {f.name!r} differ only in case; "
                      "the server may treat them as one name and keep the later upload.", file=sys.stderr)

    done = failed = 0
    for folder, files in folders.items():
        label = folder or "(top folder)"
        for batch in split_into_batches(files):
            if client is None:
                print(f"{label}: {', '.join(f.name for f in batch)}")
                done += len(batch)
                continue
            try:
                done += len(client.upload_files(activity_id, batch, folder=folder or None) or [])
                print(f"{label}: {len(batch)} file(s) uploaded", flush=True)
            except ListApiError as e:
                failed += len(batch)
                print(f"{label}: FAILED ({', '.join(f.name for f in batch)}): {e}", file=sys.stderr)
    print(f"{done} of {total} file(s) {'listed' if client is None else 'uploaded'}, {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
