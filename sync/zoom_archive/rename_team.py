"""Rename a team: move its archived meetings to a new team name, e.g. moodchanger -> human-performance-intelligence.

Run from the admin page (Maintenance > Rename a team), or:
    python -m zoom_archive.rename_team moodchanger human-performance-intelligence

For every meeting of the old team: its topic is renamed (teams.yaml topic_renames plus the rules saved in R2), and
each file is copied inside R2 (server side, nothing is downloaded) to the new folder and file names; a copy that
already exists with the right size is kept, so running it again carries on where it stopped. The archive
(manifest), the search index and meeting.json then point to the new names, so the admin page and the MCP only show
the new names. Holds the sync lock, so a scheduled check can't run meanwhile. With a deadline it stops after the
meeting it is on and says how many are left (Vercel functions stop after 800 s).

This NEVER deletes anything: the old copies stay where they are. The list of old -> new names is saved in R2 under
_system/renames/, so the old copies can be removed separately once checked.
"""
import json
import logging
import sqlite3
import sys
import threading
import time
from pathlib import Path

from . import r2db
from .config import SYNC_DIR, load_config
from .manifest import Manifest, now
from .naming import load_renames, load_teams, meeting_path, r2_folder, rename_topic, slugify, topic_for_rule
from .outputs import group, is_complete, meeting_object
from .r2 import R2

log = logging.getLogger("zoom_archive")


def team_slug(name: str) -> str:
    return slugify(name)[:60].strip("-")


def check_rename(old: str, new: str, archived: set, rules: list[dict]) -> str | None:
    """Why this rename must not run, or None. A new name that any team rule or access group already uses is refused:
    it would mix two teams, or open restricted meetings to keys allowed that name."""
    from .access import GROUPS
    default, team_rules = load_teams(SYNC_DIR / "teams.yaml")
    if old not in archived or not new or new == old:
        return "Pick a team and give it a different new name."
    if default in (old, new):
        return f'"{default}" holds the meetings that belong to no team, so it can\'t be renamed or used as a new name.'
    if any(r["from_team"] == old and r["to_team"] == new for r in rules):
        return None  # carrying on with an unfinished rename
    if any(r["from_team"] == new and r["to_team"] == old for r in rules) and new not in archived:
        return None  # back to its earlier name
    used = archived | {t for t, *_ in team_rules} | {r[k] for r in rules for k in ("from_team", "to_team")}
    for g in GROUPS.values():
        for a in g.get("allow", []):
            used |= set(a.get("teams", [])) | set(a.get("teams_except", []))
    return f'The name "{new}" is already used by a team. Pick another name.' if new in used else None


def rename_team(old: str, new: str, out_dir: Path | None = None, deadline: float | None = None,
                rule: dict | None = None) -> dict:
    cfg = load_config()
    r2 = R2(cfg)
    renames = load_renames(cfg.teams_yaml)
    token = r2db.take_lock(r2, "rename-team", {"phase": "renaming", "from_team": old, "to_team": new})
    if not token:
        raise RuntimeError("A sync is running. Try again in a few minutes.")
    stop = threading.Event()
    state = {"done": 0, "total": 0, "files": 0}

    def keep_lock():
        while not stop.wait(5):
            r2db.renew_lock(r2, token, {"phase": "renaming", "from_team": old, "to_team": new,
                                        "meetings_done": state["done"], "meetings_total": state["total"],
                                        "files_copied": state["files"]})

    threading.Thread(target=keep_lock, daemon=True).start()
    moved, copied, kept, meetings = [], 0, 0, 0
    summary = {"by": "rename-team", "ok": False, "old_team": old, "new_team": new}
    try:
        mpath = r2db.pull(r2, "manifest", fresh=True)
        spath = r2db.pull(r2, "search", fresh=True)
        db = Manifest(mpath)
        rows = db.q("SELECT * FROM files WHERE team = ? ORDER BY start_time_utc DESC, zoom_file_id", (old,))
        groups = group(rows)
        state["total"] = len(groups)
        for uuid, mrows in groups.items():
            if deadline and time.time() > deadline:
                break
            first = mrows[0]
            old_key = first["meeting_key"]
            old_slug = old_key.rsplit("/", 1)[-1].split("_", 2)[2].rsplit("_", 1)[0]  # <day>_<time>_<slug>_<hash>
            topic = rename_topic(first["topic"], renames)
            if rule:
                topic = topic_for_rule(topic, rule)
            path = meeting_path(first["account"], new, first["meeting_id"], uuid, topic, first["start_time_utc"])
            updates = []
            for r in mrows:
                name = r["r2_key"].rsplit("/", 1)[-1]
                if name.startswith(old_slug):
                    name = path.slug + name[len(old_slug):]
                new_r2 = path.folder + name
                if r["status"] == "verified":
                    there = r2.head(new_r2)
                    if there is None:
                        r2.s3.copy_object(Bucket=r2.bucket, Key=new_r2, MetadataDirective="COPY",
                                          CopySource={"Bucket": r2.bucket, "Key": r["r2_key"]})
                        there = r2.head(new_r2)
                        copied += 1
                        state["files"] += 1
                    else:
                        kept += 1
                    if there != r["r2_size"]:
                        raise RuntimeError(f"copy of {r['r2_key']} is {there} bytes, expected {r['r2_size']}")
                    moved.append({"old": r["r2_key"], "new": new_r2, "size": r["r2_size"]})
                updates.append((new, topic, path.meeting_key, new_r2, r["zoom_file_id"]))
            for u in updates:  # the meeting switches to its new names only once every file is copied
                db.x("UPDATE files SET team = ?, topic = ?, meeting_key = ?, r2_key = ? WHERE zoom_file_id = ?", u)
            new_rows = db.q("SELECT * FROM files WHERE meeting_uuid = ?", (uuid,))
            if is_complete(new_rows) and r2.head(path.folder + "meeting.json") is None:
                m = meeting_object([x for x in new_rows if x["status"] == "verified"])
                r2.write_if(path.folder + "meeting.json",
                            (json.dumps(m, ensure_ascii=False, indent=2) + "\n").encode(), None)
            old_json = r2_folder(old_key) + "meeting.json"
            if r2.head(old_json) is not None:
                moved.append({"old": old_json, "new": path.folder + "meeting.json", "size": None})
            if spath:
                c = sqlite3.connect(spath)
                with c:
                    c.execute("UPDATE chunks SET meeting_key = ? WHERE meeting_key = ?", (path.meeting_key, old_key))
                c.close()
            meetings += 1
            state["done"] = meetings
        left = db.q("SELECT COUNT(DISTINCT meeting_uuid) AS n FROM files WHERE team = ?", (old,))[0]["n"]
        db.c.close()
        r2db.push(r2, "manifest")
        if spath:
            r2db.push(r2, "search")
        if moved:  # old -> new names, for removing the old copies separately once checked
            key = f"_system/renames/{old}-to-{new}.json"
            try:
                prev = json.loads(r2.read(key)).get("moved", [])
            except Exception:  # noqa: BLE001 - first run
                prev = []
            seen = {m["old"] for m in moved}
            r2.write(key, json.dumps({"old_team": old, "new_team": new,
                                      "moved": [m for m in prev if m["old"] not in seen] + moved}).encode())
        summary.update(ok=True, meetings=meetings, meetings_left=left, files_copied=copied, files_already_there=kept)
        if out_dir:
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / f"rename-{old}.json").write_text(json.dumps({**summary, "moved": moved}, indent=1),
                                                        encoding="utf-8")
        return summary
    except Exception as e:  # noqa: BLE001 - reported on the admin page
        summary["error"] = f"{type(e).__name__}: {e}"[:300]
        raise
    finally:
        stop.set()
        summary["finished"] = now()
        r2db.release_lock(r2, token, summary)


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = (argv if argv is not None else sys.argv[1:])
    if len(args) != 2:
        print("usage: python -m zoom_archive.rename_team <old-team> <new-team>")
        return 2
    out = Path(__file__).resolve().parents[2] / ".local"
    print(json.dumps(rename_team(args[0], args[1], out), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
