import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / "scripts" / "resolve-toolchain-checkpoint.py"
spec = importlib.util.spec_from_file_location("resolver", path)
resolver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resolver)

SHA = "a" * 40
KEYS = {"toolchain": "1" * 64, "rust": "2" * 64, "llvm": "3" * 64}
FULL = "4" * 64
DOMAIN = "5" * 64
REPO_ID = "10"
REPO = "test/repo"
BOT = {"login": "github-actions[bot]"}
STEPS = {
    "toolchain": ("toolchain / toolchain", ["Download sources and compile tools, cross-toolchain and kernel",
                                          "Run ./.github/actions/save-state"]),
    "llvm": ("rust / llvm", ["Compile the bundled LLVM", "Save the LLVM checkpoint"]),
    "rust": ("rust / rust", ["Compile and install the Rust toolchain", "Save the compiled Rust checkpoint"]),
    "packages": ("firmware / firmware", ["Compile the firmware packages from source",
                                         "Save the compiled packages checkpoint", "Validate and collect the firmware"]),
}


class History:
    def __init__(self):
        self.artifacts = []
        self.releases = []
        self.repository = {"id": 10, "private": True, "full_name": REPO}
        self.runs = {}
        self.jobs = {}
        self.refs = {}
        self.queries = []
        self.unavailable = set()
        self.time = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=30)

    def add(self, stage, run_id, artifact_id, *, attempt=1, key=None, domain=None):
        key = key or (FULL if stage == "packages" else KEYS[stage])
        name = f"checkpoint-{stage}-{run_id}-{attempt}-{key}" + (f"-{domain}" if domain else "")
        self.artifacts.append({"name": name, "id": artifact_id, "expired": False, "expires_at": "2099-01-01T00:00:00Z",
                               "created_at": self.time.isoformat(),
                               "size_in_bytes": 100, "digest": "sha256:" + "6" * 64, "workflow_run": {
                                   "id": run_id, "head_branch": "main", "head_sha": SHA, "repository_id": 10,
                                   "head_repository_id": 10}})
        attempt_key = run_id, attempt
        self.runs[attempt_key] = {"id": run_id, "run_attempt": attempt, "head_sha": SHA, "event": "workflow_dispatch",
                                  "status": "completed", "conclusion": "success", "head_branch": "main",
                                  "path": ".github/workflows/build-router.yml", "repository": {"id": 10, "private": True},
                                  "head_repository": {"id": 10}}
        job_name, steps = STEPS[stage]
        self.jobs.setdefault(attempt_key, []).append({
            "name": job_name, "run_id": run_id, "run_attempt": attempt, "head_sha": SHA,
            "head_branch": "main", "status": "completed", "conclusion": "success",
            "steps": [{"name": n, "conclusion": "success", "started_at": self.time.isoformat(),
                       "completed_at": (self.time + timedelta(minutes=1)).isoformat()} for n in steps],
        })

    def add_release(self, stage, run_id, release_id, *, attempt=1, **kwargs):
        self.add(stage, run_id, release_id, attempt=attempt, **kwargs)
        tag = "terry-ci-" + self.artifacts.pop()["name"]
        release = {"tag_name": tag, "name": tag, "target_commitish": SHA, "author": BOT, "id": release_id,
                   "draft": False, "prerelease": True, "published_at": self.time.isoformat(), "assets": [],
                   "body": f"terry-ci-payload-v1 repo={REPO} run={run_id} attempt={attempt} sha={SHA} tag={tag}"}
        for asset_id, name in enumerate(("manifest.json", "state.tar.zst"), 1):
            release["assets"].append({"id": asset_id, "name": name, "uploader": BOT, "state": "uploaded",
                                      "size": 100, "digest": "sha256:" + "a" * 64})
        self.refs[tag] = {"ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": SHA}}
        self.releases.append(release)
        return release

    def prebuild(self, run_id, attempt=1):
        self.runs[run_id, attempt].update(path=".github/workflows/prebuild.yml", event="schedule")
        for job in self.jobs[run_id, attempt]:
            for step in job["steps"]:
                if step["name"] == "Validate and collect the firmware":
                    step["name"] = "Validate the precompiled packages"

    def api(self, url, collection=None):
        self.queries.append(url)
        if (collection or url) in self.unavailable:
            raise subprocess.CalledProcessError(1, ["gh"])
        if collection == "artifacts":
            return self.artifacts
        if collection == "releases":
            return self.releases
        if "/git/ref/tags/" in url:
            return self.refs.get(url.split("/git/ref/tags/")[1], {})
        if url == f"repos/{REPO}":
            return self.repository
        if "/attempts/" not in url:
            number = int(url.split("/runs/")[1])
            return self.runs[max(k for k in self.runs if k[0] == number)]
        run, _, attempt, *_ = url.split("/runs/")[1].split("/")
        key = int(run), int(attempt)
        return self.jobs[key] if collection == "jobs" else self.runs[key]

    def select(self, mode="compilers", key=None):
        keys = KEYS if mode == "compilers" else {"packages": key or (FULL if mode == "exact" else DOMAIN)}
        with patch.object(resolver, "api", self.api), patch.object(resolver, "compatible_revision", return_value=True):
            return resolver.select_checkpoint(REPO, REPO_ID, "99", SHA, keys, mode)

    def compiler_ids(self):
        return {k.removesuffix("-ref"): int(json.loads(v)["id"]) for k, v in self.select().items()}


class CheckpointTest(unittest.TestCase):
    def setUp(self):
        # The same self-tests run on both manual and scheduled workflows.
        self.enterContext(patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_RUN_ATTEMPT="1"))

    def test_refresh_ignores_failed_manual_runs_and_out_of_window_artifacts(self):
        h = History()
        h.add_release("toolchain", 1, 10)
        h.add("rust", 1, 11)
        h.runs[1, 1]["conclusion"] = "failure"
        h.add("llvm", 2, 20)
        h.add("packages", 2, 21, domain=DOMAIN)
        h.artifacts[-2]["created_at"] = (h.time - timedelta(seconds=1)).isoformat()
        h.artifacts[-1]["created_at"] = (h.time + timedelta(seconds=61)).isoformat()
        self.assertEqual(h.compiler_ids(), {"base": 10, "rust": 11, "llvm": 20})
        self.assertEqual(h.select("exact")["packages-id"], 21)
        with patch.dict(os.environ, GITHUB_EVENT_NAME="schedule"):
            self.assertFalse(h.select())
            self.assertFalse(h.select("exact"))
            h.add("rust", 3, 30)
            self.assertEqual(h.compiler_ids()["rust"], 30)

    def test_scheduled_compilers_require_successful_retry_and_specific_receipts(self):
        self.enterContext(patch.dict(os.environ, GITHUB_EVENT_NAME="schedule"))
        h = History()
        h.add_release("toolchain", 5, 51)
        h.add("llvm", 5, 52)
        h.add("rust", 5, 53)
        h.runs[5, 1]["conclusion"] = "failure"
        rust = h.jobs[5, 1][2]
        rust["steps"].append(dict(rust["steps"][0], name="Restore llvm 5/1 artifact/52"))
        h.add("packages", 5, 54, attempt=2, domain=DOMAIN)
        job = h.jobs[5, 2][0]
        job["steps"].extend(dict(job["steps"][0], name=n) for n in (
            "Restore sources and compilers", "Verify the restored Rust compiler",
            "Verified toolchain 5/1 release/51", "Verified rust 5/1 artifact/53"))
        self.assertEqual(h.compiler_ids(), {"base": 51, "rust": 53, "llvm": 52})
        self.assertTrue(all(json.loads(ref)["attempt"] == "1" for ref in h.select().values()))
        for item, updates in (
                (h.runs[5, 2], dict(conclusion="failure")), (h.runs[5, 2], dict(event="schedule")),
                (h.runs[5, 2], dict(head_sha="b" * 40)), (h.runs[5, 2], dict(run_attempt=1)),
                (job, dict(head_branch="other")), (job, dict(conclusion="failure")), (job, dict(run_id=6)),
                (job["steps"][2], dict(conclusion="skipped")), (job["steps"][3], dict(conclusion="failure")),
                (job["steps"][4], dict(conclusion="skipped"))):
            with self.subTest(updates=updates), patch.dict(item, updates):
                self.assertFalse(h.select())
        for wrong in ("Verified toolchain 5/1 artifact/51", "Verified toolchain 6/1 release/51",
                      "Verified toolchain 5/2 release/51", "Verified toolchain 5/1 release/99"):
            with patch.dict(job["steps"][-2], name=wrong):
                self.assertNotIn("base-ref", h.select())
        with patch.dict(job["steps"][-1], conclusion="skipped"):
            self.assertNotIn("llvm-ref", h.select())
            self.assertNotIn("rust-ref", h.select())
        for item, changes in ((rust["steps"][-1], dict(conclusion="skipped")),
                              (rust, dict(conclusion="failure")),
                              (h.jobs[5, 1][1], dict(conclusion="failure")),
                              (h.artifacts[0], dict(created_at=(h.time - timedelta(days=25)).isoformat()))):
            with patch.dict(item, changes):
                self.assertNotIn("llvm-ref", h.select())

    def test_unrelated_later_failure_does_not_invalidate_a_verified_compiler(self):
        h = History()
        h.add_release("rust", 5, 51)
        h.runs[5, 1]["conclusion"] = "failure"
        h.add("packages", 5, 52, attempt=2, domain=DOMAIN)
        steps = h.jobs[5, 2][0]["steps"]
        steps.extend(dict(steps[0], name=n) for n in (
            "Restore sources and compilers", "Verify the restored Rust compiler", "Verified rust 5/1 release/51"))
        h.runs[5, 3] = dict(h.runs[5, 1], run_attempt=3)
        with patch.dict(os.environ, GITHUB_EVENT_NAME="schedule"):
            self.assertEqual(h.compiler_ids()["rust"], 51)
            with patch.dict(steps[-1], name="Verified rust 5/1 release/50"):
                self.assertFalse(h.select())
            with patch.dict(h.runs[5, 2], head_sha="b" * 40):
                self.assertFalse(h.select())
            with patch.dict(h.runs[5, 3], status="in_progress"):
                self.assertFalse(h.select())

    def test_retry_can_prove_an_llvm_input_used_in_an_intermediate_rust_attempt(self):
        self.enterContext(patch.dict(os.environ, GITHUB_EVENT_NAME="schedule"))
        h = History()
        h.add_release("llvm", 4, 101)
        h.runs[4, 1]["conclusion"] = "failure"
        h.add_release("rust", 4, 102, attempt=2)
        h.runs[4, 2]["conclusion"] = "failure"
        rust = h.jobs[4, 2][0]
        rust["steps"].append(dict(rust["steps"][0], name="Restore llvm 4/1 release/101"))
        h.add("packages", 4, 103, attempt=3, domain=DOMAIN)
        used = h.jobs[4, 3][0]["steps"]
        used.extend(dict(used[0], name=n) for n in (
            "Restore sources and compilers", "Verify the restored Rust compiler", "Verified rust 4/2 release/102"))
        self.assertEqual(h.compiler_ids(), {"llvm": 101, "rust": 102})
        self.assertEqual(h.queries.count(f"repos/{REPO}/actions/runs/4"), 1)
        with patch.dict(h.runs[4, 2], head_sha="f" * 40):
            self.assertFalse(h.select())
        with patch.dict(rust["steps"][-1], name="Restore llvm 4/1 artifact/101"):
            self.assertNotIn("llvm-ref", h.select())
        with patch.dict(h.refs[h.releases[0]["tag_name"]]["object"], sha="b" * 40):
            self.assertNotIn("llvm-ref", h.select())
        with patch.dict(used[-1], name="Verified rust 4/1 release/102"):
            self.assertFalse(h.select())
        failures = {}
        h.unavailable.add(f"repos/{REPO}/actions/runs/4")
        with patch.object(resolver, "api", h.api), patch.object(resolver, "compatible_revision", return_value=True):
            self.assertFalse(resolver.select_checkpoint(REPO, REPO_ID, "99", SHA, KEYS, "compilers", failures))
        self.assertEqual(failures, {"run 4/1": {"llvm"}, "run 4/2": {"rust"}})

    def test_retry_receipts_use_references_actually_restored(self):
        workflows = path.parents[1] / ".github/workflows"
        for name, source, step in (("firmware", "inputs.base-ref", "Verified toolchain"),
                                   ("firmware", "inputs.rust-ref", "Verified rust"),
                                   ("rust", "needs.llvm.outputs.llvm-ref", "Restore llvm")):
            text = (workflows / (name + ".yml")).read_text()
            label = "- name: " + step + " "
            self.assertIn(label, text)
            block = text.split(label)[1].split("\n      - ", 1)[0]
            for prop in ("run", "attempt", "backend", "id"):
                self.assertIn(f"fromJSON({source}).{prop}", block.splitlines()[0])
            if name == "firmware":
                self.assertGreater(text.index(label), text.index("Validate and collect the firmware"))
                self.assertIn(f"fromJSON({source}).run == github.run_id", block)
                self.assertIn('test "$PRODUCER_SHA" = "$GITHUB_SHA"', block)
            else:
                self.assertIn("uses: ./.github/actions/restore-state", block)
                self.assertIn("ref: ${{ needs.llvm.outputs.llvm-ref }}", block)

    def test_prebuild_needs_a_successful_scheduled_run_and_real_producers(self):
        h = History()
        h.add_release("toolchain", 1, 10)
        h.add("llvm", 1, 11)
        h.add_release("rust", 1, 12)
        h.add("packages", 1, 13, domain=DOMAIN)
        h.prebuild(1)
        self.assertEqual(h.compiler_ids(), {"base": 10, "llvm": 11, "rust": 12})
        self.assertEqual(h.select("exact")["packages-id"], 13)
        for field, value in [("event", "workflow_dispatch"), ("path", ".github/workflows/build.yml"),
                             ("path", ".github/workflows/build-router.yml"), ("conclusion", "failure"),
                             ("conclusion", "cancelled"), ("status", "in_progress"), ("head_branch", "dev")]:
            with self.subTest(field=field, value=value), patch.dict(h.runs[1, 1], {field: value}):
                self.assertFalse(h.select())
                self.assertFalse(h.select("exact"))
        job = h.jobs[1, 1][-1]
        for step in job["steps"]:
            with self.subTest(step=step["name"]), patch.dict(step, conclusion="skipped"):
                self.assertFalse(h.select("exact"))
        with patch.dict(job["steps"][-1], name="Validate and collect the firmware"):
            self.assertFalse(h.select("partial"))
        with patch.dict(h.runs[1, 1], path=".github/workflows/build.yml", event="workflow_dispatch"):
            self.assertFalse(h.select("exact"))

    def test_prebuild_partial_recompile_must_pack_save_and_validate(self):
        h = History()
        h.add_release("packages", 2, 20, domain=DOMAIN)
        h.prebuild(2)
        steps = h.jobs[2, 1][0]["steps"]
        steps[0]["name"] = "Rebuild changed independent packages from a verified checkpoint"
        steps.extend(dict(steps[0], name=name) for name in (
            "Record the compiler tree before building packages", "Pack the compiled packages before provisioning"))
        self.assertEqual(h.select("exact")["packages-id"], 20)
        self.assertEqual(h.select("partial")["packages-id"], 20)
        for step in steps:
            with self.subTest(step=step["name"]), patch.dict(step, conclusion="skipped"):
                self.assertFalse(h.select("partial"))

    def test_scheduled_refresh_uses_each_save_time_and_both_backends(self):
        h = History()
        h.add_release("toolchain", 1, 10)
        h.add("llvm", 1, 11)
        h.add_release("rust", 1, 12)
        h.add("packages", 1, 13, domain=DOMAIN)
        h.add_release("packages", 2, 20, domain=DOMAIN)
        h.prebuild(2)
        with patch.object(resolver, "datetime", wraps=datetime) as clock, patch.dict(os.environ, GITHUB_EVENT_NAME="schedule"):
            clock.now.return_value = h.time + timedelta(days=25, seconds=-1)
            self.assertEqual(h.compiler_ids()["llvm"], 11)
            self.assertEqual(h.select("exact")["packages-id"], 20)
            clock.now.return_value += timedelta(seconds=1)
            self.assertFalse(h.select())
            self.assertFalse(h.select("exact"))
            self.assertFalse(h.select("partial"))
            with patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch"):
                self.assertEqual(h.compiler_ids()["base"], 10)
                self.assertEqual(h.compiler_ids()["llvm"], 11)
                self.assertEqual(h.select("exact")["packages-id"], 20)
                clock.now.return_value += timedelta(days=5)
                self.assertFalse(h.select())
                self.assertFalse(h.select("exact"))
                clock.now.return_value -= timedelta(days=5)
            h.time += timedelta(days=2)
            h.add("rust", 3, 30)
            self.assertEqual(h.compiler_ids()["rust"], 30)
            self.assertNotIn("llvm-ref", h.select())
            for bad in (None, "not-a-date", "2099-01-01T00:00:00Z"):
                with self.subTest(created_at=bad), patch.dict(h.artifacts[-1], created_at=bad):
                    self.assertFalse(h.select())

    def test_scheduled_llvm_catalog_failure_matters_even_with_rust(self):
        h = History()
        h.add("toolchain", 1, 10)
        h.add("rust", 1, 11)
        h.unavailable.add("releases")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "result"
            env = dict(CACHE_KEY=KEYS["toolchain"], RUST_KEY=KEYS["rust"], LLVM_KEY=KEYS["llvm"],
                       GITHUB_REF="refs/heads/main", GITHUB_REPOSITORY=REPO, GITHUB_REPOSITORY_ID=REPO_ID,
                       GITHUB_RUN_ID="99", GITHUB_SHA=SHA, GITHUB_OUTPUT=str(output), GITHUB_EVENT_NAME="schedule")
            with patch.dict(os.environ, env, clear=True), patch("sys.argv", ["resolver"]), \
                    patch.object(resolver, "api", h.api), patch.object(resolver, "compatible_revision", return_value=True):
                with self.assertRaisesRegex(SystemExit, "查询不完整"):
                    resolver.main()
                self.assertFalse(output.exists())
                with patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch"):
                    resolver.main()
                    fields = dict(line.split("=", 1) for line in output.read_text().splitlines())
                    self.assertEqual(fields.keys(), {"base-ref", "rust-ref", "llvm-ref", "llvm-unavailable"})
                    self.assertEqual(json.loads(fields["rust-ref"])["id"], "11")
                    self.assertEqual(fields["llvm-unavailable"], "true")
                    # A confirmed miss can build LLVM. A confirmed hit can probe
                    # it even while the other backend remains unavailable.
                    for available in (False, True):
                        output.unlink()
                        if available:
                            h.unavailable.add("releases")
                            h.add("llvm", 1, 12)
                        else:
                            h.unavailable.clear()
                        resolver.main()
                        self.assertIn("llvm-unavailable=false", output.read_text())
                        ref = dict(line.split("=", 1) for line in output.read_text().splitlines())["llvm-ref"]
                        self.assertEqual(json.loads(ref)["id"] if ref else "", "12" if available else "")

    def test_llvm_catalog_failure_stops_before_setup_only_if_rust_probe_misses(self):
        workflows = path.parents[1] / ".github/workflows"
        toolchain = (workflows / "toolchain.yml").read_text()
        self.assertIn("llvm-unavailable: ${{ steps.prior.outputs.llvm-unavailable }}", toolchain)
        self.assertIn("value: ${{ jobs.toolchain.outputs.llvm-unavailable }}", toolchain)
        for workflow in ("build-router.yml", "prebuild.yml"):
            self.assertIn("llvm-unavailable: ${{ needs.toolchain.outputs.llvm-unavailable == 'true' }}",
                          (workflows / workflow).read_text())
        rust = (workflows / "rust.yml").read_text()
        steps = ["Verify the matching Rust checkpoint",
                 "if: inputs.llvm-unavailable && steps.rust.outputs.restored != 'true'", "exit 1",
                 "Verify the matching LLVM checkpoint", "uses: ./.github/actions/runner-setup",
                 "Compile the bundled LLVM"]
        offsets = [rust.index(step) for step in steps]
        self.assertEqual(offsets, sorted(offsets))

    def test_co_located_independent_keys_and_partial_source_runs(self):
        h = History()
        h.add("toolchain", 1, 11)
        h.add("rust", 1, 12)
        h.add("rust", 3, 31)  # Newer isolated candidate, same Rust key.
        h.add("llvm", 4, 42, attempt=2)
        h.runs[1, 1]["conclusion"] = "failure"  # Subsequent firmware failed after the producer jobs succeeded.
        picked = h.select()
        for name, stage, item, run, attempt in [("base", "toolchain", 11, 1, 1), ("rust", "rust", 31, 3, 1),
                                                ("llvm", "llvm", 42, 4, 2)]:
            self.assertEqual(json.loads(picked[name + "-ref"]), {"id": str(item), "run": str(run),
                             "sha": SHA, "attempt": str(attempt), "key": KEYS[stage], "stage": stage, "backend": "artifact"})

    def test_only_unchanged_release_proven_to_be_applied_can_use_manifest_probe(self):
        for stage, name in (("toolchain", "base-ref"), ("rust", "rust-ref")):
            h = History()
            release = h.add_release(stage, 8, 81)
            for item in release["assets"]:
                item.update(created_at=h.time.isoformat(), updated_at=h.time.isoformat())
            h.add("packages", 8, 82, domain=DOMAIN)
            steps = h.jobs[8, 1][-1]["steps"]
            steps.extend(dict(steps[0], name=n) for n in (
                "Restore sources and compilers", "Verify the restored Rust compiler",
                f"Verified {stage} 8/1 release/81"))
            with self.subTest(stage=stage), patch.object(resolver, "git_ok", return_value=True) as git:
                self.assertEqual(json.loads(h.select()[name])["manifest"], "sha256:" + "a" * 64)
                self.assertIn("scripts/stage-state.sh", git.call_args.args)
                for obj, change in ((steps[-1], {"name": f"Verified {stage} 8/1 release/80"}),
                                    (steps[-2], {"conclusion": "skipped"}),
                                    (item, {"updated_at": (h.time + timedelta(seconds=1)).isoformat()}),
                                    (os.environ, {"GITHUB_EVENT_NAME": "schedule"}),
                                    (h.runs[8, 1], {"conclusion": "failure"})):
                    with patch.dict(obj, change):
                        self.assertNotIn("manifest", json.loads(h.select()[name]))
                git.return_value = False
                self.assertNotIn("manifest", json.loads(h.select()[name]))

    def test_unproven_triple_cannot_hide_separate_verified_stages(self):
        h = History()
        for index, stage in enumerate(KEYS, 1):
            h.add_release(stage, 9, 90 + index)
            h.add(stage, index, 10 + index)
        h.runs[9, 1]["conclusion"] = "failure"
        self.assertEqual(h.compiler_ids(), {"base": 11, "rust": 12, "llvm": 13})
        h.artifacts.clear()
        self.assertEqual(h.compiler_ids()["rust"], 92)
        h.add("rust", 10, 100)
        h.runs[10, 1]["conclusion"] = "failure"
        h.artifacts[0]["created_at"] = (h.time + timedelta(seconds=61)).isoformat()
        self.assertEqual(h.compiler_ids()["rust"], 92)
        h.runs[9, 1]["conclusion"] = "cancelled"
        self.assertFalse(h.select())

    def test_rust_and_llvm_can_be_restored_after_a_base_miss(self):
        h = History()
        h.add("toolchain", 2, 20, key="9" * 64)
        h.add("rust", 3, 30)
        h.add("llvm", 4, 40)
        self.assertEqual(h.compiler_ids()["rust"], 30)
        self.assertEqual(h.compiler_ids()["llvm"], 40)
        self.assertNotIn("base-ref", h.select())

    def test_no_inferred_stage_key_or_unproven_producer(self):
        for stage in ("rust", "llvm"):
            with self.subTest(stage=stage):
                h = History()
                h.add(stage, 1, 10, key=KEYS["toolchain"])
                self.assertFalse(h.select())
                h.add(stage, 2, 20)
                h.jobs[2, 1][0]["steps"][0]["conclusion"] = "skipped"
                self.assertFalse(h.select())

    def test_revision_checks_with_unrelated_roots_and_shallow_checkout(self):
        resolver.compatible_revision.cache_clear()
        self.addCleanup(resolver.compatible_revision.cache_clear)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = ["git", "-C", tmp, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid"]
            def run(*args):
                return subprocess.check_output(git + list(args), text=True).strip()
            run("init", "-q", "-b", "main")
            (root / "scripts").mkdir()
            (root / "scripts/checkpoint-inputs.py").touch()
            run("add", "scripts")
            tree = run("write-tree")
            old = run("commit-tree", tree, "-m", "old")
            base = run("commit-tree", tree, "-m", "new root")
            current = run("commit-tree", tree, "-p", base, "-m", "tip")
            run("update-ref", "refs/heads/main", current)
            with patch.dict(os.environ, GIT_DIR=str(root / ".git"), GITHUB_SHA=current):
                self.assertEqual(resolver.checkout_revision(), current)
                self.assertFalse(resolver.compatible_revision(old, current))
                self.assertTrue(resolver.compatible_revision(base, current))
                self.assertTrue(resolver.compatible_revision(current, current))
                with patch.dict(os.environ, GITHUB_SHA=old), self.assertRaises(ValueError):
                    resolver.checkout_revision()
                (root / ".git/shallow").write_text(current + "\n")
                with self.assertRaises(ValueError):
                    resolver.checkout_revision()

    def test_rejects_duplicate_expired_foreign_or_current_artifacts(self):
        h = History()
        h.add("rust", 1, 10)
        item = h.artifacts[0]
        for field, value in [("digest", "bad"), ("expired", True), ("expires_at", "2020-01-01T00:00:00Z"),
                             ("id", -1), ("size_in_bytes", 0), ("name", "checkpoint-rust-1-1")]:
            with self.subTest(field=field), patch.dict(item, {field: value}):
                self.assertFalse(h.select())
        for field, value in [("id", 456), ("head_repository_id", 30), ("head_branch", "feature")]:
            with self.subTest(field=field), patch.dict(item["workflow_run"], {field: value}):
                self.assertFalse(h.select())
        h.artifacts.append(deepcopy(item))
        self.assertFalse(h.select())
        h.add("toolchain", 99, 90)
        self.assertFalse(h.select())

    def test_run_and_job_must_match_producing_attempt(self):
        h = History()
        h.add("packages", 1, 10, attempt=2, domain=DOMAIN)
        run = h.runs[1, 2]
        job = h.jobs[1, 2][0]
        for record, field, value in [(run, "event", "pull_request"), (run, "run_attempt", 3),
                                     (run, "path", ".github/workflows/unverified.yml"), (run, "head_sha", "b" * 40),
                                     (run["repository"], "id", 999), (job, "run_attempt", 1),
                                     (job, "status", "in_progress"), (job, "conclusion", "failure"),
                                     (job, "name", "build / firmware / firmware")]:
            with self.subTest(field=field, value=value), patch.dict(record, {field: value}):
                self.assertFalse(h.select("exact"))
        for step in job["steps"]:
            with self.subTest(step=step["name"]), patch.dict(step, {"conclusion": "skipped"}):
                self.assertFalse(h.select("partial"))
        with patch.dict(run, {"conclusion": "failure"}):
            self.assertFalse(h.select("exact"))
            self.assertFalse(h.select("partial"))
        with patch.dict(run, {"path": ".github/workflows/build.yml"}):
            self.assertFalse(h.select("exact"))

    def test_partial_is_an_abi_candidate_and_never_an_exact_hit(self):
        h = History()
        h.add("packages", 1, 10, domain=DOMAIN)
        h.add("packages", 2, 20, key="7" * 64, domain=DOMAIN)
        h.add("packages", 3, 30, key="8" * 64, domain="a" * 64)
        h.add("packages", 4, 40)  # Old, single-key package archive has no dependency manifest.
        self.assertEqual(h.select("exact"), {"run-id": 1, "attempt": 1, "sha": SHA, "packages-id": 10,
                                             "candidate-key": FULL, "backend": "artifact"})
        self.assertEqual(h.select("partial"), {"run-id": 2, "attempt": 1, "sha": SHA, "packages-id": 20,
                                               "candidate-key": "7" * 64, "backend": "artifact"})
        self.assertFalse(h.select("exact", "f" * 64))
        self.assertFalse(h.select("partial", "f" * 64))

    def package_candidate(self, history, *, attempt=1):
        with tempfile.TemporaryDirectory() as directory:
            output, summary = Path(directory, "output"), Path(directory, "summary")
            env = dict(PACKAGES_KEY=FULL, PARTIAL_KEY=DOMAIN, GITHUB_REF="refs/heads/main",
                       GITHUB_REPOSITORY=REPO, GITHUB_REPOSITORY_ID=REPO_ID, GITHUB_RUN_ID="99",
                       GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_RUN_ATTEMPT=str(attempt),
                       GITHUB_SHA=SHA, GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(summary))
            with patch.dict(os.environ, env, clear=True), patch("sys.argv", ["resolver", "--package-candidate"]), \
                    patch.object(resolver, "api", history.api), patch.object(resolver, "compatible_revision", return_value=True):
                resolver.main()
            return dict(line.split("=", 1) for line in output.read_text().splitlines()), summary.read_text()

    def test_package_candidate_shares_listings_only_within_one_query(self):
        h = History()
        h.add_release("packages", 2, 20, key="7" * 64, domain=DOMAIN)
        result, report = self.package_candidate(h)
        self.assertEqual(result, {"mode": "partial", "packages-id": "20", "run-id": "2", "sha": SHA,
                                  "candidate-key": "7" * 64, "backend": "release", "attempt": "1"})
        self.assertLess(report.index("（exact）"), report.index("（partial）"))
        for path in ("", "/releases?per_page=100", "/actions/artifacts?per_page=100"):
            self.assertEqual(h.queries.count(f"repos/{REPO}{path}"), 1)

        # A new invocation must see the newly published full hit, even though
        # its run is older. Never spend the partial query budget after a hit.
        h.add("packages", 1, 10, domain=DOMAIN)
        h.queries.clear()
        result, report = self.package_candidate(h)
        self.assertEqual(result, {"mode": "exact", "packages-id": "10", "run-id": "1", "sha": SHA,
                                  "candidate-key": FULL, "backend": "artifact", "attempt": "1"})
        self.assertNotIn("（partial）", report)
        self.assertFalse(any("/runs/2/" in url for url in h.queries))

    def test_package_candidate_distinguishes_clean_miss_from_incomplete_lookup(self):
        h = History()
        result, report = self.package_candidate(h)
        self.assertEqual((result["mode"], result["packages-id"], result["backend"]), ("", "", ""))
        self.assertEqual(report.count("无匹配检查点"), 2)
        h.add_release("packages", 2, 20, key="7" * 64, domain=DOMAIN)
        h.unavailable.add("artifacts")
        with self.assertRaisesRegex(SystemExit, "查询不完整"):
            self.package_candidate(h)
        self.assertFalse(any("/runs/2/" in url for url in h.queries))
        h.unavailable = {"jobs"}
        with self.assertRaisesRegex(SystemExit, "run 2/1"):
            self.package_candidate(h)

    def test_partial_query_budget(self):
        h = History()
        for run in range(1, resolver.PARTIAL_QUERY_LIMIT + 6):
            h.add("packages", run, run, domain=DOMAIN)
            h.runs[run, 1]["conclusion"] = "failure"
        self.assertFalse(h.select("partial"))
        attempts = [u for u in h.queries if "/attempts/" in u]
        self.assertEqual(len(attempts), resolver.PARTIAL_QUERY_LIMIT)
        self.assertFalse(any("/jobs" in u for u in attempts))

    def test_partial_looks_past_failed_runs_and_ignores_exact_candidates(self):
        h = History()
        h.add_release("packages", 1, 10, key="7" * 64, domain=DOMAIN)
        for n in range(2, 5):
            h.add_release("packages", n, 10 + n, key="8" * 64, domain=DOMAIN)
            h.runs[n, 1]["conclusion"] = "failure"
        for n in range(5, resolver.PARTIAL_QUERY_LIMIT + 8):
            h.add("packages", n, n + 20, domain=DOMAIN)
        with patch.dict(os.environ, PACKAGES_KEY=FULL):
            self.assertEqual(h.select("partial")["packages-id"], 10)
        self.assertEqual(len([u for u in h.queries if "/attempts/" in u]), 5)
        self.assertEqual(len([u for u in h.queries if "/jobs" in u]), 1)

    def test_mixed_transport_and_release_package_selection(self):
        h = History()
        h.add("toolchain", 1, 10)
        h.add_release("rust", 1, 11)
        h.add_release("llvm", 2, 20)
        refs = {k: json.loads(v) for k, v in h.select().items()}
        self.assertEqual([(refs[k]["backend"], refs[k]["id"]) for k in ("base-ref", "rust-ref", "llvm-ref")],
                         [("artifact", "10"), ("release", "11"), ("release", "20")])
        h.add_release("packages", 3, 31, attempt=2, domain=DOMAIN)
        self.assertEqual(h.select("exact"), {"run-id": 3, "attempt": 2, "sha": SHA, "packages-id": 31,
                                             "candidate-key": FULL, "backend": "release"})
        self.assertEqual(h.select("partial")["packages-id"], 31)
        self.assertFalse(h.select("exact", DOMAIN))

    def test_only_current_release_marker_is_eligible_for_reuse(self):
        h = History()
        h.add_release("toolchain", 2, 20)
        h.runs[2, 1]["conclusion"] = "failure"  # The producer succeeded before a subsequent job failed.
        h.repository["private"] = False
        r = h.add_release("packages", 3, 30, domain=DOMAIN)
        legacy = r["body"].replace("terry-ci-payload-v1", "terry-ci-private-payload-v1")
        with patch.dict(r, body=legacy):
            self.assertFalse(h.select("exact"))
            self.assertFalse(h.select("partial"))
        h.runs[3, 1]["repository"]["private"] = False
        self.assertEqual(h.compiler_ids()["base"], 20)
        self.assertEqual(h.select("exact")["packages-id"], 30)
        self.assertEqual(h.select("partial")["packages-id"], 30)
        h.runs[3, 1]["head_repository"]["id"] = 555
        self.assertFalse(h.select("exact"))

    def test_release_requires_matching_repo_seal_and_trusted_producer(self):
        h = History()
        r = h.add_release("packages", 2, 30, domain=DOMAIN)
        time = h.time
        for record, field, value in [
                (h.repository, "id", 100), (h.repository, "full_name", "test/fork"),
                (r, "draft", True), (r, "prerelease", False), (r, "author", {"login": "another[bot]"}),
                (r, "target_commitish", "main"), (r, "target_commitish", "b" * 40), (r, "id", 0), (r, "name", "fake"),
                (r, "body", r["body"].replace(REPO, "test/fork")), (r, "body", ""), (r, "tag_name", r["name"][9:]),
                (r, "published_at", "not-a-date"), (r, "published_at", (time - timedelta(days=31)).isoformat()),
                (r, "published_at", (time + timedelta(days=1)).isoformat()),
                (r, "published_at", (time + timedelta(minutes=2)).isoformat()),  # After original save step.
                (h.runs[2, 1]["head_repository"], "id", 321), (h.runs[2, 1], "head_branch", "fork"),
                (h.runs[2, 1], "conclusion", "failure"), (h.jobs[2, 1][0]["steps"][2], "conclusion", "failure"),
                (h.jobs[2, 1][0]["steps"][1], "started_at", None),
        ]:
            with self.subTest(field=field, value=value), patch.dict(record, {field: value}):
                self.assertFalse(h.select("exact"))
        # Even if a stale release has a timing-consistent producer, it is outside the retention window.
        old = (time - timedelta(days=32)).isoformat()
        with patch.dict(r, published_at=old), patch.dict(h.jobs[2, 1][0]["steps"][1], started_at=old, completed_at=old):
            self.assertFalse(h.select("exact"))
        with patch.object(resolver, "api", h.api), patch.object(resolver, "compatible_revision", return_value=False):
            self.assertFalse(resolver.select_checkpoint(REPO, REPO_ID, "99", SHA, {"packages": FULL}, "exact"))

    def test_release_assets_are_complete_uploaded_and_identified(self):
        h = History()
        r = h.add_release("rust", 2, 30)
        manifest, data = r["assets"]
        part1 = dict(data, name="state.tar.zst.part0001", size=resolver.CHUNK_SIZE)
        part2 = dict(data, name="state.tar.zst.part0002", id=data["id"] + 1)
        for assets in [[], [manifest], [data], [data, deepcopy(data)], [manifest, part1], [manifest, data, part1],
                       [manifest, dict(data, digest="")], [manifest, dict(data, state="new")],
                       [manifest, dict(data, uploader={"login": "test"})], [manifest, dict(data, size=0)],
                       [dict(manifest, size=0), data], [manifest, dict(data, id=manifest["id"])],
                       [manifest, dict(data, name="unrelated.zip")], [manifest, dict(data, size=resolver.CHUNK_SIZE + 1)],
                       [manifest, part1, dict(part2, name="state.tar.zst.part0003")],
                       [manifest, dict(part1, size=1), part2], [manifest, part1, dict(part2, size=resolver.CHUNK_SIZE + 1)]]:
            with self.subTest(assets=[a["name"] for a in assets]), patch.dict(r, assets=assets):
                self.assertFalse(h.select())
        with patch.dict(r, assets=[part2, manifest, part1]):
            self.assertEqual(h.compiler_ids()["rust"], 30)

    def test_a_catalog_or_run_failure_preserves_other_valid_candidates(self):
        for failure, expected in [("releases", 10), (f"repos/{REPO}", 10), ("artifacts", 20)]:
            with self.subTest(failure=failure):
                h = History()
                h.add("toolchain", 1, 10)
                h.add_release("toolchain", 2, 20)
                h.unavailable.add(failure)
                self.assertEqual(h.compiler_ids()["base"], expected)
        h = History()
        h.add("toolchain", 1, 10)
        h.add_release("toolchain", 2, 20)
        h.unavailable.add(f"repos/{REPO}/actions/runs/2/attempts/1")
        self.assertEqual(h.compiler_ids()["base"], 10)
        h = History()
        h.add("toolchain", 1, 10)
        r = h.add_release("toolchain", 1, 20)
        self.assertEqual(h.compiler_ids()["base"], 20)
        with patch.dict(r, published_at=(h.time + timedelta(minutes=5)).isoformat()):
            self.assertEqual(h.compiler_ids()["base"], 10)
        h.releases.append(deepcopy(r))
        self.assertEqual(h.compiler_ids()["base"], 10)

    def test_missing_or_retargeted_tag_uses_artifact_and_never_downloads_bad_release(self):
        h = History()
        r = h.add_release("packages", 1, 10, domain=DOMAIN)
        h.add("packages", 1, 11, domain=DOMAIN)
        tag = r["tag_name"]
        self.assertEqual(h.select("exact")["packages-id"], 10)
        for ref in ({}, {"ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": "b"*40}},
                    {"ref": "refs/tags/other", "object": {"type": "commit", "sha": SHA}}):
            h.refs[tag] = ref
            self.assertEqual(h.select("exact")["packages-id"], 11)
            with patch.dict(os.environ, GITHUB_EVENT_NAME="schedule"):
                self.assertEqual(h.select("partial")["backend"], "artifact")
        h.artifacts.clear()
        self.assertFalse(h.select("exact"))
        h.unavailable.add(f"repos/{REPO}/git/ref/tags/{tag}")
        failures = {}
        with patch.object(resolver, "api", h.api), patch.object(resolver, "compatible_revision", return_value=True):
            self.assertFalse(resolver.select_checkpoint(REPO, REPO_ID, "99", SHA, {"packages": FULL}, "exact", failures))
        self.assertEqual(failures, {"Release tag": {"packages"}})
        error = subprocess.CalledProcessError(1, ["gh"], stderr=b"gh: Not Found (HTTP 404)")
        with patch.object(resolver.subprocess, "check_output", side_effect=error) as query:
            self.assertEqual(resolver.api(f"repos/{REPO}/git/ref/tags/{tag}"), {})
            query.assert_called_once()

    def test_rerun_all_reuses_all_successful_stages_without_resaving(self):
        self.enterContext(patch.dict(os.environ, GITHUB_RUN_ATTEMPT="2"))
        for backend in ("release", "artifact"):
            with self.subTest(backend=backend):
                h = History()
                add = h.add_release if backend == "release" else h.add
                for n, stage in enumerate(("toolchain", "llvm", "rust"), 11):
                    add(stage, 99, n)
                add("packages", 99, 14, domain=DOMAIN)
                selected = h.select()
                for stage, item in (("base", 11), ("llvm", 12), ("rust", 13)):
                    ref = json.loads(selected[stage + "-ref"])
                    self.assertEqual((ref["run"], ref["attempt"], ref["id"]), ("99", "1", str(item)))
                result, report = self.package_candidate(h, attempt=2)
                self.assertEqual((result["mode"], result["attempt"], result["packages-id"]), ("exact", "1", "14"))
                self.assertNotIn("download-retry", result)
                self.assertNotIn("下载中断", report)
                self.assertNotIn("（partial）", report)

    def test_same_run_success_still_requires_valid_producer_keys_and_save_window(self):
        self.enterContext(patch.dict(os.environ, GITHUB_RUN_ATTEMPT="3", PARTIAL_KEY=DOMAIN, PACKAGES_KEY=FULL))
        h = History()
        h.add("packages", 99, 22, attempt=2, domain=DOMAIN)
        self.assertEqual(h.select("exact")["packages-id"], 22)
        self.assertFalse(h.select("partial"))
        run, job = h.runs[99, 2], h.jobs[99, 2][0]
        for changes in (dict(GITHUB_EVENT_NAME="schedule"), dict(GITHUB_RUN_ATTEMPT="2"),
                        dict(GITHUB_RUN_ATTEMPT="1"), dict(PARTIAL_KEY="f" * 64)):
            with self.subTest(changes=changes), patch.dict(os.environ, changes):
                self.assertFalse(h.select("exact"))
        for obj, changes in ((run, dict(conclusion="failure")), (run, dict(conclusion="cancelled")),
                             (run, dict(head_branch="other")), (run, dict(status="in_progress")),
                             (job, dict(conclusion="failure")), (job, dict(run_attempt=1)),
                             (h.artifacts[0], dict(created_at=(h.time - timedelta(seconds=1)).isoformat())),
                             (h.artifacts[0], dict(expired=True))):
            with self.subTest(changes=changes), patch.dict(obj, changes):
                self.assertFalse(h.select("exact"))
        for step in job["steps"]:
            with patch.dict(step, conclusion="skipped"):
                self.assertFalse(h.select("exact"))
        with patch.object(resolver, "api", h.api), patch.object(resolver, "compatible_revision", return_value=True):
            self.assertFalse(resolver.select_checkpoint(REPO, REPO_ID, "99", "b" * 40, {"packages": FULL}, "exact"))
        self.assertFalse(h.select("exact", "9" * 64))

    def test_same_run_partial_reuse_only_from_successful_attempt(self):
        h = History()
        h.add_release("packages", 99, 42, key="7" * 64, domain=DOMAIN)
        selected, _ = self.package_candidate(h, attempt=2)
        self.assertEqual((selected["mode"], selected["packages-id"]), ("partial", "42"))
        self.assertNotIn("download-retry", selected)
        with patch.dict(h.runs[99, 1], conclusion="failure"):
            self.assertFalse(self.package_candidate(h, attempt=2)[0]["mode"])

    def test_rerun_all_can_fully_probe_earlier_compiler_jobs_as_fallback(self):
        self.enterContext(patch.dict(os.environ, GITHUB_RUN_ATTEMPT="2", PARTIAL_KEY=DOMAIN))
        h = History()
        release = h.add_release("toolchain", 99, 11)
        for asset in release["assets"]:
            asset.update(created_at=h.time.isoformat(), updated_at=h.time.isoformat())
        h.add("llvm", 99, 12)
        h.add("rust", 99, 13)
        h.add("packages", 99, 14, domain=DOMAIN)
        h.runs[99, 1]["conclusion"] = "failure"
        package = h.jobs[99, 1][-1]
        package["conclusion"] = package["steps"][-1]["conclusion"] = "failure"
        package["steps"].append(dict(package["steps"][0], name=resolver.PACK))
        selected = h.select()
        for stage, item in (("base", 11), ("llvm", 12), ("rust", 13)):
            ref = json.loads(selected[stage + "-ref"])
            self.assertEqual((ref["run"], ref["attempt"], ref["id"]), ("99", "1", str(item)))
            self.assertNotIn("manifest", ref)
        self.assertFalse(h.select("exact"))
        self.assertFalse(h.select("partial"))
        package["steps"].append(dict(package["steps"][0], name=resolver.RETRY_MARKER))
        self.assertEqual(h.select("exact")["packages-id"], 14)
        self.assertEqual(h.select(), selected)
        h.add_release("rust", 3, 31)
        self.assertEqual(h.compiler_ids()["rust"], 31)
        self.assertEqual(h.compiler_ids()["llvm"], 12)

    def test_same_run_compilers_require_earlier_formal_attempt_and_valid_save(self):
        self.enterContext(patch.dict(os.environ, GITHUB_RUN_ATTEMPT="3"))
        h = History()
        h.add("rust", 99, 12, attempt=2)
        run = h.runs[99, 2]
        job = h.jobs[99, 2][0]
        for conclusion in ("success", "failure"):
            run["conclusion"] = conclusion
            self.assertEqual(h.compiler_ids()["rust"], 12)
            for changes in (dict(GITHUB_EVENT_NAME="schedule"), dict(GITHUB_RUN_ATTEMPT="2"),
                            dict(GITHUB_RUN_ATTEMPT="1")):
                with self.subTest(changes=changes), patch.dict(os.environ, changes):
                    self.assertFalse(h.select())
            for obj, changes in ((run, dict(status="in_progress")), (run, dict(conclusion="cancelled")),
                                 (run, dict(conclusion="skipped")), (run, dict(head_branch="other")),
                                 (job, dict(conclusion="failure")), (job, dict(run_attempt=1)),
                                 (job["steps"][0], dict(conclusion="skipped")),
                                 (job["steps"][1], dict(conclusion="skipped")),
                                 (h.artifacts[0], dict(created_at=(h.time + timedelta(seconds=65)).isoformat())),
                                 (h.artifacts[0], dict(created_at=None)), (h.artifacts[0], dict(expired=True))):
                with self.subTest(changes=changes), patch.dict(obj, changes):
                    self.assertFalse(h.select())
            with patch.object(resolver, "api", h.api), patch.object(resolver, "compatible_revision", return_value=True):
                for sha, keys in (("b" * 40, KEYS), (SHA, {"rust": "9" * 64})):
                    self.assertFalse(resolver.select_checkpoint(REPO, REPO_ID, "99", sha, keys, "compilers"))

    def test_only_same_run_exact_retry_after_confirmed_transfer_failure(self):
        self.enterContext(patch.dict(os.environ, PARTIAL_KEY=DOMAIN, GITHUB_RUN_ATTEMPT="2"))
        for backend in ("release", "artifact"):
            h = History()
            add = h.add_release if backend == "release" else h.add
            add("packages", 99, 23, domain=DOMAIN)
            prior = h.runs[99, 1]
            job = h.jobs[99, 1][0]
            prior["conclusion"] = job["conclusion"] = job["steps"][-1]["conclusion"] = "failure"
            for name in (resolver.PACK, resolver.RETRY_MARKER):
                job["steps"].append(dict(job["steps"][0], name=name))
            self.assertEqual(h.select("exact")["backend"], backend)
            result, report = self.package_candidate(h, attempt=2)
            self.assertEqual(result["download-retry"], "true")
            self.assertIn("下载中断", report)
            self.assertFalse(h.select("partial"))
            self.assertFalse(h.select("exact", "f"*64))
            for env in (dict(GITHUB_RUN_ATTEMPT="1"), dict(PARTIAL_KEY="f"*64), dict(GITHUB_EVENT_NAME="schedule")):
                with patch.dict(os.environ, env):
                    self.assertFalse(h.select("exact"))
            for step in job["steps"]:
                with self.subTest(step=step["name"]), patch.dict(step, conclusion="skipped"):
                    self.assertFalse(h.select("exact"))
            for conclusion in ("cancelled", "success"):
                with patch.dict(prior, conclusion=conclusion):
                    self.assertFalse(h.select("exact"))
            with patch.object(resolver, "api", h.api), patch.object(resolver, "compatible_revision", return_value=True):
                for run, sha in (("100", SHA), ("99", "b"*40)):
                    self.assertFalse(resolver.select_checkpoint(REPO, REPO_ID, run, sha, {"packages": FULL}, "exact"))
            if backend == "artifact":
                for stamp in (None, (h.time - timedelta(seconds=10)).isoformat()):
                    h.artifacts[0]["created_at"] = stamp
                    self.assertFalse(h.select("exact"))

    def test_resaved_download_retry_needs_own_pack_save_restore_and_validation(self):
        h = History()
        h.add_release("packages", 12, 25, attempt=2, domain=DOMAIN)
        steps = h.jobs[12, 2][0]["steps"]
        steps[0]["name"] = resolver.RETRY_BASELINE
        for name in (resolver.PACK, "Restore the compiled packages"):
            steps.append(dict(steps[0], name=name))
        self.assertEqual(h.select("exact")["packages-id"], 25)
        for step in steps:
            with patch.dict(step, conclusion="skipped"):
                self.assertFalse(h.select("exact"))
        h.prebuild(12, attempt=2)
        self.assertFalse(h.select("exact"))

    def test_actions_pagination_retries_incomplete_overlapping_and_invalid_pages(self):
        self.enterContext(patch.object(resolver.time, "sleep"))
        for collection in ("jobs", "artifacts"):
            endpoint = "repos/test/repo/actions/" + collection
            first = {"total_count": 2, collection: [{"id": 1}]}
            second = {"total_count": 2, collection: [{"id": 2}]}
            complete = self.page_lines([first, second])
            for bad in ([first], [first, first], [first, dict(second, total_count=1)],
                        [{collection: []}], [{"total_count": 1, collection: []}],
                        [{"total_count": True, collection: [{"id": 1}]}],
                        [{"total_count": 1, collection: [{"id": 0}]}],
                        [{"total_count": 1, collection: [{}]}]):
                with self.subTest(collection=collection, bad=bad), patch.object(
                        resolver.subprocess, "check_output", side_effect=[self.page_lines(bad), complete]) as query:
                    self.assertEqual(resolver.api(endpoint, collection), [{"id": 1}, {"id": 2}])
                    self.assertEqual(query.call_count, 2)
            with patch.object(resolver.subprocess, "check_output", return_value=self.page_lines([first])) as query:
                with self.assertRaisesRegex(ValueError, "Incomplete Actions"):
                    resolver.api(endpoint, collection)
                self.assertEqual(query.call_count, 3)
            empty = [{"total_count": 0, collection: []}]
            with patch.object(resolver.subprocess, "check_output", return_value=self.page_lines(empty)):
                self.assertEqual(resolver.api(endpoint, collection), [])

    @staticmethod
    def page_lines(pages):
        return b"".join(json.dumps(page).encode() + b"\n" for page in pages)

    def test_github_release_pagination_is_an_array_per_page(self):
        pages = [[{"id": 10, "body": "first\nsecond"}], [{"id": 22}]]
        with patch.object(resolver.subprocess, "check_output", return_value=self.page_lines(pages)) as command:
            self.assertEqual(resolver.api("repos/test/repo/releases", "releases"), pages[0] + pages[1])
            self.assertEqual(command.call_args.args[0][-3:], ["--paginate", "--jq", "tojson"])

    def test_empty_github_page_is_distinct_from_missing_or_truncated_output(self):
        self.enterContext(patch.object(resolver.time, "sleep"))
        with patch.object(resolver.subprocess, "check_output", return_value=b"[]\n"):
            self.assertEqual(resolver.api("repos/test/repo/releases", "releases"), [])
        for collection in ("releases", "jobs", "artifacts"):
            for raw in (b"", b"[]\n[", b"null\n"):
                with self.subTest(collection=collection, raw=raw), patch.object(
                        resolver.subprocess, "check_output", return_value=raw), self.assertRaises(ValueError):
                    resolver.api("repos/test/repo/" + collection, collection)

    def test_verified_partial_refresh_requires_the_rebuild_pack_save_and_delivery_steps(self):
        h = History()
        h.add_release("packages", 4, 40, domain=DOMAIN)
        steps = h.jobs[4, 1][0]["steps"]
        steps[0]["name"] = "Rebuild changed independent packages from a verified checkpoint"
        steps.extend([dict(steps[0], name=name) for name in (
            "Record the compiler tree before building packages", "Pack the compiled packages before provisioning")])
        self.assertEqual(h.select("exact")["packages-id"], 40)
        self.assertEqual(h.select("partial")["packages-id"], 40)
        with patch.dict(steps[0], name="Rebuild changed LuCI packages from a verified checkpoint"):
            self.assertFalse(h.select("exact"))
        for step in steps:
            with self.subTest(step=step["name"]), patch.dict(step, conclusion="skipped"):
                self.assertFalse(h.select("exact"))
        h.runs[4, 1]["conclusion"] = "failure"
        self.assertFalse(h.select("exact"))
        workflow = (path.parents[1] / ".github/workflows/firmware.yml").read_text(encoding="utf-8")
        for step in steps:
            self.assertIn("name: " + step["name"], workflow)

    def test_single_assembly_after_checkpoint_save(self):
        project = path.parents[1]
        workflow = (project / ".github/workflows/firmware.yml").read_text(encoding="utf-8")
        self.assertEqual(workflow.count("uses: ./.github/actions/assemble-firmware"), 1)
        steps = ("package-checkpoint.py baseline", "package-checkpoint.py try-restore-partial",
                 "Compile the firmware packages from source", "save-refreshed",
                 "Save the compiled packages checkpoint", "uses: ./.github/actions/assemble-firmware")
        offsets = [workflow.index(step) for step in steps]
        self.assertEqual(offsets, sorted(offsets))
        self.assertIn("steps.exact.outputs.restored == 'false' || steps.rebuilt.outputs.restored == 'false'", workflow)
        self.assertNotIn("steps.warm.outcome", workflow)
        assembly = (project / ".github/actions/assemble-firmware/action.yml").read_text(encoding="utf-8")
        self.assertLess(assembly.index("test_prefer_stable_apks.py RealApk"), assembly.index("prefer-stable-apks.py"))
        self.assertLess(assembly.index("prefer-stable-apks.py"), assembly.index("provision-pppoe.py"))

    def test_queries_retry_transient_errors_but_ignore_a_deleted_attempt(self):
        error = subprocess.CalledProcessError(1, ["gh"])
        with patch.object(resolver.time, "sleep") as wait, patch.object(
                resolver.subprocess, "check_output", side_effect=[error, b"truncated", b'{"id": 1}']) as query:
            self.assertEqual(resolver.api("repos/test/repo"), {"id": 1})
            self.assertEqual(query.call_count, 3)
            self.assertEqual([c.args[0] for c in wait.call_args_list], [1, 2])
        error.stderr = b"gh: Not Found (HTTP 404)"
        with patch.object(resolver.subprocess, "check_output", side_effect=error) as query:
            self.assertFalse(resolver.api("repos/test/repo/actions/runs/4/attempts/2"))
            self.assertEqual(query.call_count, 1)

    def test_retired_package_modes_cannot_bypass_the_combined_lookup(self):
        for mode in ("--packages", "--partial-packages"):
            with self.subTest(mode=mode), patch("sys.argv", ["resolver", mode]), patch("sys.stderr"), \
                    patch.object(resolver, "api") as api, self.assertRaises(SystemExit) as stopped:
                resolver.main()
            self.assertEqual(stopped.exception.code, 2)
            api.assert_not_called()

    def test_query_failure_does_not_launch_a_clean_build(self):
        with tempfile.TemporaryDirectory() as temp:
            result = Path(temp) / "output"
            summary = Path(temp) / "summary"
            env = {"PACKAGES_KEY": FULL, "PARTIAL_KEY": DOMAIN, "GITHUB_REF": "refs/heads/main", "GITHUB_REPOSITORY": "test/repo",
                   "RUST_KEY": KEYS["rust"], "LLVM_KEY": KEYS["llvm"], "GITHUB_STEP_SUMMARY": str(summary),
                   "GITHUB_REPOSITORY_ID": REPO_ID, "GITHUB_RUN_ID": "99", "GITHUB_SHA": SHA, "GITHUB_OUTPUT": str(result)}
            env["CACHE_KEY"] = KEYS["toolchain"]
            for mode in ([], ["--package-candidate"]):
                with self.subTest(mode=mode), patch.dict(os.environ, env, clear=True), patch("sys.argv", ["resolver", *mode]), \
                        patch.object(resolver.time, "sleep"), patch.object(
                            resolver.subprocess, "check_output", side_effect=subprocess.CalledProcessError(1, ["gh"])) as api:
                    with self.assertRaisesRegex(SystemExit, "查询不完整"):
                        resolver.main()
                    self.assertEqual(api.call_count, 6)
                    self.assertFalse(result.exists())
                    self.assertIn("查询不完整", summary.read_text(encoding="utf-8"))

    def test_summary_distinguishes_no_match_metadata_failure_and_other_usable_backend(self):
        h = History()
        with tempfile.TemporaryDirectory() as temp:
            result = Path(temp) / "output"
            summary = Path(temp) / "summary"
            env = {"PACKAGES_KEY": FULL, "PARTIAL_KEY": DOMAIN, "GITHUB_REF": "refs/heads/main", "GITHUB_REPOSITORY": REPO,
                   "GITHUB_REPOSITORY_ID": REPO_ID, "GITHUB_RUN_ID": "99", "GITHUB_SHA": SHA,
                   "GITHUB_OUTPUT": str(result), "GITHUB_STEP_SUMMARY": str(summary)}
            with patch.dict(os.environ, env, clear=True), patch("sys.argv", ["resolver", "--package-candidate"]), \
                    patch.object(resolver, "api", h.api), patch.object(resolver, "compatible_revision", return_value=True):
                resolver.main()
                self.assertIn("无匹配检查点", summary.read_text(encoding="utf-8"))
                self.assertIn("未找到该阶段的历史检查点", summary.read_text(encoding="utf-8"))
                self.assertIn("packages-id=\n", result.read_text())
                h.add("packages", 2, 30, domain=DOMAIN)
                h.unavailable.add("jobs")
                with self.assertRaisesRegex(SystemExit, "run 2/1"):
                    resolver.main()
                h.unavailable = {"releases"}
                resolver.main()
                self.assertIn("packages-id=30", result.read_text())
                self.assertIn("未能核实 release", summary.read_text(encoding="utf-8"))

    def test_summary_explains_age_key_and_validation_misses_without_extra_queries(self):
        h = History()
        h.add("packages", 1, 10, domain=DOMAIN)
        h.artifacts[-1]["expired"] = True
        h.add_release("packages", 2, 20, domain=DOMAIN)["published_at"] = (h.time - timedelta(days=31)).isoformat()
        h.add_release("packages", 3, 30, key="7" * 64, domain=DOMAIN)
        h.add_release("packages", 4, 40, domain=DOMAIN)
        h.runs[4, 1]["conclusion"] = "failure"
        h.add_release("packages", 5, 50, domain=DOMAIN)
        h.jobs[5, 1][0]["steps"][-1]["conclusion"] = "skipped"
        h.add_release("packages", 6, 60, domain=DOMAIN)["published_at"] = (h.time + timedelta(minutes=4)).isoformat()
        h.add("packages", 7, 70, key="8" * 64, domain="9" * 64)
        with tempfile.TemporaryDirectory() as temp:
            summary = Path(temp) / "summary"
            env = {"PACKAGES_KEY": FULL, "PARTIAL_KEY": DOMAIN, "GITHUB_REF": "refs/heads/main", "GITHUB_REPOSITORY": REPO,
                   "GITHUB_REPOSITORY_ID": REPO_ID, "GITHUB_RUN_ID": "99", "GITHUB_SHA": SHA,
                   "GITHUB_OUTPUT": str(Path(temp) / "output"), "GITHUB_STEP_SUMMARY": str(summary)}
            with patch.dict(os.environ, env, clear=True), patch("sys.argv", ["resolver", "--package-candidate"]), \
                    patch.object(resolver, "api", h.api), patch.object(resolver, "compatible_revision", return_value=True):
                resolver.main()
                reason = summary.read_text(encoding="utf-8")
                for text in ("产物已过期", "超过 30 天", "可尝试只重建变化的独立包", "原固件构建未成功",
                             "缺少成功的编译", "发布时间与保存步骤不符", "整包指纹不同（1）"):
                    self.assertIn(text, reason)
                self.assertFalse(any(f"/runs/{i}/" in url for i in (1, 2, 7) for url in h.queries))
                self.assertEqual(dict(line.split("=", 1) for line in Path(env["GITHUB_OUTPUT"]).read_text().splitlines())["mode"],
                                 "partial")
                h.artifacts = h.artifacts[-1:]
                h.releases.clear()
                resolver.main()
                self.assertIn("局部复用基础指纹不同", summary.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
