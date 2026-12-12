"""Create a local snapshot with the real R2 layout in a new, empty directory."""

import argparse
import json
import tempfile
from pathlib import Path

from archive import SLOTS, digest, publish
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
        if self.index()[1] != etag:
            raise ValueError("stale snapshot index")
        temporary = self.root / "index.tmp"
        with temporary.open("xb") as stream:
            stream.write(body)
        temporary.replace(self.root / "index.json")


def snapshot(folder, parent, *others):
    if len(others) >= SLOTS:
        raise ValueError("too many cycles for one snapshot")
    dest = Path(tempfile.mkdtemp(prefix="replay-", dir=parent))
    store = Snapshot(dest)
    for source in (folder, *others):
        publish(store, source)
        if publish(store, source) != 0:
            raise ValueError("repeated publication did not reuse existing files")
    return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("others", type=Path, nargs="*")
    args = parser.parse_args()
    print(snapshot(args.folder, args.folder.resolve().parent, *args.others))
