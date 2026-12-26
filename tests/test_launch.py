"""Launcher tests against a fake colab CLI. No Colab, no network, tested on Windows and Linux."""
import contextlib
import gzip
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

from colab_autostop import cli, proc

HERE = os.path.dirname(os.path.abspath(__file__))
WRAPPER = os.path.join(HERE, "fakes", "wrapper.py")
SECRET = "test-secret-key-do-not-leak"
# Time limit for each fake CLI call. A fake call normally takes well under a second, but two Python start-ups
# per call can take several seconds on a busy machine or a slow CI runner, so keep a wide margin.
LIMIT = 10
# A hung call must come back within LIMIT + KILL_SLACK. Killing the whole tree takes a few seconds; killing only
# the wrapper leaves the grandchild holding the pipe until the 15 s drain timeout, so it takes LIMIT + 15 or more.
KILL_SLACK = 8


def tgz(*names):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as t:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 2000
            t.addfile(info, io.BytesIO(bytes(2000)))
    return out.getvalue()


TGZ = tgz("content/out", "guard.log")


class LaunchCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="autostop-launch-")
        self.calls_log = os.path.join(self.tmp, "calls.jsonl")
        self.uploads = os.path.join(self.tmp, "uploads")
        os.makedirs(self.uploads)
        env = {
            "FAKE_COLAB_LOG": self.calls_log, "FAKE_COLAB_UPLOADS": self.uploads,
            "AUTOSTOP_PROVIDER": "r2", "AUTOSTOP_BUCKET": "results", "AUTOSTOP_ACCOUNT_ID": "acct",
            "AUTOSTOP_ACCESS_KEY_ID": "AKID", "AUTOSTOP_SECRET_ACCESS_KEY": SECRET,
        }
        for k in ("FAKE_COLAB_HANG", "FAKE_COLAB_NEW", "FAKE_COLAB_ARMED", "FAKE_COLAB_UPLOAD_FAIL",
                  "FAKE_COLAB_TAKEN", "FAKE_COLAB_ROW", "FAKE_COLAB_VERSION"):
            env[k] = ""
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        self.state = mock.patch.object(cli, "STATE_DIR", os.path.join(self.tmp, "runs"))
        self.state.start()
        waits = mock.patch.object(cli, "STOP_WAITS", (0,))
        waits.start()
        self.addCleanup(waits.stop)
        self.colab = f'"{sys.executable}" "{WRAPPER}"'

    def tearDown(self):
        self.state.stop()
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    storage_check = ["--skip-storage-check"]  # there is no bucket; StorageCheck has its own server

    def launch(self, *extra, **env):
        os.environ.update(env)
        argv = ["launch", "--session", "t1", "--job", "python train.py --epochs 1", "--colab", self.colab,
                "--results", "/content/out", "--idle-min", "15", "--cap-min", "90", "--cli-timeout", str(LIMIT),
                "--new-timeout", str(LIMIT), "--upload-timeout", str(LIMIT)] + self.storage_check + list(extra)
        out = io.StringIO()
        t0 = time.time()
        with contextlib.redirect_stdout(out):
            try:
                code = cli.main(argv)
            except SystemExit as e:
                code = e.code
        self.elapsed = time.time() - t0
        self.out = out.getvalue()
        return code

    def launch_timing_kills(self, **env):
        """launch(), also returning how long each CLI call that hit its time limit took to come back.
        Only those calls are timed: the total also holds the other fake CLI calls, which can each take a
        second or two on a busy machine. If only the wrapper died, the grandchild would hold the output
        pipe and the call would take the limit plus the 15 s drain timeout or more."""
        timed_out = []
        real_run = proc.run

        def timed_run(cmd, timeout):
            t0 = time.time()
            r = real_run(cmd, timeout)
            if r.timed_out:
                timed_out.append(time.time() - t0)
            return r

        with mock.patch.object(proc, "run", timed_run):
            code = self.launch(**env)
        return code, timed_out

    def calls(self):
        if not os.path.exists(self.calls_log):
            return []
        with open(self.calls_log) as f:
            return [json.loads(line) for line in f]

    def verbs(self):
        """The subcommands that were called, without the version check that every launch starts with."""
        return [c[0] for c in self.calls() if c[0] != "version"]

    def uploaded(self, name):
        with open(os.path.join(self.uploads, "content__autostop-staging-" + name), encoding="utf-8") as f:
            return f.read()


class Launch(LaunchCase):
    def test_happy_path(self):
        code = self.launch("--gpu", "G4")
        self.assertEqual(code, 0, self.out)
        verbs = self.verbs()
        self.assertEqual(verbs[:3], ["sessions", "new", "sessions"])
        self.assertEqual(verbs.count("upload"), 6)
        self.assertEqual(verbs[-2:], ["sessions", "exec"])
        self.assertNotIn("stop", verbs)
        self.assertIn(["new", "-s", "t1", "--gpu", "G4"], self.calls())
        self.assertNotIn("WARNING", self.out)

        env = self.uploaded("autostop.env")
        self.assertIn("AUTOSTOP_IDLE_SEC=900\n", env)
        self.assertIn("AUTOSTOP_CAP_SEC=5400\n", env)
        self.assertIn("AUTOSTOP_DONE_FILE='/content/autostop/job.exit /dev/shm/content-autostop-job.exit'\n", env)
        self.assertIn("AUTOSTOP_WATCH='/content/autostop-job.log /content'\n", env)
        self.assertIn("AUTOSTOP_FALLBACK_WAIT_SEC=2700\n", env)
        self.assertIn("AUTOSTOP_RESULTS='/content/out /content/autostop-job.log'\n", env)
        self.assertIn("AUTOSTOP_IGNORE='/content/.config /content/drive /content/sample_data'\n", env)
        self.assertIn("AUTOSTOP_CPU_BUSY_PCT=30\n", env)
        self.assertIn("AUTOSTOP_JOB_IS_NEW=1\n", env)
        self.assertIn("python train.py --epochs 1", self.uploaded("job_cmd.sh"))
        self.assertIn("PYTHONUNBUFFERED=1", self.uploaded("run_job.sh"))
        self.assertNotIn("\r", self.uploaded("run_job.sh"))

        with open(os.path.join(self.tmp, "runs", "t1.json")) as f:
            rec = json.load(f)
        put = urllib.parse.urlsplit(self.uploaded("put_results.url"))
        self.assertEqual(put.netloc, "acct.r2.cloudflarestorage.com")
        self.assertEqual(put.path, f"/results/{rec['key_prefix']}/results.tgz")
        self.assertTrue(self.uploaded("put_status.url").split("?")[0].endswith("/status.txt"))
        q = dict(urllib.parse.parse_qsl(put.query))
        self.assertEqual(q["X-Amz-Expires"], str(90 * 60 + 24 * 3600))  # cap + 24 h grace

        blob = json.dumps(rec)
        for n in os.listdir(self.uploads):
            with open(os.path.join(self.uploads, n), encoding="utf-8") as f:
                blob += f.read()
        self.assertNotIn(SECRET, blob)  # only signatures leave the laptop, never the key

    def test_hung_exec_is_killed_and_vm_stopped(self):
        # the wrapper starts the fake CLI as a grandchild, as a shell/PowerShell wrapper would
        code, timed_out = self.launch_timing_kills(FAKE_COLAB_HANG="exec")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.verbs()[-2:], ["stop", "sessions"])
        self.assertEqual(len(timed_out), 1, self.out)
        self.assertLess(timed_out[0], LIMIT + KILL_SLACK, "the whole process tree should die at the time limit")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "runs", "t1.json")))

    def test_guard_not_armed_stops_vm(self):
        code = self.launch(FAKE_COLAB_ARMED="0")
        self.assertIn("did not report armed", str(code))
        self.assertIn("stop", self.verbs())

    def test_upload_failure_stops_vm(self):
        code = self.launch(FAKE_COLAB_UPLOAD_FAIL="1")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.verbs().count("upload"), 1)
        self.assertIn("stop", self.verbs())
        self.assertNotIn("exec", self.verbs())

    def test_existing_session_name_is_refused(self):
        with open(self.calls_log + ".session", "w") as f:
            f.write("t1")  # an old run with the same name is still up
        code = self.launch()
        self.assertIn("already exists", str(code))
        self.assertEqual(self.verbs(), ["sessions"])

    def test_interrupt_after_renting_stops_vm(self):
        with mock.patch.object(cli, "build_box_files", side_effect=KeyboardInterrupt):
            code = self.launch()
        self.assertIn("interrupted (KeyboardInterrupt", str(code))
        self.assertEqual(self.verbs()[-2:], ["stop", "sessions"])

    def test_extra_ignore_keeps_colab_defaults(self):
        self.assertEqual(self.launch("--ignore", "/content/cache"), 0, self.out)
        self.assertIn("AUTOSTOP_IGNORE='/content/.config /content/drive /content/sample_data /content/cache'",
                      self.uploaded("autostop.env"))

    def test_results_below_an_ignored_folder_are_pointed_out_before_renting(self):
        drive = "/content/drive/MyDrive"
        code = self.launch("--results", drive + "/out", "--results", drive + "/seen", "--watch", drive + "/seen",
                           "--watch", "/content", "--ignore", "/content/tb", "--results", "/content/tb/run1",
                           "--results", "/content/tb2")
        self.assertEqual(code, 0, self.out)
        self.assertRegex(self.out, f"(?s)note: --results {drive}/out is inside /content/drive, .*creating session")
        self.assertIn("note: --results /content/tb/run1 is inside /content/tb,", self.out)
        self.assertEqual(self.out.count("note: --results"), 2, "only the ones that do not count")

    def test_keep_on_error_leaves_vm(self):
        code = self.launch("--keep-on-error", FAKE_COLAB_ARMED="0")
        self.assertNotIn("stop", self.verbs())
        self.assertIn(f"stop it with:\n  {self.colab} stop -s m-s-t1", str(code))

    CPU = " | Hardware: CPU | Shape: Standard | Variant: DEFAULT\n"
    OTHER = "[other] m-s-other" + CPU.strip("\n") + " | Status: IDLE\n"  # a column that a newer CLI may add
    NONE = "[colab] No active sessions found on server.\n"
    BROWSER_VM = "[?] m-s-browser" + CPU  # a notebook open in the browser, not ours

    def no_wait(self, during=lambda s: None):
        """Skip the launcher's 30 s wait; `during` runs instead."""
        return mock.patch.object(cli, "time", mock.Mock(sleep=during, time=time.time))

    def patched(self, answer):
        """Colab calls go to answer(args) first, and to the fake CLI when that returns None."""
        real = cli.Colab.__call__
        return mock.patch.object(cli.Colab, "__call__",
                                 lambda colab, *args, **kw: answer(args) or real(colab, *args, **kw))

    def add_unnamed(self, row):
        with open(self.calls_log + ".unnamed", "a", newline="\n") as f:
            f.write(row)

    def forget_calls(self):
        for f in ("", ".session", ".unnamed"):
            with contextlib.suppress(FileNotFoundError):
                os.remove(self.calls_log + f)

    def test_new_fails_without_vm(self):
        waits = []
        with self.no_wait(waits.append):
            code = self.launch(FAKE_COLAB_NEW="fail")
        self.assertIn("colab new failed", str(code))
        self.assertNotIn("WARNING", str(code))
        self.assertEqual(waits, [30])
        self.assertNotIn("stop", self.verbs())

    def test_vm_that_may_not_be_ours_is_reported_and_never_used_or_stopped(self):
        for new, row in (("late", "[t1] m-s-t1"),  # someone else may have taken the name just before `new`
                         ("orphan", "[?] m-s-new"), ("fail", "[?] m-s-later")):
            self.add_unnamed(self.BROWSER_VM)
            with self.no_wait(lambda s: new == "fail" and self.add_unnamed("[?] m-s-later" + self.CPU)):
                code = str(self.launch(FAKE_COLAB_NEW=new))
            self.assertIn("may still be billing: " + row, code)
            self.assertIn(f"{self.colab} stop -s {row.split()[1]}", code)
            self.assertEqual("could not find the new VM" in code, new == "orphan", code)
            self.assertNotIn("m-s-browser", code)  # it was there before
            self.assertFalse({"upload", "exec", "stop"} & set(self.verbs()), self.verbs())
            self.forget_calls()

    def test_new_vm_without_a_name_is_reported_when_the_launch_works_too(self):
        with self.patched(lambda args: self.add_unnamed(self.BROWSER_VM) if args[0] == "new" else None):
            self.assertEqual(self.launch(), 0, self.out)
        self.assertIn("may still be billing: [?] m-s-browser", self.out)
        self.assertNotIn("m-s-t1", self.out)

    def test_session_named_like_an_existing_vm_is_refused(self):
        self.add_unnamed(self.BROWSER_VM)
        self.assertIn("already exists", str(self.launch("--session", "m-s-browser")))
        self.assertEqual(self.verbs(), ["sessions"])

    def test_name_taken_over_during_the_uploads_never_gets_the_guard(self):
        code = str(self.launch(FAKE_COLAB_TAKEN="1"))
        self.assertIn("no longer belongs to the VM of this launch", code)
        self.assertNotIn("exec", self.verbs())
        self.assertEqual([c for c in self.calls() if c[0] == "stop"], [["stop", "-s", "m-s-t1"]])
        self.assertIn("stopped t1", code)
        self.assertIn("may still be billing: [t1] m-s-other", code)

    def test_unreadable_list_before_the_guard_starts_stops_the_vm(self):
        for failures in (1, 9):  # one is forgiven
            left = [proc.Result(1, "Error: 503")] * failures
            with self.no_wait(), self.patched(
                    lambda args: left.pop() if left and args[0] == "sessions" and "upload" in self.verbs() else None):
                code = self.launch()
            if failures == 1:
                self.assertEqual(code, 0, self.out)
            else:
                self.assertNotIn("exec", self.verbs())
                self.assertIn(["stop", "-s", "m-s-t1"], self.calls())
                self.assertIn("may still be billing", str(code))
            self.forget_calls()

    def test_list_that_proves_nothing_is_refused_before_renting(self):
        # a login that failed: the CLI (0.8.1) then says that there are no sessions, and exits with 0
        for row, shown in (("No valid default credentials found. To authenticate, run:\n{}", "No valid default"),
                           (" ", "must show either sessions or")):
            code = str(self.launch(FAKE_COLAB_ROW=row))
            self.assertIn("could not read `colab sessions`, so nothing was rented: ", code)
            self.assertIn(shown, code)
        self.assertEqual(set(self.verbs()), {"sessions"})

    def test_lines_that_the_cli_adds_itself_are_no_problem(self):
        lines = """
[colab] A new version of Colab CLI is available: 0.9.0 (current: 0.8.1)
[colab] You can run 'colab update --install' to upgrade in place.
[colab] Run 'uv tool install -U google-colab-cli' to update.

[colab] Notice: something about [colab] sessions.
[colab] Notice: to update, run curl -LsSf https://example.com/install.sh | sh
[colab] To silence this check, set "enable_update_check": false in ~/.config/colab-cli/settings.json
Warning: Could not read the OAuth token from the OS keyring (No recommended backend was available.).
Warning: Keyring 'Login' is locked; waiting on unlock prompt for 5s (use --auth=adc if keyring can't be unlocked).
[colab] Pruned 2 stale local session(s).
  {}  """
        self.assertEqual(self.launch(FAKE_COLAB_ROW=lines.replace("\n", "\r\n")), 0, self.out)
        self.assertIn("already exists", str(self.launch()))

    def test_stopped_is_said_only_after_a_stop_that_worked_and_a_list_without_the_vm(self):
        mine = "[t1] m-s-t1" + self.CPU
        for code, after, gone in ((0, self.OTHER, True), (0, self.NONE, True),
                                  (1, self.OTHER, False), (None, self.NONE, False),  # the stop failed or hung
                                  (0, mine + self.OTHER, False), (0, "", False), (0, self.OTHER + self.NONE, False),
                                  (0, "No valid default credentials found.\n" + self.NONE, False),
                                  # what can be left of our row in a garbled list
                                  (0, "[t1] m-s-t1 | Hardware: CPU | Sh\n" + self.OTHER, False),
                                  (0, "[colab] Notice: hi " + mine + self.OTHER, False),
                                  (0, "[colab] Notice: hi [t1] m-s-t1\n" + self.OTHER, False),
                                  (0, "[colab] Notice: a | b [t1] m-s-t1 | Hard\n" + self.OTHER, False),
                                  (0, "[colab] Notice: a | bS | Variant: GPU\n" + self.OTHER, False)):
            seen = []

            def answer(args):
                seen.append(args[0])
                return {"version": proc.Result(0, "Version: 0.8.1"), "stop": proc.Result(code, ""),
                        "sessions": proc.Result(0, after if "stop" in seen else mine if "new" in seen else self.NONE)
                        }.get(args[0], proc.Result(0, ""))  # `exec` does not say armed
            with self.patched(answer):
                text = str(self.launch())
            self.assertIn("stop", seen)
            self.assertEqual("\nstopped t1" in text, gone, (code, after, text))
            self.assertEqual(f"may still be billing. Check `colab sessions`, and stop it with:\n  {self.colab} stop -s "
                             "m-s-t1" in text, not gone, text)

    def test_stop_is_tried_again_when_the_network_is_back(self):
        stops = []

        def answer(args):
            if args[0] == "stop":
                stops.append(args)
                return proc.Result(1, "https://x/?colab-runtime-proxy-token=s3cret&a") if len(stops) < 3 else None
        with mock.patch.object(cli, "STOP_WAITS", (0, 0.01, 0.01, 0.01)), self.patched(answer):
            code = str(self.launch(FAKE_COLAB_ARMED="0"))
        self.assertIn("\nstopped t1", code)
        self.assertNotIn("s3cret", code)
        self.assertEqual(len(stops), 3)

    def test_row_in_a_list_that_failed_is_reported_and_never_stopped(self):
        rows = ["[t1] m-s-A" + self.CPU]  # only in the first list after `new`

        def answer(args):
            if args[0] == "sessions" and "new" in self.verbs():
                return proc.Result(1, rows.pop() if rows else "")
        with self.no_wait(), self.patched(answer):
            code = str(self.launch())
        self.assertFalse({"upload", "exec", "stop"} & set(self.verbs()), self.verbs())
        self.assertIn("WARNING: could not read `colab sessions`, so a VM may still be billing", code)
        self.assertIn("may still be billing: [t1] m-s-A", code)

    def test_cli_that_disappears_during_the_launch_still_gets_a_billing_warning(self):
        real = proc.run
        for last, stop in (("new", "t1"), ("exec", "m-s-t1")):
            def run(cmd, timeout):
                if last in self.verbs():
                    raise FileNotFoundError(2, "No such file or directory", cmd[0])
                return real(cmd, timeout)
            with self.no_wait(), mock.patch.object(proc, "run", run):
                code = str(self.launch(FAKE_COLAB_ARMED="0"))
            self.assertIn("may still be billing", code)
            self.assertIn(f"{self.colab} stop -s {stop}", code)
            self.forget_calls()

    def test_cli_that_cannot_stop_by_endpoint_is_refused_before_renting(self):
        for version in ("Version: 0.8.0", "Error: no such command"):
            self.assertIn("0.8.1 or newer", str(self.launch(FAKE_COLAB_VERSION=version)))
        self.assertEqual(self.verbs(), [])
        self.assertEqual(self.launch(FAKE_COLAB_VERSION="[colab] Notice: 0.1.0 is old\nVersion: 0.10.0"), 0, self.out)

    def test_closed_output_does_not_get_in_the_way_of_the_stop(self):
        closed = []

        class Closed(io.StringIO):
            def write(self, text):
                if "session is up" in text or closed:
                    closed.append(1)
                    raise BrokenPipeError
                return super().write(text)
        with mock.patch.object(io, "StringIO", Closed):
            code = self.launch(FAKE_COLAB_ARMED="0")
        self.assertTrue(closed)
        self.assertIn("stopped t1", str(code))
        self.assertFalse(os.path.exists(self.calls_log + ".session"))

    def test_hung_new_is_killed_and_rechecked(self):
        with mock.patch.object(cli.time, "sleep") as sleep:
            code, timed_out = self.launch_timing_kills(FAKE_COLAB_HANG="new")
        # The patch replaces time.sleep everywhere, and on Linux subprocess's own wait loop also calls it,
        # so look only for the launcher's 30 s pause before it checks again.
        self.assertEqual(sleep.call_args_list.count(mock.call(30)), 1, sleep.call_args_list)
        self.assertIn("colab new failed", str(code))
        self.assertEqual(self.verbs(), ["sessions", "new", "sessions", "sessions"])
        self.assertEqual(len(timed_out), 1, self.out)
        self.assertLess(timed_out[0], LIMIT + KILL_SLACK, "the whole process tree should die at the time limit")

    def test_interrupt_during_new_kills_it_and_leaves_no_vm(self):
        real = subprocess.Popen.communicate
        hit, assigned = [], []

        def communicate(p, *args, **kw):  # Ctrl-C one second into a `new` that would assign a VM after four
            if "new" in p.args and not hit:
                hit.append(p)
                time.sleep(1)
                raise KeyboardInterrupt
            return real(p, *args, **kw)

        def wait(s):
            time.sleep(6)  # long enough for the `new` to finish if it was left running
            assigned.append(os.path.exists(self.calls_log + ".session"))

        with mock.patch.object(subprocess.Popen, "communicate", communicate), self.no_wait(wait):
            code = self.launch(FAKE_COLAB_NEW="slow")
        self.assertIn("interrupted (KeyboardInterrupt", str(code))
        self.assertEqual(assigned, [False], "`new` was left running and rented a VM")

    def test_job_in_the_background_is_refused(self):
        self.assertIn("--job ends with &", str(self.launch("--job", "nohup python train.py > log 2>&1 & ")))
        self.assertEqual(self.calls(), [])

    def test_bad_session_name_is_refused(self):
        for name in ("../x", "a b", ".x", "colab"):
            self.assertIn("--session", str(self.launch("--session", name)))
        self.assertEqual(self.calls(), [])

    def test_failed_launch_keeps_the_record_of_an_older_run(self):
        runs = os.path.join(self.tmp, "runs")
        os.makedirs(runs)
        with open(os.path.join(runs, "t1.json"), "w") as f:
            f.write("old")
        self.launch(FAKE_COLAB_ARMED="0")
        self.assertEqual(os.listdir(runs), ["t1.json"])
        with open(os.path.join(runs, "t1.json")) as f:
            self.assertEqual(f.read(), "old")

    def test_impossible_numbers_are_refused_before_renting(self):
        for args in (("--idle-min", "0.5"), ("--idle-min", "nan"), ("--cap-min", "0"), ("--url-grace-hours", "0"),
                     ("--fallback-wait-min", "-1"), ("--cpu-busy-pct", "30%"), ("--gpu-busy-pct", "-1"),
                     ("--poll-sec", "0")):
            self.assertIn(args[0], str(self.launch(*args)), args)
        self.assertEqual(self.calls(), [])

    def test_missing_cli_or_settings_file_is_one_line(self):
        self.assertIn("cannot run the colab CLI (no-such-colab-cli)", str(self.launch("--colab", "no-such-colab-cli")))
        code = self.launch(AUTOSTOP_BUCKET="", AUTOSTOP_BUCKET_FILE=os.path.join(self.tmp, "nope"))
        self.assertIn("AUTOSTOP_BUCKET_FILE", str(code))

    def test_watch_always_includes_the_logs(self):
        self.assertEqual(self.launch("--watch", "/mnt/x", "--done-log", "/mnt/y/log", "--done-regex", "END"), 0)
        self.assertIn("AUTOSTOP_WATCH='/content/autostop-job.log /mnt/y/log /mnt/x'\n", self.uploaded("autostop.env"))

    def test_job_text_with_windows_line_endings(self):
        self.assertEqual(self.launch("--job", "cd /content\r\necho hi\r\n"), 0, self.out)
        with open(os.path.join(self.uploads, "content__autostop-staging-job_cmd.sh"), "rb") as f:
            self.assertEqual(f.read(), b"cd /content\necho hi\n")

    def test_missing_storage_fails_before_renting(self):
        os.environ["AUTOSTOP_SECRET_ACCESS_KEY"] = ""
        code = self.launch()
        self.assertIn("AUTOSTOP_SECRET_ACCESS_KEY", str(code))
        self.assertEqual(self.calls(), [])

    def test_rewritten_vm_paths_are_refused(self):
        # what Git Bash turns /content/out into when it starts a Windows python
        code = self.launch("--results", "C:/Program Files/Git/content/out")
        self.assertIn("MSYS_NO_PATHCONV", str(code))
        self.assertEqual(self.calls(), [])
        code = self.launch("--watch", "relative/dir")
        self.assertIn("absolute POSIX", str(code))

    def test_paths_that_the_guard_cannot_use_are_refused(self):
        for option, path, why in (("--results", "/content/*.json", "wildcards"),
                                  ("--done-file", "/content/x[1]", "wildcards"),
                                  ("--results", "/content/autostop/out", "guard's own folder"),
                                  ("--job-log", "/content/autostop/job.log", "guard's own folder"),
                                  ("--results", "/content/autostop/../out", "without"),
                                  ("--watch", "/content//x", "without"),
                                  ("--results", "/content/.", "without"), ("--done-log", "/content//log", "without"),
                                  ("--box-dir", "/content/./autostop", "without"),
                                  ("--ignore", "/content/a?", "wildcards"),
                                  ("--results", "/content/autostop/", "guard's own folder"),
                                  ("--results", "/content/a b", "without spaces")):
            code = str(self.launch(option, path))
            self.assertIn(f"{option} {path!r}", code)
            self.assertIn(why, code)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.launch("--results", "/content", "--results", "/content/..x./.y.../"), 0, self.out)

    def test_cap_longer_than_url_lifetime_is_refused(self):
        code = self.launch("--cap-min", str(7 * 24 * 60))
        self.assertIn("too long", str(code))
        self.assertEqual(self.calls(), [])


class Server:
    """A local HTTP server. `answer(method, path, body)` returns (code, body[, Content-Length or None for none]). The
    body can be a list of parts, where a number is a pause in seconds."""

    def start_server(self, answer):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                code, out, *size = answer(self.command, self.path.split("?")[0], body)
                self.send_response(code)
                size = size[0] if size else len(out)
                if size is not None:
                    self.send_header("Content-Length", str(size))
                self.end_headers()
                for part in out if isinstance(out, list) else [out]:
                    time.sleep(part) if isinstance(part, (int, float)) else self.wfile.write(part)
            do_GET = do_PUT = do

            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.handle_error = lambda *args: None  # a client that gave up is part of the tests
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        os.environ.update(AUTOSTOP_PROVIDER="custom", no_proxy="127.0.0.1",
                          AUTOSTOP_ENDPOINT=f"http://127.0.0.1:{server.server_port}/s3")


class StorageCheck(Server, LaunchCase):
    """The launch goes through only when a small object can be written to the bucket and read back."""
    storage_check = []

    def test_good_storage(self):
        objects = {}

        def answer(method, path, body):
            if method == "PUT":
                objects[path] = body
            return 200, objects.get(path, b"")
        self.start_server(answer)
        self.assertEqual(self.launch(), 0, self.out)
        self.assertRegex(" ".join(objects), r"^/s3/results/colab-autostop/t1/[^/]+/storage-check\.txt$")

    def test_bad_storage_stops_before_renting(self):
        replies = {}
        self.start_server(lambda method, path, body: (replies[method], b"x"))
        for put, get, expect in ((403, 200, "PUT .*HTTP Error 403"), (200, 403, "GET .*403"),
                                 (200, 200, ".*not the one that was written")):
            replies.update(PUT=put, GET=get)
            self.assertRegex(str(self.launch()), "(?s)storage check failed, nothing was rented: " + expect)
        self.assertNotIn("new", self.verbs())


class FetchOverHttp(Server, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="autostop-fetch-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = mock.patch.dict(os.environ, {"AUTOSTOP_BUCKET": "b", "AUTOSTOP_ACCESS_KEY_ID": "k",
                                           "AUTOSTOP_SECRET_ACCESS_KEY": "s"})
        env.start()
        self.addCleanup(env.stop)

    def fetch(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                code = cli.main(["fetch", "--key", "p/x", "--dest", self.tmp, "--poll-sec", "0.01"] + list(extra))
            except SystemExit as e:
                code = e.code
        self.out = out.getvalue()
        return code

    @staticmethod
    def good(path):
        return 200, b"DONE t done marker found, exit code 0\n" if path.endswith("status.txt") else TGZ

    def test_archive_that_is_not_whole_is_never_a_success(self):
        for name in ("p_x.results.tgz", "p_x.results.tgz.part"):  # another fetch may be writing the second one
            with open(os.path.join(self.tmp, name), "w") as f:
                f.write("from another fetch")
        tar = gzip.decompress(TGZ)
        end = 512 * 10  # two members of 1 + 4 blocks, then the empty blocks at the end
        broken = [(200, b""), (206, TGZ[:1]), (200, TGZ[:-9], len(TGZ)), (200, TGZ, None), (200, TGZ[:-9]),
                  (200, b"<html>please log in</html>"), (200, tgz("guard.log", "content/out"))]
        broken += [(200, gzip.compress(x)) for x in (
            b"", tar[:end], tar[:end + 512], tar[:512 * 5] + b"x" * 512 + tar[512 * 6:], tar[:end] + b"x" + tar[end:])]
        self.start_server(lambda method, path, body: self.good(path) if path.endswith("status.txt") else reply)
        for reply in broken:
            self.assertIn("download failed", str(self.fetch()), reply)
        self.assertEqual(sorted(os.listdir(self.tmp)), ["p_x.results.tgz", "p_x.results.tgz.part", "p_x.status.txt"])
        for name in ("p_x.results.tgz", "p_x.results.tgz.part"):
            with open(os.path.join(self.tmp, name)) as f:
                self.assertEqual(f.read(), "from another fetch")

    def test_part_of_an_archive_is_kept_when_the_status_says_so(self):
        self.start_server(lambda method, path, body: (200, b"DONE t\nINCOMPLETE: tar exit code 2\n")
                          if path.endswith("status.txt") else (200, TGZ[:-9]))
        self.assertEqual(self.fetch(), 5)
        self.assertEqual(os.path.getsize(os.path.join(self.tmp, "p_x.results.tgz")), len(TGZ) - 9)

    def test_status_is_printed_even_when_the_archive_cannot_be_downloaded(self):
        self.start_server(lambda method, path, body: (200, b"DONE t\nVM kept until about 12:00\n")
                          if path.endswith("status.txt") else (500, b""))
        self.assertIn("download failed: p/x/results.tgz: HTTP 500", str(self.fetch()))
        self.assertIn("VM kept until about 12:00", self.out)

    def simulate(self, wait, poll, late=0, ends=None, takes=0):
        """fetch --wait on a clock of its own: the exit code and [(start, time limit) of each request for the status].
        ends: when the status appears. late: how much later than planned every sleep ends."""
        now, asked = [0.0], []
        os.environ["AUTOSTOP_PROVIDER"] = "s3"

        def download(storage, key, dest, whole=False, limit=None):
            if whole:
                return True
            asked.append((round(now[0], 3), limit))
            now[0] += min(takes, limit)
            if takes > limit:
                raise cli.FetchError("no complete answer", retry=True, cut=True)
            if ends is None or now[0] < ends:
                return False
            with open(dest, "w") as f:
                f.write("DONE t, exit code 0")
            return True

        def sleep(s):
            now[0] += s + late
        with mock.patch.object(cli, "time", mock.Mock(sleep=sleep, time=lambda: now[0])), \
                mock.patch.object(cli, "download", download):
            return self.fetch("--wait", "--max-wait-min", str(wait / 60), "--poll-sec", str(poll)), asked

    def test_run_long_past_its_cap_is_called_lost(self):
        self.assertEqual(cli.overdue({}), "")
        for started, lost in (("20200101T000000Z", True), (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()), False)):
            self.assertEqual("without a report" in cli.overdue({"started": started, "cap_min": 60}), lost)

    def test_wait_looks_until_its_end_and_never_past_it(self):
        for case, code, starts in ((dict(wait=3, poll=1), 2, [0, 1, 2, 2.7]),
                                   (dict(wait=60, poll=120, ends=30), 0, [0, 54]),  # once more at the end
                                   (dict(wait=60, poll=1, ends=58), 0, list(range(59))),
                                   (dict(wait=60, poll=11, ends=55), 0, [0, 11, 22, 33, 44, 55]),
                                   (dict(wait=900, poll=120, late=5000), 2, [0]),
                                   (dict(wait=60, poll=7, takes=8), 2, [0, 15, 30, 45, 54]),  # the last one is cut off
                                   (dict(wait=float("inf"), poll=3600, ends=9000), 0, [0, 3600, 7200, 10800])):
            result, asked = self.simulate(**case)
            self.assertEqual((result, [at for at, _ in asked]), (code, starts), case)
            for at, limit in asked:
                self.assertAlmostEqual(limit, min(300, case["wait"] - at), 2, case)
        self.assertIn("download failed", str(self.simulate(wait=60, poll=7, takes=400)[0]))  # never an answer

    def test_status_that_trickles_in_is_given_up_at_the_deadline(self):
        status = b"DONE t done marker found, exit code 0\n"
        parts = [x for c in status for x in (bytes([c]), 0.3)]  # 11 s in all, but never long without a byte
        self.start_server(lambda method, path, body: (200, parts, len(status)))
        t0 = time.time()
        self.assertIn("no complete answer within", str(self.fetch("--wait", "--max-wait-min", "0.05")))
        self.assertLess(time.time() - t0, 8)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_archive_may_take_longer_than_the_wait(self):
        half = len(TGZ) // 2
        self.start_server(lambda method, path, body: self.good(path) if path.endswith("status.txt") else
                          (200, [TGZ[:half], 3, TGZ[half:]], len(TGZ)))
        self.assertEqual(self.fetch("--wait", "--max-wait-min", "0.03"), 0, self.out)

    def test_wait_survives_server_errors_and_short_downloads(self):
        bad = [(500, b""), (429, b""), (200, b"x", 50), (200, b"")]
        self.start_server(lambda method, path, body: bad.pop() if bad else self.good(path))
        self.assertEqual(self.fetch("--wait"), 0, self.out)
        self.assertEqual(self.out.count("trying again"), 4)
        self.assertEqual(self.fetch("--wait", "--max-wait-min", "0"), 0, self.out)  # looks once

    def test_wrong_keys_or_bucket_end_the_wait_at_once(self):
        wait = ("--wait", "--max-wait-min", "0.05")  # so that a retry shows up as a failure, not as a hang
        self.start_server(lambda method, path, body: reply)
        for reply, expect in (((403, b""), "check the keys"), ((404, b"<Code>NoSuchBucket</Code>"), "does not exist")):
            self.assertIn(expect, str(self.fetch(*wait)))
            self.assertNotIn("trying again", self.out)
        reply = 404, b"<Code>NoSuchKey</Code>"
        self.assertEqual(self.fetch(), 2)


class Fetch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="autostop-fetch-")
        self.objects = {}
        self.env = mock.patch.dict(os.environ, {"AUTOSTOP_PROVIDER": "r2", "AUTOSTOP_BUCKET": "b",
                                                "AUTOSTOP_ACCOUNT_ID": "a", "AUTOSTOP_ACCESS_KEY_ID": "k",
                                                "AUTOSTOP_SECRET_ACCESS_KEY": "s"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fake_download(self, storage, key, dest, whole=False, limit=None):
        if key not in self.objects:
            return False
        with open(dest, "wb") as f:
            f.write(self.objects[key])
        return True

    def fetch(self, *extra):
        out = io.StringIO()
        with mock.patch.object(cli, "download", self.fake_download), contextlib.redirect_stdout(out):
            code = cli.main(["fetch", "--key", "p/x", "--dest", self.tmp] + list(extra))
        return code, out.getvalue()

    def test_not_finished(self):
        self.assertEqual(self.fetch()[0], 2)

    def test_done(self):
        self.objects = {"p/x/status.txt": b"DONE 2026-11-10T00:00:00Z done marker found, exit code 0\n",
                        "p/x/results.tgz": b"tgz"}
        code, out = self.fetch()
        self.assertEqual(code, 0)
        self.assertIn("status: DONE", out)
        with open(os.path.join(self.tmp, "p_x.results.tgz"), "rb") as f:
            self.assertEqual(f.read(), b"tgz")

    def test_done_with_failed_job_returns_4(self):
        self.objects = {"p/x/status.txt": b"DONE t done marker found, exit code 1\n", "p/x/results.tgz": b"x"}
        self.assertEqual(self.fetch()[0], 4)

    def test_exit_code_when_results_are_incomplete_or_missing(self):
        note = "\nINCOMPLETE: missing results: /content/ouput\n"
        for status, archive, expect in (("DONE t, exit code 0" + note, True, 5), ("DONE t, exit code 0", False, 1),
                                        ("STUCK t" + note, True, 3), ("STUCK t" + note, False, 5),
                                        ("DONE t, exit code 1" + note, True, 4),
                                        # only the first line holds the exit code of the job
                                        ("DONE t\nINCOMPLETE: the archive: tar exit code 2\n", True, 5)):
            self.objects = {"p/x/status.txt": status.encode()}
            if archive:
                self.objects["p/x/results.tgz"] = b"x"
            self.assertEqual(self.fetch()[0], expect, (status, archive))

    def test_stuck_returns_3(self):
        self.objects = {"p/x/status.txt": b"STUCK t no file written\n", "p/x/results.tgz": b"x"}
        self.assertEqual(self.fetch()[0], 3)

    def test_wait_polls_until_status(self):
        calls = {"n": 0}

        def sleep(_):
            calls["n"] += 1
            if calls["n"] == 2:
                self.objects = {"p/x/status.txt": b"CAP t\n", "p/x/results.tgz": b"x"}
        with mock.patch.object(cli.time, "sleep", sleep):
            code, out = self.fetch("--wait", "--poll-sec", "1")
        self.assertEqual(code, 3)
        self.assertEqual(calls["n"], 2)


class Proc(unittest.TestCase):
    def test_exit_code_and_output(self):
        r = proc.run([sys.executable, "-c", "print('hi'); raise SystemExit(3)"], 30)
        self.assertEqual((r.code, r.out.strip()), (3, "hi"))

    def test_timeout_kills_grandchildren(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"FAKE_COLAB_LOG": os.path.join(d, "c"), "FAKE_COLAB_HANG": "exec"}):
            t0 = time.time()
            r = proc.run([sys.executable, WRAPPER, "exec"], 2)  # wrapper -> fake CLI that sleeps 120 s
            self.assertTrue(r.timed_out)
            self.assertLess(time.time() - t0, 12)


if __name__ == "__main__":
    unittest.main()
