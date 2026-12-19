"""Import actual collected bundles in isolated interpreters, without repository paths.

Unit-tested only: hardware and model loading are not runtime acceptance.
"""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

import pytest

WALL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WALL))
from mirakit import deploy as D


def bundle_spec(name):
    if name == "brain":
        return json.loads((WALL / "brain/deploy/manifest.json").read_text())
    return D.load_manifest(WALL)[name]


def build_bundle(name, destination, source):
    entries = D.manifest_entries(bundle_spec(name))
    files = D.collect_from_tree(WALL, entries)
    if source == "archive":
        # Synthetic git archive, preserving repository paths without invoking git.
        repo_files = {}
        for src, _ in entries:
            base = WALL / src
            for path in sorted(base.rglob("*")) if base.is_dir() else [base]:
                if path.is_file() and not D._skip(path.as_posix()):
                    repo_files[path.resolve().relative_to(WALL.parent).as_posix()] = path.read_bytes()
        archived = D.collect_from_tar(D.build_tar(repo_files), entries)
        assert archived == files
        files = archived
    destination.mkdir()
    with tarfile.open(fileobj=io.BytesIO(D.build_tar(files))) as archive:
        archive.extractall(destination, filter="data")
    return files


# Only these hardware/model packages are faked; numpy and all application code are real.
IMPORT_SCRIPT = r'''
import importlib
import pathlib
import sys
import types
root = pathlib.Path.cwd()
sys.path.insert(0, str(root))
for name in ("sherpa_onnx", "torch", "pocket_tts", "sounddevice"):
    module = types.ModuleType(name)
    if name == "pocket_tts":
        module.TTSModel = type("TTSModel", (), {})
    sys.modules[name] = module
kind = sys.argv[1]
if kind == "nano":
    modules = ["mirakit", "mira_launch", "mira_listen", "mira_listen_v1", "mira_shadow"]
    modules += ["listener_plugins." + p.stem for p in sorted((root / "listener_plugins").glob("*.py"))]
    modules += ["listener_plugins.usefulness_runtime", "listener_plugins.usefulness_speech",
                "speech_plugins.tts_streaming", "shared.usefulness.v1.contract"]
elif kind == "speech_nano":
    modules = ["mirakit", "server", "server_v1"]
    modules += ["speech_plugins." + p.stem for p in sorted((root / "speech_plugins").glob("*.py"))]
else:
    # Match brain.py's own script-directory bootstrap, not a repo PYTHONPATH.
    sys.path.insert(0, str(root / "wall/brain"))
    modules = ["brain", "server", "engine", "usefulness", "turn_contract",
               "tasks", "receipts", "memory_ops", "feed_context", "agent_view_client",
               "agent_view_tasks", "vision_client", "shared.usefulness.v1.contract"]
if kind != "brain":
    modules += ["speech.providers." + p.stem for p in sorted((root / "speech/providers").glob("*.py"))]
for name in modules:
    module = importlib.import_module(name)
    assert pathlib.Path(module.__file__).resolve().is_relative_to(root), (name, module.__file__)
print("IMPORTED", kind, len(modules), "modules")
'''


@pytest.mark.parametrize("name", ["nano", "speech_nano", "brain"])
@pytest.mark.parametrize("source", ["tree", "archive"])
def test_release_imports(tmp_path, name, source):
    root = tmp_path / name
    files = build_bundle(name, root, source)
    assert files
    home = tmp_path / "home"
    home.mkdir()
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", IMPORT_SCRIPT, name], cwd=root,
        env={"HOME": str(home), "PATH": os.defpath}, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "IMPORTED " + name in result.stdout


def test_brain_packaging_cli_uses_manifest(tmp_path):
    output = tmp_path / "brain.tar"
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(WALL / "brain/deploy/package.py"), str(WALL), str(output)],
        env={"PATH": os.defpath}, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert output.read_bytes() == D.build_tar(D.collect_from_tree(WALL, D.manifest_entries(bundle_spec("brain"))))


@pytest.mark.parametrize("layout", ["repo", "flat", "legacy"])
def test_mirakit_bootstrap_only_adds_shared_root(tmp_path, layout):
    root = tmp_path / "bundle"
    module_root = root / "wall" if layout == "repo" else root
    package = module_root / "mirakit"
    package.mkdir(parents=True)
    (package / "__init__.py").write_bytes((WALL / "mirakit/__init__.py").read_bytes())
    if layout != "legacy":
        (root / "shared/usefulness").mkdir(parents=True)
    script = """
import pathlib, sys
root = pathlib.Path.cwd()
module_root = root / 'wall' if sys.argv[1] == 'repo' else root
sys.path.insert(0, str(module_root))
before = list(sys.path)
import mirakit
expected = [str(root)] + before if sys.argv[1] == 'repo' else before
assert sys.path == expected, (before, sys.path)
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", script, layout], cwd=root,
                            env={"PATH": os.defpath}, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
