import json

from test_cli import NativeCase
import bench


class ProjectPreviewTests(NativeCase):
    def project(self, *args, cwd=None, **env):
        before = bench.readonly_snapshot(self.fixture)
        result = self.invoke([str(self.native)], ["project", *args], cwd=cwd, **env)
        self.assertEqual(bench.readonly_snapshot(self.fixture), before)
        self.assertFalse((self.fixture.root / "home/forbidden-service").exists())
        self.assertFalse(self.fixture.state.exists())
        return result

    def configure(self, **changes):
        path = self.fixture.root / "config/graftr/projects.json"
        config = json.loads(path.read_text())
        config.update(changes.pop("top", {}))
        config["projects"]["bench"].update(changes)
        path.write_text(json.dumps(config))

    def test_configured_repository_from_any_folder_projects_names_only(self):
        self.configure(
            top={"herdr": "auto"}, autoSetup=True, httpsPorts=[5200, 5300], ports={"db": [6000, 6100]},
            url="https://dev.example.test:{{httpsPort}}", branchName="{{project}}/{{task}}",
            envOverrides={"PORT": "{{localPort}}", "APP_MODE": "synthetic-private"},
            hooks={"afterEnvironment": [{"name": "seed", "command": ["private-hook", "--synthetic-private"]}],
                   "afterDependencies": [{"name": "publish", "command": ["private-hook"]}],
                   "cleanup": [{"name": "unpublish", "command": ["private-hook"]}]})
        nested = self.fixture.repo / "nested/dir"
        nested.mkdir(parents=True)
        linked = self.fixture.root / "linked"
        self.fixture.git("worktree", "add", "-qb", "feature/linked", str(linked))
        expected = {
            "schemaVersion": 1, "project": "bench", "repo": str(self.fixture.repo), "herdr": "auto",
            "autoSetup": True, "branchTemplate": "{{project}}/{{task}}",
            "worktreePath": str(self.fixture.root / "trees") + "/{{task}}",
            "setup": {"installer": "sh", "tabs": ["agent", "editor", "terminal", "server"], "environment": True,
                      "ports": ["local", "https", "db"], "url": True, "hooks": 2},
        }
        for cwd, args in [(self.fixture.repo, []), (nested, ["@"]), (linked, []),
                          (self.fixture.root, [str(nested)]), (self.fixture.root, ["./linked"])]:
            result = self.project(*args, "--json", cwd=cwd, PATH="/no-executables-here:/usr/bin:/bin")
            self.assertEqual((result[0], result[2]), (0, ""), result)
            envelope = result[1]
            self.assertEqual((envelope["command"], envelope["ok"], envelope["outcome"], envelope["error"]),
                             ("project", True, "completed", None))
            self.assertEqual(envelope["data"], expected)
            text = json.dumps(envelope)
            for private in ["synthetic-private", "private-hook", "mkdir", "install-count", ".env", "SECRET"]:
                self.assertNotIn(private, text)
        result = self.project(cwd=nested, COLUMNS="120")
        self.assertEqual(result[0], 0, result)
        for value in ["bench: configured project", "Installer: sh", "Tabs: agent, editor, terminal, server",
                      "Ports: local, https, db", "Setup hooks: 2", "set up automatically"]:
            self.assertIn(value, result[1])
        for private in ["synthetic-private", "private-hook", "mkdir"]:
            self.assertNotIn(private, result[1])

    def test_herdr_off_and_minimal_profiles_report_outcomes(self):
        self.configure(envOverrides={}, installCommand=None, envSource=None, installOutputs=None)
        path = self.fixture.root / "config/graftr/projects.json"
        config = json.loads(path.read_text())
        config["projects"]["bench"] = {k: v for k, v in config["projects"]["bench"].items() if v is not None}
        path.write_text(json.dumps(config))
        result = self.project("--json")
        self.assertEqual(result[0], 0, result)
        data = result[1]["data"]
        self.assertEqual((data["herdr"], data["autoSetup"], data["branchTemplate"]), ("off", False, "task/{{task}}"))
        self.assertEqual(data["setup"], {"installer": None, "tabs": [], "environment": False, "ports": ["local"],
                                         "url": False, "hooks": 0})
        self.assertIn("Herdr is off", self.project()[1])

    def test_unclaimed_repositories_and_folders_outside_git_are_null_not_errors(self):
        other = self.fixture.root / "other"
        self.fixture.git("init", "-q", "-b", "main", str(other))
        outside = self.fixture.root / "home"
        for cwd in [other, outside]:
            result = self.project("@", "--json", cwd=cwd)
            self.assertEqual((result[0], result[1]["ok"], result[1]["outcome"], result[1]["data"], result[1]["error"]),
                             (0, True, "completed", None, None), result)
            self.assertIn("Not a configured Graftr project", self.project(cwd=cwd)[1])
        (self.fixture.root / "config/graftr/projects.json").unlink()
        result = self.project("--json")
        self.assertEqual((result[0], result[1]["data"]), (0, None), result)

    def test_invalid_targets_arguments_and_configuration_fail_without_effects(self):
        result = self.project(str(self.fixture.root / "missing"), "--json")
        self.assertEqual((result[0], result[1]["error"]["code"]), (1, "TARGET_NOT_FOUND"), result)
        result = self.project("a", "b", "--json")
        self.assertEqual((result[0], result[1]["error"]["code"]), (1, "INVALID_ARGUMENTS"), result)
        for flag in ["--all", "--project=bench", "--wait"]:
            result = self.project(flag, "--json")
            self.assertEqual((result[0], result[1]["error"]["code"]), (1, "INVALID_ARGUMENTS"), result)
        self.configure(envOverrides={"SECRET": "synthetic-private"})
        result = self.project("--json")
        self.assertEqual(result[0], 1, result)
        self.assertFalse(result[1]["ok"])
        self.assertNotIn("synthetic-private", json.dumps(result[1]))
        (self.fixture.root / "config/graftr/projects.json").write_text("{not json")
        result = self.project("--json")
        self.assertEqual((result[0], result[1]["error"]["code"]), (1, "INVALID_JSON"), result)

    def test_completion_offers_the_current_folder_selector(self):
        result = self.invoke([str(self.native)], ["_complete", "--", "project", ""])
        self.assertEqual(result, (0, "@\n", ""))
        result = self.invoke([str(self.native)], ["_complete", "--", "project", "@", ""])
        self.assertEqual(result, (0, "", ""))
