import json
import os
from pathlib import Path
import pty
import select
import shutil
import subprocess
import time

from test_cli import NativeCase
import bench


class NukeTests(NativeCase):
    def managed(self):
        self.fixture.invoke(["create", "bench", "sample", "--no-herdr", "--json"])
        (self.fixture.state / ".auto-prune").touch(mode=0o600)
        return self.fixture.checkout

    def fresh(self):
        root = self.fixture.root
        self.assertEqual(root.parent, Path(self.temporary.name))
        shutil.rmtree(root)
        self.fixture = bench.Fixture(root, self.reference, 10)
        self.fixture.env["BUN_RUNTIME_TRANSPILER_CACHE_PATH"] = str(root / "tmp/transpiler-cache")

    def terminal(self, command, branch="task/sample", approve=True, change=None):
        master, slave = pty.openpty()
        child = subprocess.Popen([*command, "nuke", "bench--sample", "--json"], cwd=self.fixture.repo, env=self.fixture.env,
                                 stdin=slave, stderr=slave, stdout=subprocess.PIPE, text=True)
        os.close(slave)
        prompt = bytearray()
        def read_until(text):
            deadline = time.monotonic() + 5
            while text not in prompt:
                remaining = deadline - time.monotonic()
                self.assertGreater(remaining, 0)
                self.assertTrue(select.select([master], [], [], remaining)[0])
                prompt.extend(os.read(master, 4096))
        try:
            read_until(b"Type the exact branch name")
            if change:
                change()
            os.write(master, (branch + "\n").encode())
            if branch == "task/sample":
                read_until(b"Delete this worktree and branch? [y/N]")
                os.write(master, b"yes\n" if approve else b"n\n")
            stdout, _ = child.communicate(timeout=10)
            return (child.returncode, json.loads(stdout), ""), bytes(prompt)
        finally:
            os.close(master)
            if child.poll() is None:
                child.kill()
                child.wait()

    def test_nuke_requires_explicit_target_and_confirmation_or_yes(self):
        self.managed()
        for args in [["nuke", "--json"], ["nuke", "@", "--json"], ["nuke", "bench--sample", "--force", "--json"],
                     ["nuke", "bench--sample", "--json"], ["nuke", "bench--sample", "--merged", "--json"],
                     ["nuke", "--merged", "--json"], ["remove", "bench--sample", "--merged", "--json"]]:
            result = self.compare(args)
            self.assertEqual(result[0], 1, args)
        self.assertEqual(self.compare(["nuke", "bench--sample", "--json"])[1]["error"]["code"], "CONFIRMATION_REQUIRED")
        self.assertEqual(self.compare(["nuke", "--merged", "--json"])[1]["error"]["code"], "CONFIRMATION_REQUIRED")
        self.assertTrue(self.fixture.checkout.is_dir())

    def run_native(self, args, cwd=None):
        return self.invoke([str(self.native)], args, cwd=cwd)

    def branch_exists(self, branch):
        return subprocess.run(["git", "-C", str(self.fixture.repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                              env=self.fixture.env).returncode == 0

    def commit_in(self, path, name):
        (path / name).write_text("not merged\n")
        self.fixture.git("-C", str(path), "add", name)
        self.fixture.git("-C", str(path), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", name)

    def test_yes_nukes_clean_merged_worktree_without_a_terminal(self):
        path = self.managed()
        code, payload, _ = self.run_native(["nuke", "bench--sample", "--yes", "--project", "bench", "--json"])
        self.assertEqual(code, 0, payload)
        self.assertIsNone(payload["data"]["envEdits"])  # a non-private baseline cannot be compared
        self.assertFalse(path.exists())
        self.fresh()
        path = self.managed()
        (self.fixture.repo / ".env").chmod(0o600)
        code, payload, _ = self.run_native(["nuke", "bench--sample", "--yes", "--json"])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["data"]["status"], "nuked")
        self.assertEqual(payload["data"]["envEdits"], [])
        self.assertFalse(path.exists())
        self.assertFalse(self.branch_exists("task/sample"))
        self.assertFalse((self.fixture.state / "bench--sample.json").exists())

    def test_yes_keeps_every_existing_check(self):
        path = self.managed()
        (path / "untracked.txt").write_text("work in progress\n")
        self.assertEqual(self.compare(["nuke", "bench--sample", "--yes", "--json"])[0], 1)
        (path / "untracked.txt").unlink()
        self.assertEqual(self.compare(["nuke", "bench--sample", "--yes", "--json"], cwd=path)[0], 1)
        self.commit_in(path, "feature.txt")
        result = self.compare(["nuke", "bench--sample", "--yes", "--json"])
        self.assertEqual(result[1]["error"]["phase"], "preflight")
        self.assertIn("unmerged commits", result[1]["error"]["message"])
        self.assertTrue(path.is_dir())
        self.assertTrue(self.branch_exists("task/sample"))

    def several(self):
        self.managed()
        (self.fixture.repo / ".env").chmod(0o600)
        for task in ["other", "dirty"]:
            self.fixture.invoke(["create", "bench", task, "--no-herdr", "--json"])
        self.commit_in(self.fixture.root / "trees/other", "feature.txt")
        (self.fixture.root / "trees/dirty/untracked.txt").write_text("work in progress\n")
        with (self.fixture.checkout / ".env").open("a") as env:
            env.write("LOCAL_ONLY=kept-private\n")

    def test_merged_nukes_only_clean_merged_worktrees_and_lists_the_rest(self):
        self.several()
        code, payload, _ = self.run_native(["nuke", "--merged", "--project", "elsewhere", "--yes", "--json"])
        self.assertEqual((code, payload["data"]["candidates"], payload["data"]["skipped"]), (0, [], []))
        code, payload, _ = self.run_native(["nuke", "--merged", "--yes", "--json"])
        self.assertEqual(code, 0, payload)
        data = payload["data"]
        self.assertEqual([c["id"] for c in data["candidates"]], ["bench--sample"])
        self.assertEqual(data["candidates"][0]["envEdits"], ["LOCAL_ONLY"])
        self.assertNotIn("kept-private", json.dumps(payload))
        self.assertEqual([r["status"] for r in data["results"]], ["nuked"])
        self.assertEqual(data["failed"], [])
        skipped = {s["id"]: s["reason"] for s in data["skipped"]}
        self.assertEqual(sorted(skipped), ["bench--dirty", "bench--other"])
        self.assertIn("unmerged commits", skipped["bench--other"])
        self.assertFalse(self.fixture.checkout.exists())
        self.assertFalse(self.branch_exists("task/sample"))
        for task in ["other", "dirty"]:
            self.assertTrue((self.fixture.root / f"trees/{task}").is_dir())
            self.assertTrue(self.branch_exists(f"task/{task}"))
            self.assertTrue((self.fixture.state / f"bench--{task}.json").exists())
        code, payload, _ = self.run_native(["nuke", "--merged", "--yes"])
        self.assertEqual(code, 0)
        self.assertIn("No merged, clean managed worktrees", payload)
        self.assertIn("bench--other", payload)

    def merged_terminal(self, answer):
        master, slave = pty.openpty()
        child = subprocess.Popen([str(self.native), "nuke", "--merged", "--json"], cwd=self.fixture.repo, env=self.fixture.env,
                                 stdin=slave, stderr=slave, stdout=subprocess.PIPE, text=True)
        os.close(slave)
        prompt = bytearray()
        try:
            deadline = time.monotonic() + 10
            while b"to delete these worktrees and branches: " not in prompt:
                remaining = deadline - time.monotonic()
                self.assertGreater(remaining, 0)
                self.assertTrue(select.select([master], [], [], remaining)[0])
                prompt.extend(os.read(master, 4096))
            os.write(master, (answer + "\n").encode())
            stdout, _ = child.communicate(timeout=20)
            return child.returncode, json.loads(stdout), bytes(prompt)
        finally:
            os.close(master)
            if child.poll() is None:
                child.kill()
                child.wait()

    def test_merged_terminal_confirmation_lists_everything_and_requires_the_count(self):
        self.several()
        for answer in ["", "yes", "2"]:
            code, payload, prompt = self.merged_terminal(answer)
            self.assertEqual((code, payload["outcome"]), (0, "cancelled"))
            self.assertTrue(self.fixture.checkout.is_dir())
        self.assertIn(b"bench--sample", prompt)
        self.assertIn(b"LOCAL_ONLY", prompt)
        self.assertNotIn(b"kept-private", prompt)
        self.assertIn(b"Kept (a check failed; nothing is forced)", prompt)
        self.assertIn(b"bench--other", prompt)
        code, payload, _ = self.merged_terminal("1")
        self.assertEqual((code, payload["outcome"]), (0, "completed"), payload)
        self.assertFalse(self.fixture.checkout.exists())
        self.assertTrue((self.fixture.root / "trees/other").is_dir())

    def test_typed_ancestry_merged_deletion_matches_source_and_keeps_main(self):
        results = []
        for command in [self.reference, [str(self.native)]]:
            self.fresh()
            path = self.managed()
            result, _ = self.terminal(command)
            self.assertEqual(result[0], 0)
            self.assertEqual(result[1]["data"]["status"], "nuked")
            self.assertFalse(path.exists())
            self.assertFalse((self.fixture.state / "bench--sample.json").exists())
            self.assertEqual(self.fixture.git("rev-parse", "main").strip(), self.fixture.commit)
            self.assertEqual(subprocess.run(["git", "-C", str(self.fixture.repo), "show-ref", "--verify", "--quiet", "refs/heads/task/sample"], env=self.fixture.env).returncode, 1)
            results.append(bench.normalize(list(result), self.fixture.root))
        self.assertEqual(results[0], results[1])

    def test_squash_merged_content_is_proven_before_exact_ref_deletion(self):
        results = []
        for command in [self.reference, [str(self.native)]]:
            self.fresh()
            path = self.managed()
            (path / "feature.txt").write_text("merged content\n")
            self.fixture.git("-C", str(path), "add", "feature.txt")
            self.fixture.git("-C", str(path), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "feature")
            self.fixture.git("merge", "--squash", "task/sample")
            self.fixture.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "squashed")
            result, prompt = self.terminal(command)
            self.assertEqual(result[0], 0)
            self.assertIn(b"Merged by content", prompt)
            self.assertEqual((self.fixture.repo / "feature.txt").read_text(), "merged content\n")
            results.append(bench.normalize(list(result), self.fixture.root))
        self.assertEqual(results[0], results[1])

    def test_wrong_branch_or_declined_second_confirmation_preserves_everything(self):
        path = self.managed()
        for command in [self.reference, [str(self.native)]]:
            for branch, approve in [("wrong-branch", True), ("task/sample", False)]:
                result, _ = self.terminal(command, branch, approve)
                self.assertEqual(result[0], 0)
                self.assertEqual(result[1]["outcome"], "cancelled")
                self.assertTrue(path.is_dir())
                self.assertTrue((self.fixture.state / "bench--sample.json").exists())

    def test_unmerged_commits_are_kept(self):
        path = self.managed()
        (path / "feature.txt").write_text("not merged\n")
        self.fixture.git("-C", str(path), "add", "feature.txt")
        self.fixture.git("-C", str(path), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "feature")
        result = self.compare(["nuke", "bench--sample", "--json"])
        self.assertEqual(result[1]["error"]["phase"], "preflight")
        self.assertIn("unmerged commits", result[1]["error"]["message"])
        self.assertTrue(path.is_dir())

    def test_branch_tip_moving_during_confirmation_refuses_deletion(self):
        results = []
        for command in [self.reference, [str(self.native)]]:
            self.fresh()
            path = self.managed()
            tree = self.fixture.git("rev-parse", "main^{tree}").strip()
            commit = self.fixture.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit-tree", tree,
                                      "-p", self.fixture.commit, "-m", "moved during prompt").strip()
            def change():
                self.fixture.git("update-ref", "refs/heads/task/sample", commit, self.fixture.commit)
            result, _ = self.terminal(command, change=change)
            self.assertEqual(result[0], 1, result)
            self.assertTrue(path.is_dir())
            self.assertTrue((self.fixture.state / "bench--sample.json").exists())
            self.assertEqual(self.fixture.git("rev-parse", "task/sample").strip(), commit)
            results.append(bench.normalize(list(result), self.fixture.root))
        self.assertEqual(results[0], results[1])
