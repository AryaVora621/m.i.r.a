"""mirakit: the Mira plugin contract (plugin types, service Protocols, test kit)."""
from pathlib import Path
import sys

# Source checkouts have wall/ beside shared/; listener releases are flat.
for _candidate in (Path(__file__).resolve().parents[1], Path(__file__).resolve().parents[2]):
    if (_candidate / "shared" / "usefulness").is_dir():
        _bundle_root = str(_candidate)
        if _bundle_root not in sys.path:
            sys.path.insert(0, _bundle_root)
        break

VERSION = "1"
CONTRACT_VERSION = 1
