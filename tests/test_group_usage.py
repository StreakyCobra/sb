import contextlib
import fcntl
import io
import os
import shlex
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sb


class GroupUsageTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = directory / "config.toml"
        self.config.write_text('[default]\nimage = "test"\n[shared]\n[java]\n[python]\ninclude = ["shared"]\n')
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(directory / "state")}))
        self.enterContext(patch.object(sb, "image_cached", return_value=True))
        self.which = self.enterContext(patch.object(sb.shutil, "which", return_value="/path/to/msb"))
        self.execute = self.enterContext(patch.object(sb.os, "execvpe"))
        self.state = directory / "state" / "sb" / "state.sqlite3"

    def usage(self, config=None):
        return sb.load_group_usage(self.state, (config or self.config).as_uri())

    def saved_groups(self, paths=(), config=None):
        config = config or self.config
        _, _, _, mount_hash = sb.project_mounts(paths, True)
        _, groups = sb.load_project_config(self.state, config.as_uri(), mount_hash, sb.load_groups(config))
        return groups

    def recent_projects(self):
        return sb.load_recent_projects(self.state, self.config.as_uri(), sb.load_groups(self.config))

    def open_picker(self, simulate_picker, *argv):
        with (patch.object(sb.sys.stdin, "isatty", return_value=True),
              patch.object(sb.sys.stdout, "isatty", return_value=True),
              patch.object(sb, "pick_startup", side_effect=simulate_picker)):
            sb.main(["--config", str(self.config), *argv])

    def test_state_defaults_to_local_state(self):
        for value in ("", "relative"):
            with self.subTest(value=value), patch.dict(os.environ, {"XDG_STATE_HOME": value}):
                self.assertEqual(
                    sb.state_database_path(),
                    Path.home() / ".local/state/sb/state.sqlite3",
                )

    def test_launch_counts_only_explicit_groups_and_keeps_configurations_separate(self):
        sb.main(["--config", str(self.config), "-s", "--no-picker", "--python", "--python"])
        sb.main(["--config", str(self.config), "-s", "--no-picker", "--java", "--python"])
        other = self.config.with_name("other.toml")
        other.write_text(self.config.read_text())
        sb.main(["--config", str(other), "-s", "--no-picker", "--java"])
        self.assertEqual(self.usage(), {"python": 2, "java": 1})
        self.assertEqual(self.usage(other), {"java": 1})
        self.assertEqual(self.saved_groups(), ["default", "java", "shared", "python"])
        self.assertEqual(self.saved_groups(config=other), ["default", "java"])

    def test_renaming_keeps_the_groups_and_updates_the_same_row(self):
        self.config.write_text('[default]\nimage = "test"\nenv = { DB = "$${SB_PROJECT}.db" }\n[java]\n[python]\n')

        def rename(project, names, preselect, groups, usage):
            return "my-project", ["default", "python"]

        self.open_picker(rename, "-s")
        self.assertEqual(self.saved_groups(), ["default", "python"])
        _, command, env = self.execute.call_args.args
        self.assertIn("DB=my-project.db", command)
        self.assertEqual(command[command.index("--label") + 1], "sb.project=my-project")
        self.assertEqual(env["SB_PROJECT"], "my-project")

        def reopen(project, names, preselect, groups, usage):
            self.assertEqual(project, "my-project")
            self.assertEqual(preselect(project), ["default", "python", "java"])
            self.assertEqual(preselect("renamed"), ["default", "python", "java"])
            return "renamed", preselect("renamed")

        self.open_picker(reopen, "-s", "--java")
        self.assertEqual(self.saved_groups(), ["default", "python", "java"])
        with contextlib.closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(db.execute("SELECT project FROM project_config").fetchall(), [("renamed",)])

    def test_picker_remembers_the_name_for_the_same_paths_in_any_order(self):
        first, second = (self.config.parent / name for name in ("folderA", "folderB"))
        first.mkdir()
        second.mkdir()

        def rename(project, names, preselect, groups, usage):
            self.assertRegex(project, r"^[a-f0-9]{16}$")
            return "paired", ["default", "python"]

        self.open_picker(rename, str(first), str(second))

        def reopen(project, names, preselect, groups, usage):
            self.assertEqual(project, "paired")
            self.assertEqual(preselect(project), ["default", "python"])
            return project, preselect(project)

        self.open_picker(reopen, str(second), str(first))
        argv = ["--config", str(self.config), "--no-picker"]
        sb.main([*argv, str(second), str(first)])
        self.assertEqual(self.execute.call_args.args[2]["SB_PROJECT"], "paired")
        self.assertEqual(self.saved_groups([first, second]), ["default"])
        with contextlib.closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(db.execute("SELECT project FROM project_config").fetchall(), [("paired",)])
        sb.main([*argv, str(first)])
        self.assertRegex(self.execute.call_args.args[2]["SB_PROJECT"], r"^[a-f0-9]{16}$")

    def test_mount_sets_with_the_same_name_keep_their_own_groups(self):
        first, second, third = (self.config.parent / name for name in ("first", "second", "third"))
        for directory in (first, second, third):
            directory.mkdir()
        self.open_picker(lambda *_: ("shared", ["default", "java"]), str(first))

        def use_shared_name(project, names, preselect, groups, usage):
            self.assertEqual(preselect("shared"), ["default", "java"])
            return "shared", ["default", "python"]

        self.open_picker(use_shared_name, str(second))

        def reopen_first(project, names, preselect, groups, usage):
            self.assertEqual(project, "shared")
            self.assertEqual(preselect(project), ["default", "java"])
            return project, ["default", "java"]

        def open_third(project, names, preselect, groups, usage):
            self.assertEqual(preselect("shared"), ["default", "python"])
            return project, ["default"]

        self.open_picker(open_third, str(third))
        self.open_picker(reopen_first, str(first))

    def test_current_folder_inherits_until_it_has_its_own_selection(self):
        root = self.config.parent
        base = root / "swan-lake-infra"
        child = root / "swan-lake-infra--implement-probes--next"
        base.mkdir()
        child.mkdir()
        argv = ["--config", str(self.config), "--no-picker"]
        with patch.object(Path, "cwd", return_value=base):
            sb.main([*argv, "--python", "--java"])

        def first_open(project, names, preselect, groups, usage):
            self.assertEqual(project, child.name)
            self.assertEqual(preselect(project), ["default", "shared", "python", "java"])
            return project, ["default"]

        def second_open(project, names, preselect, groups, usage):
            self.assertEqual(preselect(project), ["default"])
            return project, ["default"]

        with patch.object(Path, "cwd", return_value=child):
            self.open_picker(first_open)
            self.open_picker(second_open)
            _, _, _, mount_hash = sb.project_mounts([], False)
        self.assertEqual(self.saved_groups([base]), ["default", "shared", "python", "java"])
        with contextlib.closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(db.execute("""
                SELECT project, custom_name FROM project_config WHERE config = ? AND mount_hash = ?
            """, (self.config.as_uri(), mount_hash)).fetchall(), [(child.name, 0)])

        def open_explicit_paths(project, names, preselect, groups, usage):
            self.assertEqual(preselect(f"{base.name}--other"), ["default"])
            return project, ["default"]

        self.open_picker(open_explicit_paths, str(root))

    def test_project_launcher_replays_saved_paths_and_groups_in_recent_order(self):
        first, second = (self.config.parent / name for name in ("first", "second"))
        first.mkdir()
        second.mkdir()
        argv = ["--config", str(self.config)]
        self.open_picker(lambda *_: ("paired", ["default", "python"]), "-s", str(second), str(first))
        self.open_picker(lambda *_: ("single", ["default", "java"]), str(first))
        other = self.config.with_name("other.toml")
        other.write_text(self.config.read_text())
        sb.main(["--config", str(other), "--no-picker", "-s"])
        self.config.write_text('[default]\nimage = "test"\n[python]\nenv = { PYTHON = "on" }\n')

        def choose(projects):
            self.assertEqual([project.name for project in projects], ["single", "paired"])
            return projects[1]

        with (patch.object(Path, "cwd", return_value=Path.home()),
              patch.object(sb.sys.stdin, "isatty", return_value=True),
              patch.object(sb.sys.stdout, "isatty", return_value=True),
              patch.object(sb, "pick_project", side_effect=choose),
              patch.object(sb, "pick_startup") as startup):
            sb.main([*argv, "-i", "--", "echo", "hello"])
        startup.assert_not_called()
        _, command, env = self.execute.call_args.args
        self.assertEqual(env["SB_PROJECT"], "paired")
        self.assertEqual(command[command.index("-w") + 1], str(second))
        self.assertEqual([command[i + 1] for i, arg in enumerate(command) if arg == "-v"],
                         [f"{second}:{second}", f"{first}:{first}"])
        self.assertIn("PYTHON=on", command)
        self.assertEqual(command[-3:], ["--", "echo", "hello"])
        self.assertEqual([project.name for project in self.recent_projects()],
                         ["paired", "single"])

    def test_old_project_is_launchable_after_its_paths_are_saved(self):
        self.config.write_text('[default]\nimage = "test"\ninclude = ["base"]\n[base]\n'
                               '[java]\ninclude = ["maven"]\n[maven]\n')
        paths = [str(self.config.parent)]
        _, _, _, mount_hash = sb.project_mounts(paths, False)
        self.state.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(self.state)) as db, db:
            db.execute("""
                CREATE TABLE project_config (
                    config TEXT NOT NULL, mount_hash TEXT NOT NULL, project TEXT NOT NULL,
                    custom_name INTEGER NOT NULL, groups TEXT NOT NULL, last_used INTEGER NOT NULL,
                    PRIMARY KEY (config, mount_hash)
                )
            """)
            db.execute("INSERT INTO project_config VALUES (?, ?, 'original', 1, '[\"java\"]', 1)",
                       (self.config.as_uri(), mount_hash))
        self.assertEqual(self.recent_projects(), [])

        def pick(project, names, preselect, groups, usage):
            self.assertEqual(project, "original")
            self.assertEqual(preselect(project), ["base", "default", "maven", "java"])
            return project, preselect(project)

        self.open_picker(pick, *paths)
        self.config.write_text('[default]\nimage = "test"\n[base]\n[java]\n[maven]\n')
        self.assertEqual(self.recent_projects(),
                         [sb.ProjectLaunch(mount_hash, "original", paths, False,
                                           ["base", "default", "maven", "java"])])

    def test_project_launcher_can_preview_a_project_without_updating_state(self):
        self.open_picker(lambda *_: ("workspace", ["default", "java"]), "-s")
        before = self.state.read_bytes()
        self.config.write_text('[default]\nimage = "test"\n[python]\nenv = { PYTHON = "on" }\n')
        output = io.StringIO()
        with (contextlib.redirect_stdout(output),
              patch.object(sb.sys.stdin, "isatty", return_value=True),
              patch.object(output, "isatty", return_value=True),
              patch.object(sb, "pick_project", side_effect=lambda projects: projects[0])):
            sb.main(["--config", str(self.config), "-i", "--debug", "--python"])
        self.assertEqual(self.execute.call_count, 1)
        self.assertEqual(self.state.read_bytes(), before)
        self.assertIn("PYTHON=on", shlex.split(output.getvalue()))

    def test_project_launcher_requires_a_terminal_and_saved_projects(self):
        argv = ["--config", str(self.config), "-i"]
        with (patch.object(sb.sys.stdin, "isatty", return_value=False),
              self.assertRaisesRegex(SystemExit, "-i requires a terminal")):
            sb.main(argv)
        with (patch.object(sb.sys.stdin, "isatty", return_value=True),
              patch.object(sb.sys.stdout, "isatty", return_value=True),
              self.assertRaisesRegex(SystemExit, "no projects saved")):
            sb.main(argv)
        self.execute.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_debug_and_cancel_do_not_create_usage(self):
        argv = ["--config", str(self.config), "-s", "--java"]
        with contextlib.redirect_stdout(io.StringIO()):
            sb.main([*argv, "--no-picker", "--debug"])
        with (patch.object(sb.sys.stdin, "isatty", return_value=True),
              patch.object(sb.sys.stdout, "isatty", return_value=True),
              patch.object(sb, "pick_startup", return_value=None)):
            with self.assertRaises(SystemExit) as cancelled:
                sb.main(argv)
            self.assertEqual(cancelled.exception.code, 130)
        self.execute.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_ephemeral_launch_does_not_create_state(self):
        sb.main(["--config", str(self.config), "--ephemeral", "-s", "--java"])
        self.execute.assert_called_once()
        self.assertFalse(self.state.parent.exists())

    def test_ephemeral_launch_skips_picker_and_keeps_saved_state(self):
        self.config.write_text(
            '[default]\nimage = "test"\n[java]\nenv = { JAVA = "on" }\n[python]\nenv = { PYTHON = "on" }\n'
        )
        self.open_picker(lambda *_: ("saved-project", ["default", "python"]), "-s")
        before = self.state.read_bytes()

        self.open_picker(lambda *_: self.fail("the picker opened"), "--ephemeral", "-s", "--java")

        self.assertEqual(self.execute.call_count, 2)
        _, command, env = self.execute.call_args.args
        self.assertEqual(env["SB_PROJECT"], "saved-project")
        self.assertIn("JAVA=on", command)
        self.assertNotIn("PYTHON=on", command)
        self.assertEqual(self.state.read_bytes(), before)

    def test_missing_msb_does_not_create_usage(self):
        self.which.return_value = None
        self.execute.side_effect = FileNotFoundError
        with self.assertRaisesRegex(SystemExit, "msb not found"):
            sb.main(["--config", str(self.config), "-s", "--no-picker", "--python"])
        self.assertFalse(self.state.exists())

    def test_failed_exec_leaves_previous_usage_intact(self):
        argv = ["--config", str(self.config), "-s", "--no-picker"]
        sb.main([*argv, "--python"])
        self.execute.side_effect = PermissionError
        with self.assertRaises(PermissionError):
            sb.main([*argv, "--java"])
        self.assertEqual(self.usage(), {"python": 1})
        self.assertEqual(self.saved_groups(), ["default", "shared", "python"])

    def test_failed_rename_restores_the_saved_name_before_releasing_the_lock(self):
        paths = [str(self.config.parent)]
        _, _, _, mount_hash = sb.project_mounts(paths, False)
        self.open_picker(lambda *_: ("original", ["default", "python"]), *paths)

        def fail_exec(*_):
            with self.state.with_suffix(".lock").open("ab") as competing_lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(competing_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raise PermissionError

        self.execute.side_effect = fail_exec
        with self.assertRaises(PermissionError):
                self.open_picker(lambda *_: ("failed-rename", ["default", "java"]), *paths)
        self.assertEqual(sb.load_project_config(self.state, self.config.as_uri(), mount_hash, sb.load_groups(self.config)),
                         ("original", ["default", "python"]))
        with contextlib.closing(sqlite3.connect(self.state)) as db:
            self.assertEqual(db.execute("SELECT project FROM project_config").fetchall(), [("original",)])
        with self.state.with_suffix(".lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_unusable_state_does_not_prevent_launch(self):
        self.state.parent.mkdir(parents=True)
        self.state.write_text("not a database")
        sb.main(["--config", str(self.config), "-s", "--no-picker", "--java"])
        self.execute.assert_called_once()
        self.assertEqual(self.usage(), {})


if __name__ == "__main__":
    unittest.main()
