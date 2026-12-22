import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sb

try:
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
except ModuleNotFoundError:
    create_pipe_input = None


@unittest.skipIf(create_pipe_input is None, "Prompt Toolkit is not installed")
class PickerEntryTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = directory / "config.toml"
        self.config.write_text("""\
[default]
image = "test"
include = ["base"]
env = { ORDER = "default" }
[base]
include = ["docker"]
env = { BASE = "on", ORDER = "base" }
[docker]
env = { DOCKER = "on" }
[java]
include = ["maven"]
env = { JAVA = "on" }
[maven]
env = { MAVEN = "on" }
""")
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(directory)}))
        self.enterContext(patch.object(sb.sys.stdin, "isatty", return_value=True))
        self.enterContext(patch.object(sb.sys.stdout, "isatty", return_value=True))
        self.enterContext(patch.object(sb, "image_cached", return_value=True))
        self.enterContext(patch.object(sb.shutil, "which", return_value="/path/to/msb"))
        self.execute = self.enterContext(patch.object(sb.os, "execvpe"))

    def launch(self, keys, *args):
        output = DummyOutput()
        self.rendered = io.StringIO()
        output.write = self.rendered.write
        with create_pipe_input() as terminal, create_app_session(input=terminal, output=output):
            terminal.send_text(keys)
            terminal.close()
            sb.main(["--config", str(self.config), *args])
        return self.execute.call_args.args[1]

    def test_includes_are_independently_removable_and_replayed_in_order(self):
        command = self.launch("doc mav \r", "-s", "--java")
        self.assertIn("[x] docker", self.rendered.getvalue())
        self.assertIn("[x] base", self.rendered.getvalue())
        self.assertNotIn("[x] default", self.rendered.getvalue())
        self.assertIn("Ctrl+R", self.rendered.getvalue())
        self.assertIn("BASE=on", command)
        self.assertIn("JAVA=on", command)
        self.assertIn("ORDER=default", command)
        self.assertNotIn("DOCKER=on", command)
        self.assertNotIn("MAVEN=on", command)
        self.assertEqual(self.launch("\r", "-s"), command)
        self.assertEqual(self.launch("\r", "-i", "--java"), command)

    def test_empty_selection_survives_new_includes_until_reset(self):
        command = self.launch("base doc \r", "-s")
        self.assertNotIn("BASE=on", command)
        self.assertNotIn("DOCKER=on", command)
        self.config.write_text(self.config.read_text().replace('["base"]', '["maven"]'))
        self.assertEqual(self.launch("\r", "-s"), command)
        reset = self.launch("nothing\x12\r", "-s", "--java")
        self.assertIn("MAVEN=on", reset)
        self.assertNotIn("JAVA=on", reset)
        self.assertEqual(self.launch("\r", "-s"), reset)

    def test_cancel_after_reset_keeps_saved_selection(self):
        command = self.launch("doc \r", "-s")
        with self.assertRaises(SystemExit) as cancelled:
            self.launch("\x12\x03", "-s")
        self.assertEqual(cancelled.exception.code, 130)
        self.assertEqual(self.launch("\r", "-s"), command)


@unittest.skipIf(create_pipe_input is None, "Prompt Toolkit is not installed")
class PickerTests(unittest.TestCase):
    def pick(self, keys, preselected=(), usage=None, *, groups=None, rendered=None):
        if groups is None:
            groups = {name: {} for name in ("java", "python", "circleci", "python-3")}
        result = self.startup(keys, lambda _: preselected, groups, usage, rendered)
        return result[1] if result is not None else None

    def startup(self, keys, preselect, groups, usage=None, rendered=None):
        output = DummyOutput()
        if rendered is not None:
            output.write = rendered.write
        with create_pipe_input() as terminal, create_app_session(input=terminal, output=output):
            terminal.send_text(keys)
            terminal.close()
            return sb.pick_startup("current-project", list(groups), preselect, groups, usage or {})

    def test_typing_replaces_prefilled_project_and_loads_its_groups(self):
        groups = {"java": {}, "python": {}}
        saved = {"current-project": ["java"], "my job": ["python"]}
        rendered = io.StringIO()
        for keys in ("\tmy job\r", "\tmy job\t\r"):
            with self.subTest(keys=keys):
                self.assertEqual(self.startup(keys, saved.get, groups, rendered=rendered),
                                 ("my job", ["python"]))
        self.assertIn("current-project", rendered.getvalue())

    def test_enter_launches_with_the_prefilled_name_and_groups(self):
        self.assertEqual(self.startup("\r", lambda _: ["java"], {"java": {}}),
                         ("current-project", ["java"]))

    def test_tab_back_keeps_group_changes_if_project_is_unchanged(self):
        self.assertEqual(self.startup(" \t\t\r", lambda _: [], {"java": {}}),
                         ("current-project", ["java"]))

    def test_renaming_keeps_group_changes_if_the_saved_groups_are_the_same(self):
        self.assertEqual(self.startup(" \tnew-project\r", lambda _: [], {"java": {}}),
                         ("new-project", ["java"]))

    def test_paste_replaces_project_when_there_are_no_optional_groups(self):
        self.assertEqual(self.startup("\x1b[200~new-project\x1b[201~\r", None, {}),
                         ("new-project", []))

    def test_selecting_a_group_adds_its_includes_only_once(self):
        groups = {"web": {"include": ["npm"]}, "npm": {"include": ["node"]}, "node": {}}
        self.assertEqual(self.pick(" \r", groups=groups), ["node", "npm", "web"])
        self.assertEqual(self.pick(" j \r", groups=groups), ["node", "web"])
        self.assertEqual(self.pick("\r", ["web"], groups=groups), ["web"])

    def test_included_group_can_stay_selected_on_its_own(self):
        groups = {"web": {"include": ["npm"]}, "npm": {}}
        self.assertEqual(self.pick("  \r", groups=groups), ["npm"])

    def test_reset_without_defaults_clears_groups_and_search(self):
        self.assertEqual(self.pick("zzz\x12 \r", ["python"]), ["java"])

    def test_usage_orders_full_and_filtered_lists(self):
        usage = {"circleci": 8, "python-3": 3, "python": 1}
        self.assertEqual(self.pick(" \r", usage=usage), ["circleci"])
        self.assertEqual(self.pick("py \r", usage=usage), ["python-3"])

    def test_enter_keeps_flag_order(self):
        self.assertEqual(self.pick("\r", ["python", "java", "python"], {"java": 5}), ["python", "java"])

    def test_arrows_and_vim_keys_move_between_checkboxes(self):
        self.assertEqual(self.pick("\x1b[B j k \r"), ["circleci"])

    def test_long_list_fills_columns_and_moves_across_rows(self):
        # DummyOutput has 40 rows, so 39 groups need two columns.
        groups = {f"group-{i}": {} for i in range(39)}
        rendered = io.StringIO()
        self.assertEqual(self.pick("jl h \r", groups=groups, rendered=rendered),
                         ["group-21", "group-1"])
        self.assertIn("[ ] group-0   [ ] group-20", rendered.getvalue())
        self.assertEqual(self.pick("\x1b[C \x1b[D \r", groups=groups), ["group-20", "group-0"])
        self.assertEqual(self.pick("j" * 19 + "ll \r", groups=groups), ["group-38"])

    def test_horizontal_keys_in_search_and_project_name(self):
        groups = {"java": {}, "hello": {}}
        self.assertEqual(self.startup("HL \thjkl\r", lambda _: [], groups), ("hjkl", ["hello"]))

    def test_fuzzy_search_resets_without_losing_checked_groups(self):
        # Select python-3 and search for circleci after clearing a two-letter query.
        # Enter still confirms checked groups when the last search has no matches.
        self.assertEqual(self.pick("ptn3 zq\x7fci z\r", ["java"]), ["java", "python-3", "circleci"])

    def test_space_clears_search_even_without_matches(self):
        self.assertEqual(self.pick("z\x1b[B j \r"), ["python"])

    def test_ctrl_c_cancels(self):
        self.assertIsNone(self.pick("\x03", ["java"]))


@unittest.skipIf(create_pipe_input is None, "Prompt Toolkit is not installed")
class ProjectPickerTests(unittest.TestCase):
    def test_search_navigation_and_launch(self):
        projects = [
            sb.ProjectLaunch("first", "Recent project", ["/work/delta"], False, []),
            sb.ProjectLaunch("second", "Older project", ["/work/alpha"], False, []),
            sb.ProjectLaunch("third", "Oldest project", ["/work/beta"], False, []),
        ]
        for keys, expected in (
            ("\r", projects[0]),
            ("jjk\r", projects[1]),
            ("\x1b[B\x1b[B\x1b[A\r", projects[1]),
            ("od pr\r", projects[1]),
            ("bta\r", projects[2]),
            ("zzzz\r\x7f\r", projects[0]),
            ("\x03", None),
        ):
            with (self.subTest(keys=keys), create_pipe_input() as terminal,
                  create_app_session(input=terminal, output=DummyOutput())):
                terminal.send_text(keys)
                terminal.close()
                self.assertEqual(sb.pick_project(projects), expected)


if __name__ == "__main__":
    unittest.main()
