"""Offline regression tests. Run python3 -m unittest discover -s tests."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import jbrepo as j


WORKFLOW = (j.ROOT / ".github/workflows/publish.yml").read_text()


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        shutil.copyfile(j.ROOT / "repo.toml", self.root / "repo.toml")
        self.enterContext(patch.multiple(j, ROOT=self.root, DEBS=self.root / "debs",
                                         PACKAGES=self.root / "packages"))
        self.enterContext(patch.object(j, "log"))
        self.pages = {}
        self.data = {}
        self.downloads = []
        self.enterContext(patch.object(j, "gh", self.fake_gh))
        self.register("aa")

    def register(self, pid, pre=False):
        folder = j.PACKAGES / pid
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "package.toml").write_text(
            f'source = "org/{pid}"\nprerelease = {str(pre).lower()}\n')
        self.pages[f"org/{pid}", 1] = []

    def release(self, version, pid="aa", arches=("iphoneos-arm64",), description="test"):
        source, tag = "org/" + pid, "v" + version
        release = {"tag_name": tag, "assets": []}
        files = {}
        for arch in arches:
            folder = self.root / "pkg" / "DEBIAN"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "control").write_text(
                f"Package: {pid}\nVersion: {version}\nArchitecture: {arch}\n"
                f"Maintainer: Test <test@example.org>\nDescription: {description}\n")
            name = arch + ".deb"
            subprocess.run(["dpkg-deb", "--root-owner-group", "-b", folder.parent, self.root / name],
                           stdout=subprocess.DEVNULL, check=True)
            files[name] = (self.root / name).read_bytes()
            digest = hashlib.sha256(files[name]).hexdigest()
            files[name + ".sha256"] = digest.encode()
            release["assets"].extend([{"name": name, "digest": "sha256:" + digest},
                                      {"name": name + ".sha256"}])
        self.data[source, tag] = release, files
        self.pages[source, 1].insert(0, release)
        return release, files

    def fake_gh(self, *args):
        if args[0] == "api":
            source, suffix = args[1].removeprefix("repos/").split("/releases")
            if suffix.startswith("/tags/"):
                return json.dumps(self.data[source, suffix[6:]][0])
            page = int(suffix.removeprefix("?per_page=100&page="))
            value = self.pages[source, page]
            return None if value is None else json.dumps(value)
        command, action, tag, _, source, _, folder, *_ = args
        self.assertEqual((command, action), ("release", "download"))
        self.downloads.append((source, tag))
        for name, data in self.data[source, tag][1].items():
            (Path(folder) / name).write_bytes(data)
        return ""

    def test_known_latest_and_gap_on_next_page(self):
        latest, _ = self.release("3")
        j.ingest("org/aa", "v3")
        older, _ = self.release("2")
        self.pages["org/aa", 1] = [latest] + [{"draft": True}] * 98 + [{"prerelease": True}]
        self.pages["org/aa", 2] = [older, older]
        self.assertEqual(len(j.sync()[0]), 1)
        self.assertEqual(j.sync(), ([], []))
        self.assertEqual(self.downloads, [("org/aa", "v3"), ("org/aa", "v2")])

    def test_prerelease_opt_in(self):
        self.register("aa", True)
        self.release("2")[0]["prerelease"] = True
        self.assertEqual(len(j.sync()[0]), 1)

    def test_failed_listing_does_not_block_commit_summary(self):
        self.pages["org/aa", 1] = None
        self.register("bb")
        self.release("1", "bb")
        summary = self.root / "summary"
        with patch.object(sys, "argv", ["jbrepo", "sync", "--summary", str(summary)]):
            self.assertEqual(j.main(), 3)
        self.assertIn("bb 1 (iphoneos-arm64)", summary.read_text())
        self.assertEqual(j.sync(), ([], ["org/aa"]))

    def test_bad_second_asset_rolls_back_and_retries_only_failed_tag(self):
        self.release("1")
        _, files = self.release("2", arches=("iphoneos-arm64", "iphoneos-arm"))
        name = "iphoneos-arm.deb.sha256"
        good = files[name]
        files[name] = b"0" * 64
        self.release("3")
        changes, failures = j.sync()
        self.assertEqual(failures, ["org/aa@v2"])
        self.assertEqual(len(changes), 2)
        self.assertEqual(set(j.release_records("aa")), {"1", "3"})
        self.assertEqual(len(list(j.DEBS.rglob("*.deb"))), 2)
        self.downloads.clear()
        files[name] = good
        self.assertEqual(len(j.sync()[0]), 2)
        self.assertEqual(self.downloads, [("org/aa", "v2")])

    def test_digest_and_advertised_sidecar(self):
        r, files = self.release("1")
        digest = r["assets"][0].pop("digest")
        r["assets"][0]["digest"] = "sha256:" + "0" * 64
        self.assertEqual(j.sync(), ([], ["org/aa@v1"]))
        r["assets"][0]["digest"] = digest
        files["iphoneos-arm64.deb.sha256"] = b""
        self.assertEqual(j.sync(), ([], ["org/aa@v1"]))
        del files["iphoneos-arm64.deb.sha256"]
        self.assertEqual(j.sync(), ([], ["org/aa@v1"]))
        self.assertFalse(j.release_records("aa"))

    def test_five_per_architecture_and_immutable_history(self):
        for version in ("10", "2", "3", "4", "5", "1"):
            self.release(version, arches=("iphoneos-arm64", "iphoneos-arm"))
        self.assertEqual(j.sync()[1], [])
        records = j.release_records("aa")
        self.assertEqual(len(records), 6)
        for arch in ("iphoneos-arm64", "iphoneos-arm"):
            self.assertEqual({j.read_control(p)["Version"] for p in
                              j.DEBS.rglob(f"*_{arch}.deb")}, {"2", "3", "4", "5", "10"})
        for version in ("1", "10"):
            self.release(version, description="replacement")
            with self.assertRaises(j.RepoError):
                j.ingest("org/aa", "v" + version)
        self.assertEqual(j.release_records("aa"), records)
        self.assertEqual(j.sync(), ([], []))

    def test_rollback_error_stops_the_entire_import(self):
        self.release("1")
        j.sync()
        self.release("2")
        with patch.object(j, "prune", side_effect=j.RepoError("prune failed")), \
                patch.object(Path, "rename", side_effect=OSError("restore failed")):
            with self.assertRaisesRegex(RuntimeError, "rollback failed"):
                j.sync()
        self.assertEqual(len(list(self.root.glob(".sync-*/debs/aa/*.deb"))), 1)

    def test_prune_failure_restores_original_bytes(self):
        self.release("1")
        j.sync()
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()
                  and (j.DEBS in p.parents or j.PACKAGES in p.parents)}
        self.release("2")
        def fail(pid, keep):
            for deb in (j.DEBS / pid).glob("*.deb"):
                deb.unlink()
            raise j.RepoError("prune failed")
        with patch.object(j, "prune", fail):
            self.assertEqual(j.sync(), ([], ["org/aa@v2"]))
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()
                                  and (j.DEBS in p.parents or j.PACKAGES in p.parents)})


class Publish(unittest.TestCase):
    def test_only_handled_sync_errors_can_reach_commit(self):
        script = textwrap.dedent(WORKFLOW.split("id: import_packages", 1)[1]
                                 .split("run: |", 1)[1].split("      - name:", 1)[0])
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "outputs"
            for status, expected in [(0, 0), (3, 0), (1, 1), (2, 2), (127, 127)]:
                output.write_text("")
                result = subprocess.run(["bash", "-ec", f'python3() {{ return {status}; }}\n' + script],
                                        cwd=tmp, env=dict(os.environ, EVENT="schedule",
                                                          GITHUB_OUTPUT=str(output), RUNNER_TEMP=tmp))
                self.assertEqual(result.returncode, expected)
                self.assertEqual(output.read_text().strip(), "sync_failed=true" if status == 3 else "")
        self.assertIn("sync_failed: ${{ steps.import_packages.outputs.sync_failed }}", WORKFLOW)
        self.assertIn("if: needs.ingest.outputs.sync_failed == 'true'", WORKFLOW)

    def test_schedule_retries_pages_without_changes(self):
        deploy = WORKFLOW.split("\n  deploy:\n")[1]
        self.assertIn("needs: ingest\n", deploy)
        condition = " ".join(deploy.split("if: >-")[1].split("runs-on:")[0].split())
        self.assertIn("ref: ${{ github.ref }}", deploy)
        self.assertEqual(condition, (
            "!cancelled() && needs.ingest.result != 'failure' && "
            "(github.event_name == 'push' || github.event_name == 'schedule' || "
            "github.event_name == 'workflow_dispatch' || needs.ingest.outputs.changed == 'true')"
        ))


if __name__ == "__main__":
    unittest.main()
