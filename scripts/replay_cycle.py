"""Create a local snapshot with the real R2 layout in a new, empty directory."""

import argparse
import json
import tempfile
from pathlib import Path

from archive import digest, publish
from publish_cycle import PREFIX


class Snapshot:
    def __init__(self, root):
        self.root = root / PREFIX
        self.root.mkdir(parents=True, exist_ok=False)

    def read(self, key):
        return (self.root / key).read_bytes()

    def index(self):
        if not (self.root / "index.json").exists():
            return {}, None
        raw = self.read("index.json")
        return json.loads(raw)["cycles"], digest(raw)

    def matches(self, key, sha, length):
        path = self.root / key
        if not path.exists():
            return False
        if path.stat().st_size != length or digest(self.read(key)) != sha:
            raise ValueError("snapshot mismatch")
        return True

    def size(self):
        return sum(f.stat().st_size for f in self.root.rglob("*") if f.is_file())

    def remaining(self):
        return 64

    def create(self, key, body):
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as target:
            target.write(body)

    def commit(self, body, etag):
        if etag is not None:
            raise ValueError("only one cycle per snapshot")
        self.create("index.json", body)


def snapshot(folder, parent):
    dest = Path(tempfile.mkdtemp(prefix="replay-", dir=parent))
    store = Snapshot(dest)
    publish(store, folder)
    if publish(store, folder) != 0:
        raise ValueError("repeated publication did not reuse existing files")
    return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    print(snapshot(args.folder, args.folder.resolve().parent))
