import json
import time
from pathlib import Path

from story_speak.lab.views import lab_voices
from story_speak.core.schema import ATTRIBUTED, AUDIO
from story_speak.core.store import RecordFolder, Story, VoiceLab
from story_speak.web.views import stories

PAGE_ROWS = 100
FOLDER_KINDS = ("story", "voice")
EXAMPLE_QUERIES = {
    "Biggest rows": "SELECT name, key, LENGTH(body) AS bytes FROM records ORDER BY bytes DESC LIMIT 20",
    "Collections by size": "SELECT name, COUNT(*) AS rows, SUM(LENGTH(body)) AS bytes FROM records GROUP BY name ORDER BY bytes DESC",
    "Script lines per speaker": f"SELECT json_extract(line.value, '$.speaker') AS speaker, COUNT(*) AS lines "
                                f"FROM records, json_each(records.body, '$.spans') AS line WHERE records.name = '{ATTRIBUTED}' "
                                f"GROUP BY speaker ORDER BY lines DESC",
    "Render records": f"SELECT COUNT(*) AS takes, MIN(changed_at) AS oldest, MAX(changed_at) AS newest FROM collections "
                      f"WHERE name LIKE '{AUDIO}/%'",
}


# Every folder with a database the viewer knows of: each story and its branches, then each voice lab, as (kind, folder).
def record_folders(work_root: Path, library: Path) -> list[tuple[str, RecordFolder]]:
    found: list[tuple[str, RecordFolder]] = []

    def add(story: Story):
        found.append(("story", story))
        for branch in story.branches():
            add(branch)

    for name in stories(work_root):
        add(Story(work_root / name))
    return found + [("voice", VoiceLab(library / voice)) for voice in lab_voices(library)]


# A database's size on disk in bytes, with its write-ahead log; 0 before anything is saved.
def database_bytes(folder: RecordFolder) -> int:
    path = folder.database.path
    return sum(p.stat().st_size for p in (path, path.with_name(path.name + "-wal")) if p.is_file())


# One line of the database list: what it holds, how big it is and how many of its records name a file that's gone.
def database_summary(kind: str, folder: RecordFolder) -> dict:
    stats = folder.database.stats()
    return {"kind": kind, "name": folder.name, "path": folder.database.path, "bytes": database_bytes(folder),
            "collections": len(stats), "rows": sum(rows for _, rows, _, _ in stats), "orphans": len(folder.orphans())}


# Each collection with its rows, stored size and when it last changed, to the second.
def collections(folder: RecordFolder) -> list[dict]:
    return [{"name": name, "rows": rows, "bytes": size, "changed": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(changed))}
            for name, rows, size, changed in folder.database.stats()]


def pretty(body: str) -> str:
    try:
        return json.dumps(json.loads(body), indent=2, ensure_ascii=False)
    except ValueError:
        return body


# One page of a collection's rows in save order, as (key, seq, body pretty-printed).
def collection_rows(folder: RecordFolder, collection: str, offset: int) -> list[tuple[str, int, str]]:
    _, rows = folder.database.inspect("SELECT key, seq, body FROM records WHERE name = ? ORDER BY seq LIMIT ? OFFSET ?",
                                      (collection, PAGE_ROWS, max(offset, 0)))
    return [(key, seq, pretty(body)) for key, seq, body in rows]
