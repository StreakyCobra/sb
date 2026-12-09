import contextlib
import io
import json
import subprocess
import unittest
from unittest.mock import patch

import sb


class SandboxListTests(unittest.TestCase):
    def test_list_shows_project_and_workdir_without_loading_config(self):
        sandboxes = [
            {"name": name, "image": "localhost/sb:latest", "status": "Running", "created_at": None}
            for name in ("msb-new", "msb-old", "msb-exited")
        ]

        def run(command, **kwargs):
            if command == ["msb", "list", "--format", "json"]:
                return subprocess.CompletedProcess(command, 0, json.dumps(sandboxes))
            self.assertEqual(command[:-1], ["msb", "inspect", "--format", "json", "--"])
            match command[-1]:
                case "msb-new":
                    details = {"active_config": {
                        "labels": {"sb.project": "My Project"},
                        "runtime": {"workdir": "/projects/new"},
                    }}
                case "msb-old":
                    details = {"config": {"runtime": {"workdir": "/projects/old"}}}
                case "msb-exited":
                    return subprocess.CompletedProcess(command, 1, "", "sandbox not found")
                case _:
                    self.fail(f"unexpected command: {command}")
            return subprocess.CompletedProcess(command, 0, json.dumps(details))

        with (patch.object(sb, "load_groups") as load_groups,
              patch.object(sb.subprocess, "run", side_effect=run),
              contextlib.redirect_stdout(io.StringIO()) as output):
            sb.main(["--list"])

        load_groups.assert_not_called()
        header, new, old, exited = output.getvalue().splitlines()
        self.assertEqual(header.split(), ["NAME", "PROJECT", "IMAGE", "STATUS", "CREATED", "WORKDIR"])
        self.assertEqual(new[header.index("PROJECT"):header.index("IMAGE")].strip(), "My Project")
        self.assertTrue(new.endswith("/projects/new"))
        self.assertEqual(old.split(), ["msb-old", "-", "localhost/sb:latest", "Running", "-", "/projects/old"])
        self.assertEqual(exited.split(), ["msb-exited", "-", "localhost/sb:latest", "Running", "-", "-"])
