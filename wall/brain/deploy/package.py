"""Build the brain's source-layout bundle without installing or starting anything."""
import json
from pathlib import Path
import sys


def build_bundle(wall: Path) -> bytes:
    """Collect the brain manifest using the same collector as mira deploy."""
    from mirakit.deploy import build_tar, collect_from_tree, manifest_entries

    spec = json.loads((wall / "brain/deploy/manifest.json").read_text())
    return build_tar(collect_from_tree(wall, manifest_entries(spec)))


if __name__ == "__main__":
    wall = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(wall))
    Path(sys.argv[2]).write_bytes(build_bundle(wall))
