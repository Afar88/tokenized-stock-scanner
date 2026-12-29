"""Offline tests for the server deploy files (hip4/deploy/): the systemd unit's secret wiring, fetch_secrets.sh with a
fake `aws` CLI (no AWS calls), shellcheck on the deploy scripts, and the daemon's push/headline start-up status.

    python3 -m unittest discover -s hip4/tests -v
"""
import getpass
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HIP4 = os.path.dirname(HERE)
DEPLOY = os.path.join(HIP4, "deploy")
sys.path.insert(0, HIP4)
import daemon as dm  # noqa: E402
import mm_core as mc  # noqa: E402

UNIT = os.path.join(DEPLOY, "hip4-daemon.service")
FETCH = os.path.join(DEPLOY, "fetch_secrets.sh")
INSTALL = os.path.join(DEPLOY, "install.sh")

GH = "github_pat_11AAAA_fake0123456789"
GEM = "AIzaFAKE-gemini_key.0123456789"

# Fake aws CLI: answers `ssm get-parameter --name /hip4/<x>` from $FAKE_AWS/<x>:
#   "ok <value>" -> prints value, exit 0;  "notfound" -> ParameterNotFound, exit 254;  missing file / "fail" -> exit 255
FAKE_AWS = r"""#!/usr/bin/env bash
name=""
while [[ $# -gt 0 ]]; do [[ "$1" = "--name" ]] && name="$2"; shift; done
f="$FAKE_AWS/$(basename "$name")"
if [[ -f "$f" ]]; then
  read -r kind value < "$f"
  case "$kind" in
    ok) printf '%s\n' "$value"; exit 0 ;;
    notfound) echo "An error occurred (ParameterNotFound) when calling the GetParameter operation: Parameter $name not found." >&2; exit 254 ;;
  esac
fi
echo "An error occurred (AccessDeniedException) when calling the GetParameter operation: secret-ish detail" >&2
exit 255
"""


def unit_lines():
    with open(UNIT) as f:
        return [ln.strip() for ln in f if ln.strip() and not ln.lstrip().startswith("#")]


class UnitFile(unittest.TestCase):
    def test_environment_files_in_order_secrets_last(self):
        lines = unit_lines()
        envs = [ln.split("=", 1)[1] for ln in lines if ln.startswith("EnvironmentFile=")]
        self.assertEqual(envs, ["/etc/hip4.env", "-/run/hip4/secrets.env"])

    def test_fetch_runs_as_root_before_start_from_root_owned_copy(self):
        lines = unit_lines()
        pre = [ln for ln in lines if ln.startswith("ExecStartPre=")]
        self.assertEqual(pre, ["ExecStartPre=+/usr/local/lib/hip4/fetch_secrets.sh"])
        self.assertLess(lines.index(pre[0]), lines.index(next(ln for ln in lines if ln.startswith("ExecStart="))))
        with open(INSTALL) as f:
            self.assertIn("/usr/local/lib/hip4/fetch_secrets.sh", f.read())

    def test_runtime_directory(self):
        lines = unit_lines()
        self.assertIn("RuntimeDirectory=hip4", lines)
        self.assertIn("RuntimeDirectoryMode=0700", lines)
        self.assertIn("User=ubuntu", lines)

    def test_scripts_executable_in_repo(self):
        for p in (FETCH, INSTALL):
            self.assertTrue(os.stat(p).st_mode & stat.S_IXUSR, p)


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class FetchSecrets(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.fake = os.path.join(self.d, "params")
        self.out = os.path.join(self.d, "run")
        os.mkdir(self.fake)
        self.aws = os.path.join(self.d, "aws")
        with open(self.aws, "w") as f:
            f.write(FAKE_AWS)
        os.chmod(self.aws, 0o755)

    def tearDown(self):
        shutil.rmtree(self.d)

    def param(self, name, line):
        with open(os.path.join(self.fake, name), "w") as f:
            f.write(line + "\n")

    def run_fetch(self, aws=True):
        env = dict(os.environ, FAKE_AWS=self.fake, HIP4_SECRETS_DIR=self.out, RUN_USER=getpass.getuser())
        if aws:
            env["AWS_BIN"] = self.aws
        else:
            env["AWS_BIN"] = ""
            env["PATH"] = "/usr/bin:/bin"
        p = subprocess.run(["bash", FETCH], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        log = p.stdout + p.stderr
        for secret in (GH, GEM, "secret-ish detail"):
            self.assertNotIn(secret, log)
        return log

    def secrets(self):
        path = os.path.join(self.out, "secrets.env")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path) as f:
            return f.read()

    def test_both_found(self):
        self.param("github_token", f"ok {GH}")
        self.param("gemini_api_key", f"ok {GEM}")
        log = self.run_fetch()
        self.assertEqual(self.secrets(), f"GITHUB_TOKEN={GH}\nGEMINI_API_KEY={GEM}\n")
        self.assertIn("2 of 2", log)
        self.assertEqual([n for n in os.listdir(self.out) if n != "secrets.env"], [])  # no temp files left

    def test_missing_parameter_is_skipped(self):
        self.param("github_token", f"ok {GH}")
        self.param("gemini_api_key", "notfound")
        log = self.run_fetch()
        self.assertEqual(self.secrets(), f"GITHUB_TOKEN={GH}\n")
        self.assertIn("not in Parameter Store", log)

    def test_failed_call_without_previous_file_skips(self):
        self.param("gemini_api_key", f"ok {GEM}")          # github_token: AccessDenied
        log = self.run_fetch()
        self.assertEqual(self.secrets(), f"GEMINI_API_KEY={GEM}\n")
        self.assertIn("WARNING", log)
        self.assertIn("AccessDeniedException", log)

    def test_failed_call_keeps_previous_value_but_removed_parameter_is_dropped(self):
        self.param("github_token", f"ok {GH}")
        self.param("gemini_api_key", f"ok {GEM}")
        self.run_fetch()
        self.param("github_token", "fail")                 # transient failure -> keep last token
        self.param("gemini_api_key", "notfound")           # deleted -> dropped
        log = self.run_fetch()
        self.assertEqual(self.secrets(), f"GITHUB_TOKEN={GH}\n")
        self.assertIn("keeping GITHUB_TOKEN from the previous", log)

    def test_rotation_replaces_value(self):
        self.param("github_token", f"ok {GH}")
        self.run_fetch()
        self.param("github_token", f"ok {GH}NEW")
        self.run_fetch()
        self.assertEqual(self.secrets(), f"GITHUB_TOKEN={GH}NEW\n")

    def test_unsafe_value_refused(self):
        self.param("github_token", 'ok bad"value\\x')
        self.param("gemini_api_key", f"ok {GEM}")
        log = self.run_fetch()
        self.assertEqual(self.secrets(), f"GEMINI_API_KEY={GEM}\n")
        self.assertIn("not allowed", log)

    def test_no_aws_cli_still_exits_0(self):
        log = self.run_fetch(aws=False)
        self.assertEqual(self.secrets(), "")
        self.assertIn("aws CLI not found", log)


@unittest.skipUnless(shutil.which("shellcheck"), "shellcheck not installed")
class ShellCheck(unittest.TestCase):
    def test_deploy_scripts_clean(self):
        p = subprocess.run(["shellcheck", FETCH, INSTALL, os.path.join(HIP4, "data_branch.sh")],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)


class HeadlineState(unittest.TestCase):
    def test_states(self):
        cfg = dict(mc.DEFAULT_CONFIG)
        self.assertEqual(dm.headline_state(cfg, {"GEMINI_API_KEY": GEM}), "on")
        self.assertEqual(dm.headline_state(cfg, {"GEMINI_API_KEY": "  "}), "off (no GEMINI_API_KEY)")
        self.assertEqual(dm.headline_state(cfg, {}), "off (no GEMINI_API_KEY)")
        cfg["headline_tripwire_enabled"] = False
        self.assertEqual(dm.headline_state(cfg, {"GEMINI_API_KEY": GEM}), "off (disabled in config)")

    def test_tripwire_reads_the_same_env_key(self):
        import headline_tripwire as ht
        old = os.environ.get("GEMINI_API_KEY")
        os.environ["GEMINI_API_KEY"] = GEM
        try:
            tw = ht.Tripwire(None, dict(mc.DEFAULT_CONFIG), lambda: 0, lambda *a, **k: None, [])
            self.assertEqual(tw.key, GEM)
        finally:
            if old is None:
                os.environ.pop("GEMINI_API_KEY")
            else:
                os.environ["GEMINI_API_KEY"] = old


if __name__ == "__main__":
    unittest.main()
