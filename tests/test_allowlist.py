import contextlib
import io
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sb


class AllowlistTests(unittest.TestCase):
    def test_requested_syntax(self):
        cases = {
            "allow@chatgpt.com:tcp:443": "allow@chatgpt.com:tcp:443",
            "google.com:tcp:443": "allow@google.com:tcp:443",
            "facebook.com:443": "allow@facebook.com:tcp:443",
            "instagram.com": "allow@instagram.com:tcp:443",
        }
        for entry, expected in cases.items():
            with self.subTest(entry=entry):
                self.assertEqual(sb.allowlist_rule(entry), expected)

    def test_additional_msb_syntax(self):
        cases = {
            "  example.com:443  ": "allow@example.com:tcp:443",
            "allow@example.com:443": "allow@example.com:tcp:443",
            "example.com:8000-9000": "allow@example.com:tcp:8000-9000",
            "example.com:udp:123": "allow@example.com:udp:123",
            "*.example.com:443": "allow@*.example.com:tcp:443",
            "192.0.2.1:443": "allow@192.0.2.1:tcp:443",
            "[2001:db8::1]:443": "allow@[2001:db8::1]:tcp:443",
            "[2001:db8::1]:tcp:443": "allow@[2001:db8::1]:tcp:443",
            "[2001:db8::1]": "allow@[2001:db8::1]:tcp:443",
            "example.com:tcp": "allow@example.com:tcp",
            "dns": "allow@dns",
        }
        for entry, expected in cases.items():
            with self.subTest(entry=entry):
                self.assertEqual(sb.allowlist_rule(entry), expected)

    def test_invalid_entries(self):
        for entry in ("", " ", "allow@", "deny@example.com", "allow:ingress@example.com",
                      "example.com,allow@any", "example.com other.com", ":443",
                      "[2001:db8::1", "[2001:db8::1]443", None, 443):
            with self.subTest(entry=entry), self.assertRaises(SystemExit):
                sb.allowlist_rule(entry)

    def load_config(self, text):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text(text)
            return sb.load_groups(config)

    def test_configuration_rejects_invalid_allowlist(self):
        for value in ('"example.com"', "false", "[443]", '["deny@example.com"]'):
            with self.subTest(value=value), self.assertRaises(SystemExit):
                self.load_config(f"[default]\nallowlist = {value}\n")

    def test_configuration_rejects_invalid_loopback_ports(self):
        for key in ("host_loopback_ports", "guest_loopback_ports"):
            for value in ('"39457"', "39457", '["39457"]', "[true]", "[0]", "[65536]", "[1.5]"):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(SystemExit, key):
                    self.load_config(f"[default]\n{key} = {value}\n")

    def test_lists_merge_from_default_includes_and_selected_groups(self):
        groups = self.load_config("""
[default]
allowlist = ["example.com:443"]
[shared]
allowlist = ["mcp.kagi.com:443"]
[agent]
include = ["shared"]
allowlist = ["chatgpt.com:443"]
[unselected]
allowlist = ["other.com"]
""")
        settings = sb.merge(groups, sb.resolve(groups, ["agent", "shared"]))
        self.assertEqual(settings["allowlist"], [
            "example.com:443", "mcp.kagi.com:443", "chatgpt.com:443",
        ])
        self.assertEqual(sb.allowlist_flags(settings["allowlist"]), [
            "--net-default-egress", "deny",
            "--net-rule", "allow@example.com:tcp:443",
            "--net-rule", "allow@mcp.kagi.com:tcp:443",
            "--net-rule", "allow@chatgpt.com:tcp:443",
        ])

    def debug_command(self, text, *args):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text(text)
            output = io.StringIO()
            with patch.object(sb, "image_cached", return_value=True), \
                    patch.dict(os.environ), contextlib.redirect_stdout(output):
                sb.main(["--config", str(config), "--debug", directory, *args])
            return shlex.split(output.getvalue())

    def test_empty_allowlist_enables_default_deny_and_keeps_host_ports(self):
        command = self.debug_command("""
[default]
image = "test"
allowlist = []
host_ports = [1869]
""")
        start = command.index("--net-default-egress")
        self.assertEqual(command[start:], [
            "--net-default-egress", "deny",
            "--net-rule", "allow@host:tcp:1869",
            "test",
        ])
        self.assertNotIn("--net-default-ingress", command)
        self.assertNotIn("--net-default", command)

    def test_omitted_and_unselected_allowlists_preserve_existing_behavior(self):
        command = self.debug_command("""
[default]
image = "test"
[restricted]
allowlist = []
host_loopback_ports = [39457]
""")
        self.assertNotIn("--net-default-egress", command)
        self.assertNotIn("--net-rule", command)
        self.assertNotIn("--", command)

    def test_host_loopback_ports_merge_and_wrap_configured_command(self):
        command = self.debug_command("""
[default]
image = "test"
allowlist = []
host_ports = [1869, 39457]
host_loopback_ports = [39457]
command = 'exec agent "arg with spaces"'
[mcp]
host_loopback_ports = [39457, 39458]
""", "--mcp")
        start = command.index("--net-default-egress")
        guest = command.index("--")
        self.assertEqual(command[start:guest], [
            "--net-default-egress", "deny",
            "--net-rule", "allow@host:tcp:1869",
            "--net-rule", "allow@host:tcp:39457",
            "--net-rule", "allow@host:tcp:39458",
            "test",
        ])
        self.assertEqual(command[guest + 1:guest + 3], ["env", "SB_LOOPBACK_TOOLS=socat ss"])
        self.assertIn("SB_LOOPBACK_HOSTS=39457 39458", command)
        self.assertEqual(command[-3:], ["sh", "-c", 'exec agent "arg with spaces"'])

    def test_host_loopback_ports_wrap_cli_override_without_network_filtering(self):
        command = self.debug_command("""
[default]
image = "test"
allowlist = []
host_loopback_ports = [39457]
command = ["agent"]
""", "--no-network-filter", "--", "printf", "%s", "$UNEXPANDED", "")
        self.assertNotIn("--net-default-egress", command)
        self.assertIn("allow@host:tcp:39457", command)
        self.assertIn("SB_LOOPBACK_HOSTS=39457", command)
        self.assertEqual(command[command.index("sb-loopback") + 1:],
                         ["printf", "%s", "$UNEXPANDED", ""])

    def test_loopback_ports_relay_both_directions_with_multiple_ports(self):
        command = self.debug_command("""
[default]
image = "test"
allowlist = []
host_loopback_ports = [39457, 39458]
guest_loopback_ports = [1455, 1456]
command = ["agent"]
""")
        # Guest ports are published; the relay carries both directions.
        start = command.index("-p")
        guest = command.index("--")
        self.assertEqual(command[start:guest], [
            "-p", "127.0.0.1:1455:1455", "-p", "127.0.0.1:1456:1456",
            "--net-default-egress", "deny",
            "--net-rule", "allow@host:tcp:39457",
            "--net-rule", "allow@host:tcp:39458",
            "test",
        ])
        # One relay spec per port, "<bind>:<port> <target>:<port>", both targets present.
        self.assertIn("SB_LOOPBACK_HOSTS=39457 39458", command)
        self.assertIn("SB_LOOPBACK_GUESTS=1455 1456", command)
        self.assertIn("SB_LOOPBACK_TOOLS=socat ss ip awk", command)
        self.assertEqual(command[command.index("sb-loopback") + 1:], ["agent"])

    def test_host_only_loopback_ports_skip_the_guest_address_lookup(self):
        command = self.debug_command("""
[default]
image = "test"
allowlist = []
host_loopback_ports = [39457]
command = ["agent"]
""")
        self.assertIn("SB_LOOPBACK_TOOLS=socat ss", command)
        self.assertNotIn("SB_LOOPBACK_TOOLS=socat ss ip awk", command)
        self.assertIn("SB_LOOPBACK_HOSTS=39457", command)
        self.assertIn("SB_LOOPBACK_GUESTS=", command)

    def test_loopback_ports_require_a_command(self):
        with self.assertRaisesRegex(SystemExit, "loopback_ports requires a configured command"):
            self.debug_command('[default]\nimage = "test"\nhost_loopback_ports = [39457]\n')

    def test_guest_loopback_ports_require_a_command(self):
        with self.assertRaisesRegex(SystemExit, "loopback_ports requires a configured command"):
            self.debug_command('[default]\nimage = "test"\nguest_loopback_ports = [1455]\n')

    def test_selected_group_enables_allowlist(self):
        command = self.debug_command("""
[default]
image = "test"
[restricted]
allowlist = ["facebook.com:443"]
""", "--restricted")
        self.assertIn("--net-default-egress", command)
        self.assertIn("allow@facebook.com:tcp:443", command)

    def test_no_network_filter_skips_allowlists_but_keeps_host_ports(self):
        command = self.debug_command("""
[default]
image = "test"
allowlist = []
host_ports = [1869]
[restricted]
allowlist = ["facebook.com:443"]
""", "--restricted", "--no-network-filter")
        self.assertNotIn("--net-default-egress", command)
        self.assertNotIn("allow@dns", command)
        self.assertNotIn("allow@facebook.com:tcp:443", command)
        self.assertIn("allow@host:tcp:1869", command)

    def test_dns_is_only_allowed_when_listed(self):
        command = self.debug_command('[default]\nimage = "test"\nallowlist = ["example.com"]\n')
        self.assertNotIn("allow@dns", command)
        command = self.debug_command('[default]\nimage = "test"\nallowlist = ["dns", "example.com"]\n')
        self.assertIn("allow@dns", command)

    def test_tls_and_strict_flags_are_omitted_by_default(self):
        command = self.debug_command('[default]\nimage = "test"\n')
        self.assertNotIn("--tls-intercept", command)
        self.assertFalse(any(arg.startswith("--net-strict") for arg in command))

    def test_tls_intercept_and_net_strict_flags(self):
        command = self.debug_command("""
[default]
image = "test"
tls_intercept = true
net_strict = true
[relaxed]
tls_intercept = false
net_strict = false
""")
        self.assertIn("--tls-intercept", command)
        self.assertIn("--net-strict=true", command)
        command = self.debug_command("""
[default]
image = "test"
tls_intercept = true
net_strict = true
[relaxed]
tls_intercept = false
net_strict = false
""", "--relaxed")
        self.assertNotIn("--tls-intercept", command)
        self.assertIn("--net-strict=false", command)
        self.assertNotIn("--net-strict=true", command)

    def test_tls_and_strict_settings_must_be_booleans(self):
        for key in ("tls_intercept", "net_strict"):
            for value in ('"false"', "0", "[]"):
                with self.subTest(key=key, value=value), self.assertRaises(SystemExit):
                    self.load_config(f"[default]\n{key} = {value}\n")


if __name__ == "__main__":
    unittest.main()
