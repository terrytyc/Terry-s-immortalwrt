import importlib.util
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / "scripts" / "cleanup-release-storage.py"
spec = importlib.util.spec_from_file_location("cleanup_storage", path)
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)
NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)
SHA = "a" * 40
MAIN = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": SHA}}


def release(stage="firmware", days=32, draft=False):
    tag = ("terry-ci-firmware-17-2" if stage == "firmware" else "terry-ci-checkpoint-" + stage + "-17-2-" + "a" * 64)
    if stage == "packages":
        tag += "-" + "b" * 64
    created = NOW - timedelta(days=days)
    return {"id": 57, "name": tag, "tag_name": tag, "prerelease": True, "draft": draft, "target_commitish": SHA,
            "author": {"login": "github-actions[bot]", "type": "Bot", "id": 41898282},
            "created_at": created.isoformat(), "published_at": None if draft else (created + timedelta(minutes=5)).isoformat(),
            "body": f"terry-ci-payload-v1 repo={storage.REPO} run=17 attempt=2 sha={SHA} tag={tag}"}


def origin(record):
    created = datetime.fromisoformat(record["created_at"])
    return {"id": 17, "run_attempt": 2, "head_sha": SHA, "status": "completed", "repository": {"id": 123},
            "event": "workflow_dispatch", "head_branch": "main", "path": ".github/workflows/build-router.yml",
            "head_repository": {"id": 123}, "run_started_at": (created - timedelta(minutes=2)).isoformat(),
            "updated_at": (created + timedelta(hours=1)).isoformat()}


class CleanupTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(storage.resolver, "checkout_revision", return_value=SHA))

    def test_main_revalidation_always_asks_github_and_only_reuses_an_acknowledged_etag(self):
        def response(ref, etag=None):
            res = io.BytesIO(json.dumps(ref).encode())
            res.status = 200
            res.headers = {"ETag": etag} if etag else {}
            return res

        def unchanged():
            return storage.HTTPError("https://example.invalid", 304, "", {}, None)

        moved = dict(MAIN, object={"type": "commit", "sha": "b" * 40})
        replies = [response(MAIN), response(MAIN, '"v1"'), unchanged(), response(moved, '"v2"'), unchanged()]
        with patch.dict(os.environ, GH_TOKEN="fixture"), patch.object(storage, "urlopen", side_effect=replies) as calls:
            cache = {}
            for _ in range(3):
                storage.require_current_main(cache)
            with self.assertRaisesRegex(ValueError, "tip of main"):
                storage.require_current_main(cache)
            with self.assertRaisesRegex(RuntimeError, "main"):
                storage.require_current_main({})
        self.assertEqual([c.args[0].get_header("If-none-match") for c in calls.call_args_list],
                         [None, None, '"v1"', '"v1"', None])

    def test_invalid_main_ref_is_never_accepted(self):
        for ref in (None, [], {}, dict(MAIN, ref="refs/heads/other"), dict(MAIN, object=None),
                    dict(MAIN, object={"type": "tag", "sha": SHA})):
            with self.subTest(ref=ref), patch.object(storage, "api", return_value=ref), self.assertRaises(ValueError):
                storage.require_current_main({})

    def test_catalog_get_retries_only_transient_errors(self):
        def http(code):
            return storage.HTTPError("https://example.invalid", code, "", {}, None)

        def response():
            res = io.BytesIO(b'{"id":17}')
            res.status = 200
            return res

        with patch.dict(os.environ, GH_TOKEN="fixture"), patch.object(storage.time, "sleep") as pause:
            for exc in (TimeoutError(), ConnectionResetError(), storage.http.client.IncompleteRead(b""),
                        http(408), http(429), http(502)):
                pause.reset_mock()
                with patch.object(storage, "urlopen", side_effect=[exc, response()]) as request:
                    self.assertEqual(storage.api(), {"id": 17})
                    self.assertEqual(request.call_count, 2)
                    pause.assert_called_once_with(1)
            with patch.object(storage, "urlopen", side_effect=TimeoutError) as request:
                pause.reset_mock()
                with self.assertRaises(TimeoutError):
                    storage.api(missing_ok=True)
                self.assertEqual(request.call_count, 3)
                self.assertEqual([c.args[0] for c in pause.call_args_list], [1, 2])
            for code, method in ((404, "GET"), (403, "GET"), (500, "DELETE")):
                with patch.object(storage, "urlopen", side_effect=http(code)) as request:
                    with self.assertRaises(storage.HTTPError):
                        storage.api(method=method)
                    request.assert_called_once()
            with patch.object(storage, "urlopen", side_effect=http(404)) as request:
                self.assertIsNone(storage.api(missing_ok=True))
                request.assert_called_once()

    def test_invalid_catalog_body_never_means_a_missing_release(self):
        def response(raw, status=200):
            res = io.BytesIO(raw)
            res.status = status
            return res
        with patch.dict(os.environ, GH_TOKEN="fixture"), patch.object(storage.time, "sleep"):
            for body, status in ((b"", 200), (b"", 204), (b'{"id":', 200), (b"null", 200), (b"\xff", 200)):
                replies = [response(body, status), response(b'{"id":17}')]
                with self.subTest(body=body, status=status), patch.object(storage, "urlopen", side_effect=replies) as get:
                    self.assertEqual(storage.api(missing_ok=True), {"id": 17})
                    self.assertEqual(get.call_count, 2)
            with patch.object(storage, "urlopen", side_effect=lambda *a, **kw: response(b"")) as get:
                with self.assertRaises(ValueError):
                    storage.api(missing_ok=True)
                self.assertEqual(get.call_count, 3)
            with patch.object(storage, "urlopen", return_value=response(b"", 204)) as delete:
                self.assertIsNone(storage.api(method="DELETE"))
                delete.assert_called_once()
            with patch.object(storage, "urlopen", return_value=response(b"{")) as delete:
                with self.assertRaises(ValueError):
                    storage.api(method="DELETE")
                delete.assert_called_once()

    def test_actions_pages_share_one_retry_budget_for_json_transport_and_counts(self):
        def response(raw):
            res = io.BytesIO(raw)
            res.status = 200
            return res

        with patch.dict(os.environ, GH_TOKEN="fixture"), patch.object(storage.time, "sleep") as pause:
            for key in ("jobs", "artifacts", "workflow_runs"):
                for body in (b'{"total_count":', b"\xff", b"null"):
                    pause.reset_mock()
                    with self.subTest(key=key, body=body), patch.object(
                            storage, "urlopen", side_effect=lambda *a, **kw: response(body)) as get:
                        with self.assertRaises((ValueError, storage.http.client.HTTPException)):
                            list(storage.pages("/actions/catalog", key))
                        self.assertEqual(get.call_count, 3)
                        self.assertEqual([call.args[0] for call in pause.call_args_list], [1, 2])
            for code in (403, 404):
                error = storage.HTTPError("https://example.invalid", code, "", {}, None)
                with patch.object(storage, "urlopen", side_effect=error) as get:
                    with self.assertRaises(storage.HTTPError):
                        list(storage.pages("/actions/artifacts", "artifacts"))
                    get.assert_called_once()
            for last in (b"{", b'{"total_count":1,"artifacts":[{"id":17}]}'):
                replies = [TimeoutError(), response(b'{"total_count":1,"artifacts":[]}'), response(last)]
                with patch.object(storage, "urlopen", side_effect=replies) as get:
                    rows = storage.pages("/actions/artifacts", "artifacts")
                    if last == b"{":
                        with self.assertRaises(ValueError):
                            list(rows)
                    else:
                        self.assertEqual(list(rows), [{"id": 17}])
                    self.assertEqual(get.call_count, 3)

    def test_exact_retention_windows(self):
        expected = {"source": 7, "toolchain": 30, "llvm": 30, "rust": 30, "packages": 30, "firmware": 7}
        for stage, days in expected.items():
            for draft in (True, False):
                r = release(stage, days, draft)
                stamp = datetime.fromisoformat(r["published_at"] or r["created_at"])
                self.assertIsNone(storage.expired(r, stamp + timedelta(days=days, seconds=-1)))
                self.assertEqual(bool(storage.expired(r, stamp + timedelta(days=days))), draft or stage != "firmware")

    def test_fallback_artifact_retention(self):
        action = path.parents[1] / ".github/actions/save-state/action.yml"
        retention = [line.strip() for line in action.read_text().splitlines()
                     if line.strip().startswith("retention-days:")]
        self.assertEqual(retention, ["retention-days: ${{ inputs.stage == 'source' && 7 || 30 }}"])
        firmware = path.parents[1] / ".github/workflows/firmware.yml"
        self.assertEqual([line.strip() for line in firmware.read_text().splitlines()
                          if line.strip().startswith("retention-days:")], ["retention-days: 7"])

    def test_wrong_bot_identity_marker_tag_and_release_type_are_preserved(self):
        for update in ({"prerelease": False}, {"draft": None}, {"published_at": None}, {"name": "custom"},
                       {"body": "user notes"}, {"target_commitish": "main"}, {"created_at": "bad"},
                       {"author": {"login": "github-actions[bot]", "id": 123, "type": "Bot"}},
                       {"tag_name": "terry-ci-checkpoint-packages-17-2-" + "a" * 64},
                       {"tag_name": "terry-ci-firmware-17-2-" + "b" * 64}):
            with self.subTest(update=update):
                self.assertIsNone(storage.expired(dict(release(), **update), NOW, rotate=True))
        r = release(draft=True)
        self.assertIsNone(storage.expired(dict(r, published_at=r["created_at"]), NOW))

    def simulate(self, r, run=None, changes=None, latest=None, *, tag_exists=True, tag_error=None):
        run = origin(r) if run is None else run
        tag = r["tag_name"]
        ref = {"ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": SHA}}
        if changes:
            ref.update(changes)
        actions = []
        winner = {"id": 58, "tag_name": "terry-ci-firmware-18-1", "target_commitish": SHA}

        def api(path, *, method="GET", missing_ok=False, revalidate=None):
            if path == "/git/ref/heads/main":
                return MAIN
            if method == "GET" and path == "/releases/58":
                return winner
            if path == "/git/ref/tags/" + winner["tag_name"]:
                return {"ref": "refs/tags/" + winner["tag_name"], "object": {"type": "commit", "sha": SHA}}
            if method == "DELETE":
                self.assertEqual(path, "/releases/57")
                actions.append("release")
                return
            if path == "/releases/57":
                return r if latest is None else latest
            if path == "/actions/runs/17/attempts/2":
                return run
            self.assertEqual(path, "/git/ref/tags/" + tag)
            return ref if tag_exists else None

        with patch.object(storage, "api", side_effect=api), \
                patch.object(storage, "delete_tag", side_effect=tag_error or (lambda t, s: actions.append((t, s)))):
            plan = {("release", r["id"]): (("release", winner),)} if tag.startswith("terry-ci-firmware-") else {}
            storage.cleanup([r], 123, NOW, plan)
        return actions

    def test_immutable_release_warns_about_a_remaining_tag(self):
        r = dict(release(), immutable=True)
        with patch("sys.stdout", new_callable=io.StringIO) as output, self.assertRaises(RuntimeError):
            self.simulate(r, tag_error=OSError("interrupted"))
        self.assertIn("Check remaining tag " + r["tag_name"] + " against " + SHA, output.getvalue())

    def test_drafts_and_published_releases(self):
        ordinary = release()
        expected = (ordinary["tag_name"], SHA)
        self.assertEqual(self.simulate(ordinary), [expected, "release"])
        legacy = dict(ordinary, body=ordinary["body"].replace("terry-ci-payload-v1", "terry-ci-private-payload-v1"))
        self.assertEqual(self.simulate(legacy), [])
        self.assertEqual(self.simulate(dict(ordinary, immutable=True)), ["release", expected])
        self.assertEqual(self.simulate(release("source", 3, draft=True), tag_exists=False), [])
        self.assertEqual(self.simulate(release("source", 7, draft=True), tag_exists=False), ["release"])

    def test_edited_release_moved_tag_or_wrong_run_are_preserved(self):
        r = release()
        self.assertEqual(self.simulate(r, latest=dict(r, body="edited by project")), [])
        self.assertEqual(self.simulate(r, changes={"object": {"type": "tag", "sha": SHA}}), [])
        self.assertEqual(self.simulate(r, changes={"object": {"type": "commit", "sha": "c" * 40}}), [])
        for fields in ({"id": 18}, {"run_attempt": 1}, {"head_sha": "f" * 40}, {"repository": {"id": 42}},
                       {"head_repository": {"id": 42}}, {"status": "in_progress"},
                       {"event": "pull_request"}, {"head_branch": "feature"},
                       {"updated_at": (NOW - timedelta(days=40)).isoformat()}, {"run_started_at": NOW.isoformat()}):
            self.assertEqual(self.simulate(r, run=dict(origin(r), **fields)), [])

    def test_public_repository_cleanup_and_foreign_repository_rejection(self):
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "elsewhere/fork"}), patch.object(storage, "api") as api:
            with self.assertRaises(ValueError):
                storage.main()
            api.assert_not_called()
        repo = {"id": 123, "private": False, "full_name": storage.REPO}
        env = {"GITHUB_REPOSITORY": storage.REPO, "GITHUB_REPOSITORY_ID": "123"}
        idle = {"total_count": 0, "workflow_runs": []}
        responses = [repo] + [idle] * 5 + [
            [], {"artifacts": [], "total_count": 0}]
        with patch.dict(os.environ, env), patch.object(storage, "api", side_effect=responses) as api:
            storage.main()
            self.assertEqual(api.call_count, len(responses))
        active = dict(id=7, path=storage.resolver.PREBUILD, head_branch="main", status="requested", event="schedule")
        with patch.dict(os.environ, env), patch.object(storage, "api", side_effect=[
                repo, {"total_count": 1, "workflow_runs": [active]}]) as api:
            storage.main()
            self.assertEqual(api.call_count, 2)
        with patch.dict(os.environ, env), patch.object(storage, "api", return_value=dict(repo, id=124)) as api:
            with self.assertRaises(ValueError):
                storage.main()
            api.assert_called_once_with()

    def test_repository_scan_ignores_other_events_and_does_not_block_itself(self):
        def api(path, **kwargs):
            state = path.split("status=")[1].split("&")[0]
            runs = [dict(id=i, path=".github/workflows/" + workflow, head_branch="main", status=state, event=event)
                    for i, (workflow, event) in enumerate([("check-fixes.yml", "push"), ("cleanup-storage.yml", "schedule"),
                        ("build-router.yml", "pull_request"), ("build.yml", "workflow_dispatch"), ("prebuild.yml", "schedule")], 1)]
            return {"total_count": len(runs), "workflow_runs": runs}
        with patch.object(storage, "api", side_effect=api) as calls:
            self.assertFalse(storage.build_active(formal_only=True))
            self.assertEqual([call.args[0] for call in calls.call_args_list],
                             [f"/actions/runs?branch=main&status={state}&per_page=100&page=1"
                              for state in ("requested", "waiting", "pending", "queued", "in_progress")])
            self.assertTrue(storage.build_active())

    def test_busy_formal_build_on_second_page_and_invalid_listings(self):
        run = dict(id=101, path=".github/workflows/build-router.yml", event="workflow_dispatch",
                   status="requested", head_branch="main")
        first = [dict(run, id=i, path=".github/workflows/check-fixes.yml") for i in range(1, 101)]
        with patch.object(storage, "api", side_effect=[dict(total_count=101, workflow_runs=rows)
                                                       for rows in (first, [run])]) as get:
            self.assertTrue(storage.build_active(formal_only=True))
            self.assertEqual(get.call_count, 2)
        for rows in ([], first[:1] * 2, [dict(run, path=None)], [dict(run, status=None)], [dict(run, event="")]):
            page = dict(total_count=len(rows) or 1, workflow_runs=rows)
            with self.subTest(rows=rows), patch.object(storage, "api", return_value=page), \
                    patch.object(storage.time, "sleep"), self.assertRaises(ValueError):
                storage.build_active()

    def test_all_pending_builds_defer_cleanup(self):
        for workflow in storage.resolver.WORKFLOW_EVENTS:
            for state in ("requested", "waiting", "pending", "queued", "in_progress"):
                def active(path, **kwargs):
                    event = "schedule" if workflow == storage.resolver.PREBUILD else "workflow_dispatch"
                    runs = [dict(id=7, path=workflow, head_branch="main", status=state,
                                 event=event)] if f"status={state}&" in path else []
                    return {"total_count": len(runs), "workflow_runs": runs}
                with self.subTest(workflow=workflow, state=state), patch.object(storage, "api", side_effect=active):
                    self.assertTrue(storage.build_active())

    def test_expired_prebuild_checkpoint_requires_the_scheduled_workflow(self):
        r = release("packages")
        run = dict(origin(r), path=".github/workflows/prebuild.yml", event="schedule")
        self.assertEqual(self.simulate(r, run), [(r["tag_name"], SHA), "release"])
        for fields in ({"path": ".github/workflows/build-router.yml"}, {"path": ".github/workflows/other.yml"},
                       {"event": "workflow_dispatch"}, {"status": "in_progress"}):
            self.assertFalse(self.simulate(r, dict(run, **fields)))

    def firmware(self, number, days, *, attempt=2):
        r = release(days=days)
        tag = f"terry-ci-firmware-{number}-{attempt}"
        identity = f"repo={storage.REPO} run={number} attempt={attempt} sha={SHA} tag={tag}"
        r.update(id=100 + number, name=tag, tag_name=tag, body="terry-ci-payload-v1 " + identity)
        date = storage.utc(r["published_at"]).astimezone(storage.BEIJING)
        name = f"terry-immortalwrt-25.12.3-x86_64_ext4_efi-{date:%Y%m%d}"
        r["assets"] = [{"name": n, "uploader": {"id": 41898282}, "state": "uploaded",
                        "size": 123, "digest": "sha256:" + "a" * 64} for n in ("manifest.json", name + ".zip")]
        run = dict(origin(r), id=number, run_number=number, run_attempt=attempt,
                   conclusion="success", path=".github/workflows/build-router.yml")
        return r, run

    def firmware_api(self, builds, overrides=None):
        def api(path="", **kwargs):
            if overrides and path in overrides:
                return overrides[path]
            if path == "/git/ref/heads/main":
                return MAIN
            for r, run in builds:
                if path == "/git/ref/tags/" + r["tag_name"]:
                    return {"ref": "refs/tags/" + r["tag_name"], "object": {"type": "commit", "sha": SHA}}
                if path == f"/actions/runs/{run['id']}/attempts/{run['run_attempt']}":
                    return run
                if path == f"/releases/{r['id']}":
                    return r
            if path.startswith("/actions/runs/") and kwargs.get("missing_ok"):
                return None
            self.fail(path)
        return patch.object(storage, "api", side_effect=api)

    def test_prebuild_can_never_replace_a_firmware_copy(self):
        old, recent = self.firmware(1, 4), self.firmware(2, 1)
        for event in ("schedule", "workflow_dispatch"):
            with self.subTest(event=event), self.firmware_api([old, recent]):
                recent[1].update(path=".github/workflows/prebuild.yml", event=event)
                self.assertFalse(storage.firmware_rotation([old[0], recent[0]], 123, NOW))
            r = release()
            self.assertFalse(self.simulate(r, dict(origin(r), path=".github/workflows/prebuild.yml", event=event)))

    def test_only_the_current_formal_workflow_can_replace_firmware(self):
        old, new = self.firmware(1, 7), self.firmware(2, 3)
        releases = [new[0], old[0]]
        with self.firmware_api([old, new]):
            self.assertEqual(storage.firmware_rotation(releases, 123, NOW).keys(), {("release", 101)})
            for run in (old[1], new[1]):
                with patch.dict(run, path=".github/workflows/build.yml"):
                    self.assertFalse(storage.firmware_rotation(releases, 123, NOW))
            with patch.dict(new[1], conclusion="failure"):
                self.assertFalse(storage.firmware_rotation(releases, 123, NOW))

    def test_deleted_run_can_neither_replace_nor_retire_published_firmware(self):
        builds = [self.firmware(1, 40), self.firmware(2, 1)]
        for number in (1, 2):
            missing = {f"/actions/runs/{number}/attempts/2": None}
            with self.subTest(missing=number), self.firmware_api(builds, missing):
                self.assertFalse(storage.firmware_rotation([r for r, _ in builds], 123, NOW))

    def test_latest_verified_release_survives_a_newer_failure_or_incomplete_zip(self):
        old, previous, new, other = builds = [self.firmware(i, days) for i, days in [(1, 6), (2, 5), (3, 2), (4, 1)]]
        with self.firmware_api(builds):
            r, run = other
            run["conclusion"] = "failure"
            self.assertEqual(storage.firmware_rotation([new[0], r, old[0], previous[0]], 123, NOW).keys(),
                             {("release", 101), ("release", 102)})
            run["conclusion"] = "success"
            r["assets"].pop()
            self.assertEqual(storage.firmware_rotation([old[0], previous[0], r], 123, NOW).keys(), {("release", 101)})
        with patch.object(storage, "api") as unused:
            storage.cleanup([old[0], previous[0]], 123, NOW)
            unused.assert_not_called()

    def test_github_manages_temporary_firmware_without_replacing_the_last_release(self):
        old, run = self.firmware(1, 84)
        artifacts = [{"id": i, "name": f"terry-immortalwrt-25.12.3-x86_64_ext4_efi-20261210-attempt-{i}", "expired": False,
                      "created_at": (NOW - timedelta(hours=i)).isoformat(),
                      "digest": "sha256:" + "d" * 64, "size_in_bytes": 456,
                      "workflow_run": {"id": i, "head_sha": SHA, "head_branch": "main",
                                       "repository_id": 123, "head_repository_id": 123}} for i in (2, 3)]
        env = {"GITHUB_REPOSITORY": storage.REPO, "GITHUB_REPOSITORY_ID": "123"}
        with patch.dict(os.environ, env), patch.object(storage, "build_active", return_value=False) as busy, \
                patch.object(storage, "pages", side_effect=[[old], artifacts]), \
                patch.object(storage, "datetime", wraps=datetime) as clock, \
                self.firmware_api([(old, run)], {"": {"id": 123, "full_name": storage.REPO}}) as api:
            clock.now.return_value = NOW
            storage.main()
            busy.assert_called_once_with()
            api.assert_called_once_with()
            self.assertFalse(any(call.kwargs.get("method") == "DELETE" for call in api.call_args_list))

    def test_resume_after_tag_deletion_and_failed_release_delete(self):
        old, new = builds = [self.firmware(1, 5), self.firmware(2, 1)]
        releases = [old[0], new[0]]
        tag = old[0]["tag_name"]
        missing = {"/git/ref/tags/" + tag: None}
        with self.firmware_api(builds) as mock_api, patch.object(storage, "delete_tag") as remove_tag:
            read = mock_api.side_effect

            def fail_once(path, **kwargs):
                if kwargs.get("method") == "DELETE":
                    raise OSError("temporary error")
                return read(path, **kwargs)

            mock_api.side_effect = fail_once
            plan = storage.firmware_rotation(releases, 123, NOW)
            with self.assertRaises(RuntimeError):
                storage.cleanup(releases, 123, NOW, plan)
            remove_tag.assert_called_once_with(tag, SHA)

        with self.firmware_api(builds, missing) as mock_api, patch.object(storage, "delete_tag") as remove_tag:
            plan = storage.firmware_rotation(releases, 123, NOW)
            self.assertEqual(plan.keys(), {("release", 101)})
            storage.cleanup(releases, 123, NOW, plan)
            remove_tag.assert_not_called()
            self.assertEqual([call.args[0] for call in mock_api.call_args_list if call.kwargs.get("method") == "DELETE"],
                             ["/releases/101"])

    def test_untagged_firmware_requires_a_newer_verified_durable_copy(self):
        old, new = builds = [self.firmware(1, 5), self.firmware(2, 1)]
        releases = [old[0], new[0]]
        old_tag = "/git/ref/tags/" + old[0]["tag_name"]
        new_tag = "/git/ref/tags/" + new[0]["tag_name"]
        with self.firmware_api(builds, {old_tag: None}):
            self.assertFalse(storage.firmware_rotation([old[0]], 123, NOW))
            for fields in ({"body": "edited"}, {"assets": []}, {"immutable": True}):
                with self.subTest(fields=fields), patch.dict(old[0], fields):
                    self.assertFalse(storage.firmware_rotation(releases, 123, NOW))
        for overrides in ({new_tag: None}, {old_tag: None, "/releases/102": None},
                          {old_tag: {"ref": "refs/tags/" + old[0]["tag_name"],
                                     "object": {"sha": "b" * 40, "type": "commit"}}}):
            with self.subTest(overrides=overrides), self.firmware_api(builds, overrides):
                self.assertFalse(storage.firmware_rotation(releases, 123, NOW))

    def test_retargeted_firmware_tag_after_listing_blocks_rotation(self):
        old, new = self.firmware(1, 4), self.firmware(2, 1)
        tag = new[0]["tag_name"]
        for target in ({"type": "commit", "sha": "b" * 40}, {"type": "tag", "sha": SHA}, None):
            with self.subTest(target=target), self.firmware_api([old, new]) as mock_api:
                read = mock_api.side_effect
                queried = False

                def changed(path, **kwargs):
                    nonlocal queried
                    if path == "/releases/102":
                        queried = True
                    if queried and path == "/git/ref/tags/" + tag:
                        return {"ref": "refs/tags/" + tag, "object": target}
                    return read(path, **kwargs)

                mock_api.side_effect = changed
                self.assertFalse(storage.firmware_rotation([old[0], new[0]], 123, NOW))
                self.assertTrue(queried)

    def test_download_count_does_not_invalidate_firmware_winner(self):
        old, new = self.firmware(1, 4), self.firmware(2, 1)
        downloaded = dict(new[0], assets=[dict(a, download_count=1) for a in new[0]["assets"]])
        with self.firmware_api([old, new], {"/releases/102": downloaded}):
            self.assertEqual(storage.firmware_rotation([old[0], new[0]], 123, NOW).keys(), {("release", 101)})
            with patch.dict(downloaded["assets"][0], size=456):
                self.assertFalse(storage.firmware_rotation([old[0], new[0]], 123, NOW))

    def test_changed_or_missing_winner_prevents_firmware_rotation(self):
        old, new = self.firmware(1, 4), self.firmware(2, 1)
        for current in (None, dict(new[0], assets=[])):
            with self.subTest(missing=current is None), self.firmware_api([old, new], {"/releases/102": current}):
                self.assertFalse(storage.firmware_rotation([old[0], new[0]], 123, NOW))

    def test_last_check_protects_old_firmware_if_the_successor_disappears(self):
        builds = [self.firmware(1, 5), self.firmware(2, 3)]
        releases = [b[0] for b in builds]
        with self.firmware_api(builds):
            plan = storage.firmware_rotation(releases, 123, NOW)
        self.assertEqual(plan.keys(), {("release", 101)})
        with self.firmware_api(builds, {"/releases/102": None}) as api, patch.object(storage, "delete_tag") as remove:
            storage.cleanup(releases, 123, NOW, plan)
            self.assertTrue(any(call.args[0] == "/releases/102" for call in api.call_args_list))
            remove.assert_not_called()
            self.assertFalse(any(call.kwargs.get("method") == "DELETE" for call in api.call_args_list))

    def test_published_orphans_need_a_strictly_newer_verified_release(self):
        old, latest = self.firmware(1, 40), self.firmware(2, 1)
        builds = [old, latest]
        for status in ("failure", "cancelled"):
            with self.subTest(status=status), patch.dict(old[1], conclusion=status), self.firmware_api(builds):
                self.assertFalse(storage.firmware_rotation([old[0]], 123, NOW))
                candidates = storage.firmware_rotation([old[0], latest[0]], 123, NOW)
                self.assertEqual(candidates.keys(), {("release", old[0]["id"])})
            with patch.dict(latest[1], conclusion=status), self.firmware_api(builds):
                self.assertFalse(storage.firmware_rotation([old[0], latest[0]], 123, NOW))
        same_time = self.firmware(3, 40)
        with patch.dict(old[1], conclusion="cancelled"), self.firmware_api([old, same_time]):
            self.assertFalse(storage.firmware_rotation([old[0], same_time[0]], 123, NOW))

    def test_failed_release_rotation_keeps_unknown_or_edited_copies(self):
        old, latest = self.firmware(1, 10), self.firmware(2, 1)
        old[1]["conclusion"] = "failure"
        builds = [old, latest]
        def candidates():
            return storage.firmware_rotation([old[0], latest[0]], 123, NOW)

        for obj, fields in ((old[0], {"body": "edited"}), (old[0], {"assets": []}),
                            (old[1], {"status": "in_progress"}), (old[1], {"conclusion": "skipped"}),
                            (old[1], {"head_branch": "other"}), (old[1], {"run_attempt": 3}),
                            (latest[1], {"conclusion": "failure"})):
            with self.subTest(fields=fields), patch.dict(obj, fields), self.firmware_api(builds):
                self.assertFalse(candidates())
        with self.firmware_api(builds, {"/releases/102": None}):
            self.assertFalse(candidates())
        with self.firmware_api(builds, {"/git/ref/tags/" + old[0]["tag_name"]: {"ref": "other"}}):
            self.assertFalse(candidates())

    def test_retry_supersedes_only_a_previous_successful_attempt(self):
        first = self.firmware(8, 1, attempt=1)
        retry = self.firmware(8, 0.8, attempt=2)
        retry[0]["id"] = 118
        for r, _ in (first, retry):
            r["assets"][1]["name"] = "terry-immortalwrt-25.12.2-x86_64_ext4_efi-20261210.zip"
        releases = [retry[0], first[0]]
        with self.firmware_api([first, retry]):
            with patch.dict(retry[1], conclusion="failure"):
                self.assertFalse(storage.firmware_rotation(releases, 123, NOW))
            self.assertEqual(storage.firmware_rotation(releases, 123, NOW).keys(), {("release", 108)})

    def test_release_names_rotate_by_run_even_on_the_same_day(self):
        builds = [self.firmware(i, days) for i, days in [(1, 6), (2, 1), (3, 0.9), (4, 0.8)]]
        name = "terry-immortalwrt-25.12.2-x86_64_ext4_efi-20261210.zip"
        for r, _ in builds[1:]:
            r["assets"][1]["name"] = name

        def rotation():
            return storage.firmware_rotation([b[0] for b in builds], 123, NOW).keys()

        with self.firmware_api(builds):
            superseded = {("release", 101), ("release", 103)}
            self.assertEqual(rotation(), superseded | {("release", 102)})
            builds[1][0]["assets"][1]["name"] = "immortalwrt-x86-64-uefi-2026-12-10-2-attempt-2.zip"
            self.assertEqual(rotation(), superseded)
            for bad in ("20261210-attempt-2", "20261209", "20261211", "20260230", "2026-12-10"):
                builds[1][0]["assets"][1]["name"] = name.replace("20261210", bad)
                self.assertEqual(rotation(), superseded)

    def test_atomic_tag_lease_preserves_concurrent_replacement(self):
        # Redirect the production HTTPS URL to an isolated bare repository; no network traffic.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            remote = root / "remote.git"
            work = root / "work"
            subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
            subprocess.run(["git", "init", "-q", work], check=True)
            git = ["git", "-C", str(work)]
            for key, value in (("user.name", "QA"), ("user.email", "qa@example.invalid"), ("commit.gpgSign", "false"),
                               ("url." + remote.as_uri() + ".insteadOf", "https://github.com/" + storage.REPO + ".git")):
                subprocess.run([*git, "config", key, value], check=True)
            tag = "terry-ci-firmware-17-2"
            ref = "refs/tags/" + tag
            def commit():
                subprocess.run([*git, "commit", "-qm", "test", "--allow-empty"], check=True)
                return subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
            old = commit()
            new = commit()
            subprocess.run([*git, "push", "-q", str(remote), new + ":" + ref], check=True)
            with patch.dict(os.environ, {"GIT_DIR": str(work / ".git"), "GIT_ALLOW_PROTOCOL": "file"}):
                with self.assertRaises(subprocess.CalledProcessError):
                    storage.delete_tag(tag, old)
                self.assertEqual(subprocess.check_output(["git", "ls-remote", str(remote), ref], text=True).split()[0], new)
                storage.delete_tag(tag, new)
                self.assertEqual(subprocess.check_output(["git", "ls-remote", str(remote), ref]), b"")


if __name__ == "__main__":
    unittest.main()
