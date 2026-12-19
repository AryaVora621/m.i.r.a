"""mirakit: the Mira plugin contract (plugin types, service Protocols, test kit)."""
from pathlib import Path
import sys

# Installed bundles retain wall/ and shared/ as siblings, just like the source tree.
_bundle_root = str(Path(__file__).resolve().parents[2])
if _bundle_root not in sys.path:
    sys.path.insert(0, _bundle_root)

VERSION = "1"
CONTRACT_VERSION = 1
