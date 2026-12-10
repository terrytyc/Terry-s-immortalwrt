import importlib.util
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / "scripts" / "resolve-toolchain-checkpoint.py"
spec = importlib.util.spec_from_file_location("resolver", path)
resolver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resolver)

KEY = "a" * 64
SHA = "b" * 40


def artifact(run, stage, number, attempt=1, key=KEY):
    return {
        "name": f"checkpoint-{stage}-{run}-{attempt}-{key}", "id": number,
        "expired": False, "expires_at": "2099-01-01T00:00:00Z", "size_in_bytes": 100,
        "digest": "sha256:" + "1" * 64, "workflow_run": {
            "id": run, "head_branch": "main", "head_sha": SHA, "repository_id": 10, "head_repository_id": 10,
        },
    }


def job(run, stage, steps, attempt=1):
    return {
        "name": "build / " + stage, "run_id": run, "run_attempt": attempt,
        "head_branch": "main", "head_sha": SHA, "conclusion": "success",
        "steps": [{"name": step, "conclusion": "success"} for step in steps],
    }


class CheckpointTest(unittest.TestCase):
    def test_pair_selection_and_partial_fallback(self):
        items = [artifact(1, "toolchain", 11), artifact(1, "rust", 12),
                 artifact(2, "toolchain", 21), artifact(2, "llvm", 22), artifact(3, "toolchain", 31)]
        runs = {
            i: {"id": i, "run_attempt": 1, "event": "workflow_dispatch", "status": "completed",
                "path": ".github/workflows/build-router.yml", "head_branch": "main", "head_sha": SHA,
                "repository": {"id": 10, "private": True}, "head_repository": {"id": 10}}
            for i in (1, 2, 3)
        }
        jobs = {i: [job(i, "toolchain / toolchain", ["Run ./.github/actions/save-state"])] for i in runs}
        jobs[1].append(job(1, "rust / llvm", ["Restore and rebind the prior Rust checkpoint",
                                              "Save the reused Rust checkpoint"]))
        jobs[2].append(job(2, "rust / llvm", ["Compile the bundled LLVM", "Save the LLVM checkpoint"]))

        def api(url, collection=None):
            if collection == "artifacts":
                return items
            run = int(url.split("/runs/")[1].split("/")[0])
            return jobs[run] if collection == "jobs" else runs[run]

        with patch.object(resolver, "api", api), patch.object(resolver, "compatible_revision", return_value=True):
            def pick():
                return resolver.select_checkpoint("test/repo", "10", "4", SHA, KEY)
            self.assertEqual(pick()["rust-id"], 12)
            # Wrong producing attempt must not pair an unrelated Rust delta with the base.
            jobs[1][1]["run_attempt"] = 2
            self.assertEqual(pick()["llvm-id"], 22)
            runs[2]["path"] = ".github/workflows/unrelated.yml"
            self.assertEqual(pick()["base-id"], 31)
            for run in runs.values():
                run["repository"]["private"] = False
            self.assertIsNone(pick())

    def test_artifact_identity_and_expiry(self):
        for field, value in [("digest", "unknown"), ("expired", True), ("expires_at", "2020-01-01T00:00:00Z"),
                             ("size_in_bytes", 0), ("name", "checkpoint-toolchain-1-1-" + "c" * 64)]:
            with self.subTest(field=field):
                item = artifact(1, "toolchain", 1)
                item[field] = value
                self.assertFalse(resolver.candidate_groups([item], "10", "4", KEY))
        item = artifact(1, "toolchain", 1)
        item["workflow_run"]["head_repository_id"] = 99
        self.assertFalse(resolver.candidate_groups([item], "10", "4", KEY))

    def test_legacy_requires_the_cold_producer(self):
        group = (1, 1, SHA, True)
        imported = job(1, "toolchain / toolchain", ["Run ./.github/actions/save-state"])
        self.assertNotIn("toolchain", resolver.producers([imported], group, "build / "))
        item = artifact(1, "toolchain", 5)
        item["name"] = "checkpoint-toolchain-1-1"
        self.assertFalse(resolver.candidate_groups([item], "10", "4", KEY, True))
        item["workflow_run"]["head_sha"] = resolver.LEGACY_BUILD
        self.assertFalse(resolver.candidate_groups([item], "10", "4", KEY))
        self.assertTrue(resolver.candidate_groups([item], "10", "4", KEY, True))

    def test_legacy_migration_cannot_accept_a_different_modern_key(self):
        item = artifact(1, "toolchain", 5)
        item["workflow_run"]["head_sha"] = resolver.LEGACY_BUILD
        self.assertFalse(resolver.candidate_groups([item], "10", "4", "c" * 64, True))

    def test_keyed_artifacts_do_not_depend_on_legacy_recipes(self):
        resolver.compatible_revision.cache_clear()
        self.addCleanup(resolver.compatible_revision.cache_clear)
        with patch.object(resolver, "git_ok", return_value=True), \
                patch.object(resolver, "audited_legacy_recipe", return_value=False) as audit:
            self.assertFalse(resolver.compatible_revision(resolver.LEGACY_BUILD, SHA, True))
            self.assertTrue(resolver.compatible_revision(resolver.LEGACY_BUILD, SHA, False))
            audit.assert_called_once_with(SHA)

    def test_legacy_source_or_runner_change_is_a_miss(self):
        with tempfile.TemporaryDirectory() as temp:
            lock = Path(temp) / ".terry-source-versions"
            lock.write_bytes(b"verified-source-revisions")
            with patch.object(resolver, "LEGACY_SOURCES", hashlib.sha256(lock.read_bytes()).hexdigest()):
                self.assertTrue(resolver.legacy_inputs_match(temp, "20261129.29.1"))
                self.assertFalse(resolver.legacy_inputs_match(temp, "other"))
                lock.write_bytes(b"new-upstream")
                self.assertFalse(resolver.legacy_inputs_match(temp, "20261129.29.1"))


if __name__ == "__main__":
    unittest.main()
