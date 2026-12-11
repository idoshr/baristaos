"""install.sh reads /etc/baristaos.env the way the service does.

The health check polls the dashboard. It must skip that poll when
WEB_ENABLE turns the dashboard off, and poll the address WEB_HOST binds,
or a working install fails its health check and is rolled back.
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from baristaos.utils import STRTOBOOL_DEFAULT_TABLE

INSTALL_SH = Path(__file__).resolve().parents[2] / "install.sh"
FUNCTIONS = ("env_value", "web_enabled", "web_port", "web_host")


def _functions() -> str:
    text = INSTALL_SH.read_text()
    parts = []
    for name in FUNCTIONS:
        match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.M | re.S)
        if match is None:
            raise AssertionError(f"{name} is not in install.sh")
        parts.append(match.group(0))
    return "\n".join(parts)


@unittest.skipIf(shutil.which("bash") is None, "bash is not installed")
class TestInstallerEnvFile(unittest.TestCase):
    def run_with(self, env_text, command):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "baristaos.env")
            if env_text is not None:
                with open(path, "w") as handle:
                    handle.write(env_text)
            script = f'ENV_PATH="{path}"\n{_functions()}\n{command}\n'
            result = subprocess.run(
                ["bash", "-c", script],
                capture_output=True,
                text=True,
                timeout=10,
            )
        return result.returncode, result.stdout.strip()

    def enabled(self, value):
        code, _ = self.run_with(f"WEB_ENABLE={value}\n", "web_enabled")
        return code == 0

    def test_every_word_the_service_reads_as_false_disables_the_poll(self):
        for word, truth in STRTOBOOL_DEFAULT_TABLE.items():
            for spelling in (word, word.upper(), word.capitalize()):
                with self.subTest(spelling=spelling):
                    self.assertEqual(self.enabled(spelling), truth)

    def test_quotes_and_blanks_around_the_value_are_ignored(self):
        self.assertFalse(self.enabled('"off"'))
        self.assertFalse(self.enabled("'No'  "))
        self.assertFalse(self.enabled(" false"))

    def test_a_missing_file_or_setting_keeps_the_dashboard_on(self):
        self.assertEqual(self.run_with(None, "web_enabled")[0], 0)
        self.assertEqual(self.run_with("# WEB_ENABLE=false\n", "web_enabled")[0], 0)

    def test_blanks_around_the_name_still_count(self):
        # systemd reads "WEB_PORT = 9000" as a setting.
        self.assertEqual(self.run_with("WEB_PORT = 9000\n", "web_port")[1], "9000")
        code, _ = self.run_with("  WEB_ENABLE =off\n", "web_enabled")
        self.assertNotEqual(code, 0)

    def test_the_last_setting_wins(self):
        code, _ = self.run_with("WEB_ENABLE=false\nWEB_ENABLE=true\n", "web_enabled")
        self.assertEqual(code, 0)

    def test_port_defaults_to_8080(self):
        self.assertEqual(self.run_with(None, "web_port")[1], "8080")
        self.assertEqual(self.run_with('WEB_PORT="9000"\n', "web_port")[1], "9000")

    def test_host_follows_a_specific_bind_address(self):
        cases = {
            None: "127.0.0.1",
            "WEB_HOST=0.0.0.0\n": "127.0.0.1",
            "WEB_HOST=::\n": "127.0.0.1",
            "WEB_HOST=192.168.1.20\n": "192.168.1.20",
            "WEB_HOST=::1\n": "[::1]",
            "WEB_HOST=[::1]\n": "[::1]",
        }
        for env_text, host in cases.items():
            with self.subTest(env_text=env_text):
                self.assertEqual(self.run_with(env_text, "web_host")[1], host)


if __name__ == "__main__":
    unittest.main()
