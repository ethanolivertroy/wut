"""Run update checks and installs only against local, synthetic releases."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest

from test_cli_providers import BINARY


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.binary = self.root / "wut"
        shutil.copy2(BINARY, self.binary)
        self.env = {
            "PATH": f"{self.root}:/usr/bin:/bin",
            "HOME": str(self.root),
            "XDG_CACHE_HOME": str(self.root),
            "WUT_NO_UPDATE_CHECK": "1",
            "CEREBRAS_API_KEY": "fixture",
            "SHELL": "/bin/sh",
        }
        self.script("gh", """
case "$1" in
  api) printf '{"tag_name":"%s"}' "$FIXTURE_TAG" ;;
  *) exit 1 ;;
esac
""")
        self.script("curl", """
while [ "$#" -gt 2 ]; do url="$1"; shift; done
[ "$1" = -o ] || exit 1
case "$url" in
  *.sha256) printf '%s  %s\\n' "$FIXTURE_SHA" "${url##*/}" | sed 's/\\.sha256$//' > "$2" ;;
  *.tar.gz) cp "$HOME/archive" "$2" ;;
  *) exit 1 ;;
esac
""")
        self.script("wget", "exit 1")
        with tarfile.open(self.root / "archive", "w:gz") as archive:
            script = b"#!/bin/sh\necho 99.9.9\n"
            info = tarfile.TarInfo("wut")
            info.mode = 0o755
            info.size = len(script)
            archive.addfile(info, io.BytesIO(script))
        self.env["FIXTURE_SHA"] = hashlib.sha256((self.root / "archive").read_bytes()).hexdigest()

    def script(self, name, body):
        path = self.root / name
        path.write_text("#!/bin/sh\nset -eu\n" + body)
        path.chmod(0o755)

    def invoke(self, tag, mode="--upgrade"):
        return subprocess.run(
            [self.binary, mode], env=dict(self.env, FIXTURE_TAG=tag),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10, text=True,
        )

    def test_equal_and_invalid_tags_leave_binary_untouched(self):
        version = self.invoke("", "--version").stdout.strip()
        result = self.invoke("v" + version)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already up to date", result.stdout)
        self.assertNotEqual(self.invoke("v99.09.9").returncode, 0)
        self.assertEqual(self.binary.read_bytes(), BINARY.read_bytes())

    def test_installs_only_after_verification(self):
        result = self.invoke("v99.9.9")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.invoke("", "--version").stdout.strip(), "99.9.9")

    def test_corruption_preserves_old_binary(self):
        self.env["FIXTURE_SHA"] = "0" * 64
        result = self.invoke("v99.9.9")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.binary.read_bytes(), BINARY.read_bytes())

    def test_refresh_updates_existing_cache_and_preserves_delivery(self):
        cache = self.root / "wut-cache" / "wut" / "update.json"
        cache.parent.mkdir(parents=True)
        self.env["XDG_CACHE_HOME"] = str(cache.parent.parent)
        cache.write_text(json.dumps({"checked_at": 1, "last_notified": "1.0.0"}))
        result = self.invoke("v99.9.9", "--internal-update-check")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(cache.read_text())
        self.assertEqual(data["latest"], "99.9.9")
        self.assertEqual(data["last_notified"], "1.0.0")
        self.assertIsNone(data["refresh_started_at"])
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
