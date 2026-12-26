"""State machine tests for box_guard.sh with a fake curl and a fake nvidia-smi. No Colab needed.

The guard only runs on Colab's Linux VMs, so these tests need Linux (or WSL) with bash and GNU coreutils, find
and tar. Elsewhere (native Windows, macOS) they are skipped; on Windows run them under WSL.
"""
import concurrent.futures
import contextlib
import io
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest

from colab_autostop import cli

HERE = os.path.dirname(os.path.abspath(__file__))
GUARD = os.path.join(HERE, os.pardir, "colab_autostop", "box_guard.sh")
FAKES = os.path.join(HERE, "fakes")
BASH = shutil.which("bash") if sys.platform.startswith("linux") else None
if BASH:  # an sdist built on Windows has no executable bits, and then the real curl would run instead of the fake one
    for fake in ("curl", "nvidia-smi", "nolimit/timeout"):
        os.chmod(os.path.join(FAKES, fake), 0o755)


def sh_path(p):
    return os.path.abspath(p)


@unittest.skipIf(BASH is None, "needs Linux or WSL (the guard runs on Colab's Linux VMs)")
class GuardStates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="autostop-test-")
        self.root = os.path.join(self.tmp, "content")       # stands in for /content
        self.box = os.path.join(self.root, "autostop")      # guard dir, inside the watched tree on purpose
        self.store = os.path.join(self.tmp, "store")        # what the fake curl "uploaded"
        self.out = os.path.join(self.root, "out")
        for d in (self.root, self.box, self.store, self.out, os.path.join(self.root, ".config")):
            os.makedirs(d)
        with open(os.path.join(self.out, "metrics.json"), "w") as f:
            f.write('{"acc": 0.9}\n')
        for name in ("put_results.url", "put_status.url"):
            with open(os.path.join(self.box, name), "w") as f:
                f.write(f"https://bucket.example/jobs/x/{name.replace('put_', '').replace('.url', '')}"
                        f"{'.tgz' if 'results' in name else '.txt'}?X-Amz-Signature=abc\n")
        self.env = dict(os.environ)
        self.env.update({
            "PATH": self.fake_path(),
            "FAKE_STORE": sh_path(self.store),
            "TBE_RUNTIME_ADDR": "172.28.0.1:8080",
            "AUTOSTOP_DIR": sh_path(self.box),
            "AUTOSTOP_WATCH": sh_path(self.root),
            "AUTOSTOP_IGNORE": sh_path(os.path.join(self.root, ".config")),
            "AUTOSTOP_POLL_SEC": "1",
            "AUTOSTOP_IDLE_SEC": "3",
            "AUTOSTOP_CAP_SEC": "60",
            "AUTOSTOP_DONE_FILE": sh_path(os.path.join(self.box, "job.exit")),
            "AUTOSTOP_RESULTS": sh_path(self.out),
            "AUTOSTOP_UPLOAD_RETRIES": "2",
            "AUTOSTOP_RETRY_SLEEP_SEC": "0",
            "AUTOSTOP_FALLBACK_WAIT_SEC": "2",
            "AUTOSTOP_RELEASE_RETRY_SEC": "0",
            "AUTOSTOP_RELEASE_TRIES": "3",
            "AUTOSTOP_CPU_BUSY_PCT": "off",  # CPU tests opt in, with a fake /proc
            "AUTOSTOP_PROC_DIR": os.path.join(self.tmp, "proc"),
            "AUTOSTOP_JOB_PID_FILE": os.path.join(self.tmp, "job.pid"),
            "AUTOSTOP_CLK_TCK": "100",
            "FAKE_GPU": "0",
        })
        self.stop_writer = threading.Event()

    def fake_path(self):
        return FAKES + os.pathsep + os.environ.get("PATH", "")

    def tearDown(self):
        self.stop_writer.set()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers -------------------------------------------------------------
    def run_guard(self, timeout=60, **env):
        e = dict(self.env)
        for k, v in env.items():
            if v is None:
                e.pop(k, None)
            else:
                e[k] = v
        t0 = time.time()
        p = subprocess.run([BASH, sh_path(GUARD)], env=e, capture_output=True, text=True, timeout=timeout)
        self.elapsed = time.time() - t0
        self.code = p.returncode
        return p

    def run_to(self, state, **env):
        """Run the guard and check how it ends. A job that counts as alive gets a short cap."""
        p = self.run_guard(**{"AUTOSTOP_CAP_SEC": "7" if state == "CAP" else "30", **env})
        self.assertTrue(self.status().startswith(state), self.guard_log())
        return p

    def start_guard(self, *args, cwd=None, **env):
        p = subprocess.Popen([BASH, GUARD, *args], env={**self.env, **env}, cwd=cwd, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)

        def end():  # checks that hang can still be there after the guard
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)
            p.wait()
        self.addCleanup(end)
        return p

    def wait_for(self, text):
        deadline = time.time() + 30
        while text not in self.guard_log():
            self.assertLess(time.time(), deadline, self.guard_log())
            time.sleep(0.1)

    def at_once(self, scenario, *cases):
        """Run scenario(guard_test, *case) for all cases at the same time, each with folders of its own."""
        def run(case):
            g = type(self)()
            g.setUp()
            try:
                scenario(g, *case)
            finally:
                g.tearDown()
                g.doCleanups()
        with concurrent.futures.ThreadPoolExecutor(len(cases)) as pool:
            for result in [pool.submit(run, case) for case in cases]:
                result.result()

    def later(self, delay, fn):
        threading.Timer(delay, fn).start()

    def keep_writing(self, path, every=0.4):
        def loop():
            i = 0
            while not self.stop_writer.is_set():
                with open(path, "a") as f:
                    f.write(f"step {i}\n")
                i += 1
                time.sleep(every)
        threading.Thread(target=loop, daemon=True).start()

    @staticmethod
    def write(path, text, mode="w"):
        with open(path, mode) as f:
            f.write(text)

    def read(self, *parts):
        p = os.path.join(*parts)
        if not os.path.exists(p):
            return None
        with open(p) as f:
            return f.read()

    def status(self):
        return self.read(self.store, "status.txt")

    def released(self):
        r = self.read(self.store, "released")
        return r.splitlines() if r else []

    def archive_names(self):
        with open(os.path.join(self.store, "results.tgz"), "rb") as f:
            with tarfile.open(fileobj=io.BytesIO(f.read())) as t:
                return t.getnames()

    def guard_log(self):
        return self.read(self.box, "guard.log") or ""

    # states --------------------------------------------------------------
    def test_done_marker_ships_results_then_status_then_releases(self):
        self.keep_writing(os.path.join(self.root, "train.log"))  # job alive until it finishes
        def finish():
            self.stop_writer.set()
            with open(os.path.join(self.box, "job.exit"), "w") as f:
                f.write("0\n")
        self.later(2.5, finish)
        self.run_guard()
        self.assertEqual(self.code, 0, self.guard_log())
        self.assertRegex(self.status(), r"^DONE \S+Z done marker found, exit code 0")
        self.assertTrue(any(n.endswith("out/metrics.json") for n in self.archive_names()), self.archive_names())
        self.assertTrue(any(n == "guard.log" for n in self.archive_names()))
        self.assertEqual(self.released(), ["http://172.28.0.1:8080/unassign"])
        targets = [c.split()[-1].split("?")[0].rsplit("/", 1)[-1]
                   for c in self.read(self.store, "curl.calls").splitlines()]
        self.assertEqual(targets, ["results.tgz", "status.txt", "unassign"])

    def test_failed_job_exit_code_is_reported(self):
        self.later(1.5, lambda: self.write(os.path.join(self.box, "job.exit"), "137\n"))
        self.run_guard()
        self.assertRegex(self.status(), r"^DONE .*exit code 137")

    def test_done_regex_in_log(self):
        log = os.path.join(self.root, "job.log")
        self.write(log, "loading\n")
        self.later(1.5, lambda: self.write(log, "ALL DONE\n", "a"))
        self.run_guard(AUTOSTOP_DONE_FILE="", AUTOSTOP_DONE_LOG=sh_path(log), AUTOSTOP_DONE_REGEX="^ALL DONE$")
        self.assertTrue(self.status().startswith("DONE"), self.guard_log())

    def test_stuck_when_nothing_moves(self):
        self.run_guard()
        self.assertEqual(self.code, 0)
        self.assertTrue(self.status().startswith("STUCK"), self.status())
        self.assertLess(self.elapsed, 15)
        self.assertEqual(len(self.released()), 1)
        self.assertTrue(any(n.endswith("out/metrics.json") for n in self.archive_names()))
        log = self.guard_log()  # CPU signal off (the default here): the log says "off", not "0%" or "off%"
        self.assertIn("cpu busy off,", log)
        self.assertIn("cpu off, no progress", log)

    def test_a_file_dated_in_the_future_does_not_keep_a_dead_job_alive(self):
        ahead = os.path.join(self.out, "from_a_zip.txt")
        self.write(ahead, "x")
        os.utime(ahead, (time.time() + 86400,) * 2)
        self.run_guard()
        self.assertTrue(self.status().startswith("STUCK"), self.guard_log())

    def test_own_dir_and_ignored_paths_do_not_count_as_progress(self):
        # the guard writes its own log every poll (inside the watched tree), and Colab-like housekeeping
        # rewrites an ignored dir; neither may keep a dead job alive
        self.keep_writing(os.path.join(self.root, ".config", "gce"))
        self.keep_writing(os.path.join(self.box, "scratch.txt"))
        self.run_guard()
        self.assertTrue(self.status().startswith("STUCK"), self.guard_log())

    def test_writes_below_an_ignored_folder_count_only_when_watch_lists_it(self):
        def scenario(g, state, results, watch):
            run1 = os.path.join(g.root, "tb", "run1")
            os.makedirs(run1)
            os.symlink(run1, os.path.join(g.root, "latest"))
            g.keep_writing(os.path.join(run1, "events"))
            p = g.run_to(state, AUTOSTOP_RESULTS=f"{g.root}/{results}", AUTOSTOP_IGNORE=g.root + "/tb/",
                         AUTOSTOP_WATCH=f"{g.root} {g.root}/{watch}")
            note = f"writes to {g.root}/{results} do not count as progress"
            self.assertEqual([note in p.stderr, note in g.guard_log()], [state == "STUCK"] * 2)
        self.at_once(scenario, ("STUCK", "tb/run1", "out"), ("STUCK", "latest", "out"), ("CAP", "tb/run1", "tb/run1"))

    def test_everything_behind_a_symlinked_parent(self):
        def scenario(g, state, *writes):
            os.symlink(g.tmp, os.path.join(g.tmp, "alias"))
            content = g.tmp + "/alias/content"
            for path in ("autostop/scratch.txt", ".config/gce") + writes:
                g.keep_writing(os.path.join(g.root, path))
            g.run_to(state, AUTOSTOP_DIR=content + "/autostop", AUTOSTOP_WATCH=content + "/", AUTOSTOP_RESULTS=content,
                     AUTOSTOP_IGNORE=content + "/.config")
        self.at_once(scenario, ("STUCK",), ("CAP", "train.log"))

    def test_progress_keeps_it_alive_until_cap(self):
        self.keep_writing(os.path.join(self.out, "ckpt.log"))
        self.run_guard(AUTOSTOP_CAP_SEC="7")
        self.assertTrue(self.status().startswith("CAP"), self.guard_log())
        self.assertGreaterEqual(self.elapsed, 6)  # bash $SECONDS counts whole seconds
        self.assertNotIn("STUCK", self.guard_log())

    def test_busy_gpu_counts_as_progress(self):
        self.run_guard(AUTOSTOP_CAP_SEC="6", FAKE_GPU="0\\n37")  # two GPUs, the second busy
        self.assertTrue(self.status().startswith("CAP"), self.guard_log())

    def test_gpu_below_threshold_is_idle(self):
        self.run_guard(FAKE_GPU="3")
        self.assertTrue(self.status().startswith("STUCK"), self.guard_log())

    def test_upload_failure_waits_then_releases(self):
        self.write(os.path.join(self.store, "fail_uploads"), "")
        self.run_guard()
        self.assertIsNone(self.status())
        self.assertEqual(len(self.released()), 1)
        log = self.guard_log()
        self.assertIn("upload failed", log)
        self.assertIn("try 2 of 2", log)
        self.assertTrue(os.path.exists(os.path.join(self.box, "results.tgz")))  # kept for `colab download`
        self.assertIn("releasing VM (STUCK, upload failed)", log)

    def test_no_upload_urls_still_releases(self):
        for n in ("put_results.url", "put_status.url"):
            os.remove(os.path.join(self.box, n))
        self.run_guard()
        self.assertEqual(len(self.released()), 1)
        self.assertIn("no upload configured", self.guard_log())
        self.assertNotIn("-T", self.read(self.store, "curl.calls"))

    def test_release_failure_retries_and_exits_2(self):
        self.write(os.path.join(self.store, "fail_release"), "")
        self.run_guard()
        self.assertEqual(self.code, 2)
        self.assertEqual(len(self.released()), 3)
        self.assertIn("could not release", self.guard_log())

    def test_not_armed_outside_colab(self):
        self.run_guard(TBE_RUNTIME_ADDR=None)
        self.assertEqual(self.code, 1)
        self.assertIn("guard not armed", self.guard_log())
        self.assertEqual(self.released(), [])

    JOB_SID = 999999999  # no real process can have it

    def fake_cpu(self, job_pct, others_pct=0, every=0.25, with_pid_file=True, before=0.0):
        """Keep rewriting a fake /proc: the job's session (a leader and a child whose name has spaces and
        parentheses) uses self.cpu_level % of one core, a Colab-like service in another session uses others_pct."""
        self.cpu_level = job_pct
        proc = self.env["AUTOSTOP_PROC_DIR"]
        if with_pid_file:
            self.write(self.env["AUTOSTOP_JOB_PID_FILE"], f"{self.JOB_SID}\n")

        def stat(pid, comm, sid, ticks):
            os.makedirs(os.path.join(proc, str(pid)), exist_ok=True)
            fields = ["S", "1", str(sid), str(sid), "0", "-1", "0", "0", "0", "0", "0",
                      str(ticks // 2), str(ticks - ticks // 2), "0", "0", "20", "0", "1"]
            self.write(os.path.join(proc, str(pid), "stat"), f"{pid} ({comm}) " + " ".join(fields) + "\n")

        def loop():
            job, other = before, 0.0
            while not self.stop_writer.is_set():
                job += self.cpu_level * every       # CLK_TCK is 100, so % of one core = ticks per second
                other += others_pct * every
                stat(self.JOB_SID, "bash", self.JOB_SID, int(job / 2))
                stat(self.JOB_SID + 1, "python (worker) 1", self.JOB_SID, int(job - int(job / 2)))
                stat(100, "colab-fileshim", 1, int(other))
                time.sleep(every)
        threading.Thread(target=loop, daemon=True).start()
        time.sleep(0.3)

    def test_busy_job_cpu_counts_as_progress(self):
        self.fake_cpu(80)  # 80 % of one core, e.g. single-threaded tokenizing that writes nothing
        self.run_guard(AUTOSTOP_CPU_BUSY_PCT="30", AUTOSTOP_CAP_SEC="6")
        self.assertTrue(self.status().startswith("CAP"), self.guard_log())

    def test_cpu_is_measured_per_poll_not_since_start(self):
        # busy for 4 s, then the job dies: STUCK must follow about IDLE seconds later, not once a
        # since-start average has decayed below the threshold (that would take about 14 s here)
        self.fake_cpu(80)
        self.later(4, lambda: setattr(self, "cpu_level", 0))
        self.run_guard(AUTOSTOP_CPU_BUSY_PCT="30", AUTOSTOP_CAP_SEC="30")
        self.assertTrue(self.status().startswith("STUCK"), self.guard_log())
        self.assertLess(self.elapsed, 11, self.guard_log())

    def test_cpu_used_before_the_guard_saw_the_job_does_not_count(self):
        def scenario(g, pid_file_after, old_pid=None):  # the job ran for long and is stuck now
            g.fake_cpu(0, before=100000, with_pid_file=not pid_file_after)
            if old_pid:  # left by an earlier job
                g.write(g.env["AUTOSTOP_JOB_PID_FILE"], f"{old_pid}\n")
            g.later(pid_file_after, lambda: g.write(g.env["AUTOSTOP_JOB_PID_FILE"], f"{g.JOB_SID}\n"))
            g.run_guard(AUTOSTOP_CPU_BUSY_PCT="30", AUTOSTOP_IDLE_SEC="6", AUTOSTOP_CAP_SEC="30")
            self.assertTrue(g.status().startswith("STUCK"), g.guard_log())
            self.assertLess(g.elapsed, 6 + 3.5, g.guard_log())
        self.at_once(scenario, (0,), (4,), (4, 8181))

    def test_other_processes_cpu_does_not_count(self):
        # what broke the first live run: an idle Colab VM's own services use 17-29 % of a core with spikes
        self.fake_cpu(5, others_pct=90)
        self.run_guard(AUTOSTOP_CPU_BUSY_PCT="30")
        self.assertTrue(self.status().startswith("STUCK"), self.guard_log())

    @unittest.skipUnless(os.path.exists("/proc/self/stat"), "needs a real /proc")
    def test_real_proc_busy_job_and_its_sleeping_twin(self):
        import sys
        for code, expect in (("while True: pass", "CAP"), ("import time; time.sleep(60)", "STUCK")):
            job = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
            try:
                self.write(self.env["AUTOSTOP_JOB_PID_FILE"], f"{job.pid}\n")
                self.run_guard(AUTOSTOP_CPU_BUSY_PCT="30", AUTOSTOP_CAP_SEC="7", AUTOSTOP_PROC_DIR=None,
                               AUTOSTOP_CLK_TCK=None)
                self.assertTrue(self.status().startswith(expect), (code, self.guard_log()))
            finally:
                job.kill()
                job.wait()
            for n in ("status.txt", "released"):
                os.remove(os.path.join(self.store, n))

    def test_no_job_pid_means_no_cpu_signal(self):
        self.fake_cpu(80, with_pid_file=False)
        p = self.run_guard(AUTOSTOP_CPU_BUSY_PCT="30")
        self.assertTrue(self.status().startswith("STUCK"), self.guard_log())
        self.assertEqual(p.stderr, "")  # not an error on every poll

    def test_hung_nvidia_smi_does_not_freeze_the_guard(self):
        self.run_guard(FAKE_GPU_HANG="1", AUTOSTOP_PROBE_TIMEOUT_SEC="1", AUTOSTOP_CAP_SEC="8")
        self.assertIn(self.status().split()[0], ("STUCK", "CAP"), self.guard_log())
        self.assertLess(self.elapsed, 30)

    def test_upload_urls_are_never_packed(self):
        # packing the whole watched tree must still leave out the guard dir (URLs, the archive itself)
        self.write(os.path.join(self.box, "job.exit"), "0\n")
        self.run_guard(AUTOSTOP_RESULTS=self.root)
        names = self.archive_names()
        self.assertTrue(any(n.endswith("out/metrics.json") for n in names), names)
        self.assertTrue(any(n == "guard.log" for n in names), names)
        self.assertFalse(any(n.endswith(".url") or n.endswith("results.tgz") for n in names), names)

    def test_non_numeric_marker_is_not_an_exit_code(self):
        self.write(os.path.join(self.box, "job.exit"), "2026-11-10T08:00:00Z\n")
        self.run_guard()
        self.assertNotIn("exit code", self.status())

    # results that are not complete --------------------------------------
    def job_exits(self, code=0):
        self.write(os.path.join(self.box, "job.exit"), f"{code}\n")

    def test_missing_result_path_is_reported_and_vm_is_kept_for_a_while(self):
        self.job_exits()
        p = self.start_guard(AUTOSTOP_RESULTS=f"{self.out} {self.root}/ouput", AUTOSTOP_FALLBACK_WAIT_SEC="6")
        self.wait_for("results incomplete; keeping the VM")
        t0 = time.time()
        # a stray signal that kills the sleep does not end the wait
        while subprocess.run(["pkill", "-P", str(p.pid), "-x", "sleep"]).returncode:
            self.assertLess(time.time() - t0, 4, self.guard_log())
            time.sleep(0.1)
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertGreater(time.time() - t0, 4)
        lines = self.status().splitlines()
        self.assertRegex(lines[0], r"^DONE \S+Z done marker found, exit code 0$")
        self.assertEqual(lines[1], f"INCOMPLETE: missing results: {self.root}/ouput")
        self.assertRegex(lines[2], r"^VM kept until about \S+Z")
        self.assertEqual(len(self.released()), 1)

    def test_missing_result_path_of_a_failed_job_does_not_keep_the_vm(self):
        self.job_exits(1)
        self.run_guard(AUTOSTOP_RESULTS=self.root + "/ouput", AUTOSTOP_FALLBACK_WAIT_SEC="50")
        self.assertIn("INCOMPLETE: missing results", self.status())
        self.assertLess(self.elapsed, 25)
        self.assertEqual(len(self.released()), 1)

    def test_file_that_changes_while_it_is_packed_is_reported(self):
        ckpt = os.path.join(self.out, "ckpt.bin")
        with open(ckpt, "wb") as f:
            f.write(os.urandom(40_000_000))
        self.keep_writing(ckpt, every=0.01)
        self.job_exits()
        self.run_guard()
        self.assertRegex(self.status(), "INCOMPLETE: .*tar exit code 1, .*file changed as we read it")
        self.assertIn("releasing VM (DONE, results incomplete)", self.guard_log())
        self.assertTrue(any(n.endswith("ckpt.bin") for n in self.archive_names()))

    def test_results_in_the_guard_folder_are_refused_before_arming(self):
        os.symlink(self.box, os.path.join(self.root, "link"))
        os.symlink(self.out, os.path.join(self.box, "inside"))  # leads out, but tar would skip it by its name
        self.run_guard(AUTOSTOP_RESULTS=f"{self.out} {self.box}/inside")
        self.assertEqual(self.code, 1)
        self.assertIn("/inside] (in the guard's own folder)", self.guard_log())
        dead = os.path.join(self.tmp, "mount")  # one that hangs does not hide the next one
        self.run_with_hung_path("(none)", expect=1, PATH=self.hang_tool("readlink", dead),
                                AUTOSTOP_RESULTS=f"{dead} {self.root}/link/out")
        self.assertIn("/link/out] (in the guard's own folder)", self.guard_log())

    def test_upload_urls_are_not_packed_through_a_symlink(self):
        everything, late = os.path.join(self.tmp, "all"), os.path.join(self.root, "late")
        os.symlink(self.root, everything)

        def finish():
            os.symlink(self.box, late)  # it leads to the guard folder only after the guard has armed
            self.job_exits()
        self.later(1.5, finish)
        self.run_guard(AUTOSTOP_RESULTS=f"{everything} {late}")
        self.assertIn(f"INCOMPLETE: not packed: {late}", self.status())
        names = self.archive_names()
        self.assertTrue(any(n.endswith("out/metrics.json") for n in names), names)
        self.assertFalse(any(n.endswith(".url") or n.endswith("results.tgz") for n in names), names)

    def test_upload_urls_are_not_packed_through_a_link_to_the_root(self):
        link = os.path.join(self.tmp, "all")
        os.symlink("/", link)
        # only the arguments of tar are looked at: packing the whole disk would take too long
        path = self.hang_tool("tar", "(none)")
        self.write(os.path.join(self.tmp, "bin", "tar"),
                   f'#!/bin/bash\nprintf "%s\\n" "$@" >> "{self.tmp}/args"\necho x\n')
        self.job_exits()
        self.run_guard(AUTOSTOP_RESULTS=link, PATH=path)
        self.assertIn(f"--exclude={link}/.{self.box}", self.read(self.tmp, "args").splitlines())

    def test_full_disk_still_sends_everything(self):
        self.job_exits()
        for name in ("results.tgz", "status.txt"):  # every write to /dev/full fails with "no space left"
            os.symlink("/dev/full", os.path.join(self.box, name))
        self.run_guard()
        for name in ("results", "status"):  # they went to memory instead
            os.remove(f"/dev/shm/colab-autostop-{name}." + self.read(self.box, "guard.pid").strip())
        self.assertRegex(self.status(), r"^DONE .*exit code 0\n$")
        self.assertTrue(any(n.endswith("out/metrics.json") for n in self.archive_names()))
        self.assertEqual(len(self.released()), 1)

    def test_status_is_sent_when_only_the_results_upload_fails(self):
        self.write(os.path.join(self.store, "fail_results"), "")
        self.job_exits()
        self.run_guard()
        self.assertIn("INCOMPLETE: results not uploaded", self.status())
        self.assertIn("releasing VM (DONE, upload failed)", self.guard_log())

    def test_upload_goes_on_when_the_bucket_is_back(self):
        fail = os.path.join(self.store, "fail_results")
        self.write(fail, "")
        self.job_exits()
        self.start_guard(AUTOSTOP_FALLBACK_WAIT_SEC="40", AUTOSTOP_RETRY_SLEEP_SEC="0.2")
        self.wait_for("trying again")
        self.assertIn("INCOMPLETE: results not uploaded", self.status())
        os.remove(fail)
        self.wait_for("releasing VM (DONE, uploaded)")
        self.assertNotIn("INCOMPLETE", self.status())
        self.assertTrue(self.archive_names())

    def test_job_is_stopped_before_its_results_are_packed(self):
        job = subprocess.Popen([BASH, "-c", "timeout 99 bash -c 'while :; do head -c 9000000 /dev/urandom > ckpt; done'; :"],
                               cwd=self.out, start_new_session=True)
        self.addCleanup(job.wait)
        self.addCleanup(subprocess.run, ["pkill", "-KILL", "-s", str(job.pid)])  # `timeout` has a group of its own
        self.write(self.env["AUTOSTOP_JOB_PID_FILE"], f"{job.pid}\n")
        self.run_to("CAP", AUTOSTOP_PROC_DIR="/proc", AUTOSTOP_JOB_IS_NEW="1")
        self.assertNotIn("INCOMPLETE", self.status())

    def test_wait_for_a_manual_download_starts_after_the_first_upload(self):
        self.job_exits()
        self.write(os.path.join(self.store, "fail_uploads"), "")
        self.start_guard(AUTOSTOP_FALLBACK_WAIT_SEC="5", AUTOSTOP_RETRY_SLEEP_SEC="4")  # 8 s for the first round
        self.wait_for("keeping the VM for 5 s more")
        self.wait_for("releasing VM (DONE, upload failed)")

    def test_guard_is_not_paused_with_a_job_in_its_own_session(self):
        p = self.start_guard(AUTOSTOP_PROC_DIR="/proc")
        self.write(self.env["AUTOSTOP_JOB_PID_FILE"], f"{p.pid}\n")
        self.job_exits()
        self.wait_for("releasing VM (DONE, uploaded)")

    def test_symlinked_results_and_names_with_dots_are_packed_with_their_contents(self):
        disk, odd = os.path.join(self.tmp, "disk"), os.path.join(self.root, "..x.", ".hidden...")
        ck, one = os.path.join(self.root, "ck"), os.path.join(self.root, "one")
        for folder, name in ((disk, "ckpt.pt"), (disk, "one.txt"), (odd, "f")):
            os.makedirs(folder, exist_ok=True)
            self.write(os.path.join(folder, name), "x")
        os.symlink(disk, ck)
        os.symlink(disk + "/one.txt", one)
        self.job_exits()
        self.run_guard(AUTOSTOP_RESULTS=f"{ck} {one} {odd}/")
        names = self.archive_names()
        for path in (ck + "/ckpt.pt", disk + "/one.txt", odd + "/f"):
            self.assertIn(path.lstrip("/"), names)
        self.assertNotIn("INCOMPLETE", self.status())

    # progress that is easy to miss --------------------------------------
    def test_files_written_with_an_old_mtime_count_as_progress(self):
        def copy():  # like cp -p, rsync -a or tar: each file gets its old date right away
            for i in range(10 ** 6):
                if self.stop_writer.wait(0.4):
                    return
                p = os.path.join(self.root, f"copy{i}")
                self.write(p, "x")
                os.utime(p, (1577836800, 1577836800))
        threading.Thread(target=copy, daemon=True).start()
        self.run_to("CAP")

    def test_writes_behind_a_symlinked_result_or_watch_folder_count(self):
        def scenario(g, name):
            disk, link = os.path.join(g.tmp, "disk"), os.path.join(g.root, "ck")
            os.makedirs(disk)
            os.symlink(disk, link)
            g.keep_writing(os.path.join(disk, "log"))
            g.run_to("CAP", **{name: link})
        self.at_once(scenario, ("AUTOSTOP_RESULTS",), ("AUTOSTOP_WATCH",))

    # the guard itself ---------------------------------------------------
    def test_unusable_settings_are_refused_before_arming(self):
        bad = {"FALLBACK_WAIT_SEC": "600.0", "IDLE_SEC": "0", "CAP_SEC": "1h", "POLL_SEC": "0", "CPU_BUSY_PCT": "30%",
               "DONE_FILE": self.root + "/done*", "DONE_LOG": "train.log", "DONE_REGEX": "[", "WATCH": self.root + "//out",
               "IGNORE": self.root + "/x/../.config", "RESULTS": self.out + " out", "JOB_PID_FILE": "job.pid",
               "PROBE_TIMEOUT_SEC": "0", "PUT_STATUS_URL_FILE": "put_status.url", "DIR": self.root + "/box[1]"}
        p = self.run_guard(**{"AUTOSTOP_" + name: value for name, value in bad.items()})
        self.assertEqual(self.code, 1)
        for name, value in bad.items():
            self.assertIn(f" {name}=[{value}]", p.stderr)
        self.assertNotIn("armed: idle", self.guard_log())
        p = self.run_guard(AUTOSTOP_DIR="autostop")
        self.assertEqual(self.code, 1)
        self.assertIn("AUTOSTOP_DIR=[autostop] is not an absolute path", p.stderr)
        os.symlink(self.root + "/box[1]", self.root + "/plain")  # exclusions are patterns, also for the real path
        p = self.run_guard(AUTOSTOP_DIR=self.root + "/plain", AUTOSTOP_WATCH=self.root + "/.")
        self.assertIn(f"DIR=[{self.root}/box[1]] WATCH=[{self.root}/.]", p.stderr)

    def test_minutes_and_fractional_polls_are_accepted(self):
        self.job_exits()
        self.run_guard(AUTOSTOP_IDLE_SEC=None, AUTOSTOP_IDLE_MIN="08", AUTOSTOP_CAP_SEC=None, AUTOSTOP_CAP_MIN="90",
                       AUTOSTOP_POLL_SEC="0.5")
        self.assertIn("armed: idle 480s, cap 5400s, poll 0.5s", self.guard_log())
        self.assertTrue(self.status().startswith("DONE"))

    def test_guard_does_not_stay_in_the_folder_it_was_started_in(self):
        """That folder can be on a mounted Drive, and when the mount hangs, so does every command started there."""
        self.write(os.path.join(self.tmp, "settings"), "AUTOSTOP_CAP_SEC=50\n")
        p = self.start_guard("settings", cwd=self.tmp)
        self.wait_for("armed: idle 3s, cap 50s")
        self.assertEqual(os.readlink(f"/proc/{p.pid}/cwd"), "/")

    def test_signals_do_not_end_the_guard(self):
        self.keep_writing(os.path.join(self.root, "train.log"))
        p = self.start_guard()
        self.wait_for("armed: idle")
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            p.send_signal(sig)
            self.wait_for(f"got {sig.name}; still guarding")
        self.assertEqual(self.released(), [])  # a stray signal must not end a healthy job either
        self.job_exits()
        self.assertEqual(p.wait(timeout=30), 0)
        self.assertTrue(self.status().startswith("DONE"), self.guard_log())

    # paths on a mount that has stopped answering --------------------------
    def run_with_hung_path(self, path, *args, expect=0, **env):
        """Run the guard with a shell whose file tests on `path` never return, and a short limit for each check."""
        hang = os.path.join(self.tmp, "hang.sh")
        self.write(hang, 'function [ { case $1$2 in -[defL]"$HUNG" | -[defL] | !-[defL]) '
                         '[[ " $* " == *" $HUNG "* ]] && sleep 600 ;; esac; builtin [ "$@"; }\n')
        p = self.start_guard(*args, **{"BASH_ENV": hang, "HUNG": path, "AUTOSTOP_PROBE_TIMEOUT_SEC": "1", **env})
        try:
            self.assertEqual(p.wait(timeout=90), expect, self.guard_log())
        except subprocess.TimeoutExpired:
            self.fail("the guard hangs: " + self.guard_log())
        self.assertEqual(len(self.released()), 1 - expect)

    def hang_tool(self, tool, path, while_exists="/"):
        """A PATH on which `tool` never returns when its arguments contain `path`, as long as that file exists."""
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        self.write(os.path.join(bin_dir, tool), f'#!/bin/bash\n[[ "$*" == *"{path}"* && -e "{while_exists}" ]] && '
                                                f'sleep 600\nexec {shutil.which(tool)} "$@"\n')
        os.chmod(os.path.join(bin_dir, tool), 0o755)
        return os.pathsep.join([bin_dir, os.path.join(FAKES, "nolimit"), self.env["PATH"]])

    def test_nothing_that_hangs_freezes_the_guard(self):
        def every_check(g):  # and the job is dead
            dead, gone, link = (os.path.join(g.tmp, n) for n in ("mount", "gone", "link"))
            os.symlink(g.root + "/.config", link)
            g.keep_writing(g.root + "/.config/gce")  # ignored, also when the ignored path before it hangs
            for fifo in (g.env["AUTOSTOP_JOB_PID_FILE"], g.root + "/events"):
                os.mkfifo(fifo)  # nobody writes to it, so opening it blocks
            g.hang_tool("readlink", gone)
            g.run_with_hung_path(f"{dead}/DONE", PATH=g.hang_tool("find", dead), AUTOSTOP_IDLE_SEC="5",
                                 AUTOSTOP_WATCH=f"{dead}/a {gone}/a {g.root}",
                                 AUTOSTOP_RESULTS=f"{dead}/b {gone}/b {g.out}",
                                 AUTOSTOP_DONE_FILE=f"{dead}/DONE", AUTOSTOP_DONE_LOG=g.root + "/events",
                                 AUTOSTOP_DONE_REGEX="END", AUTOSTOP_IGNORE=f"{gone} {link}",
                                 AUTOSTOP_PUT_RESULTS_URL_FILE=f"{dead}/DONE", AUTOSTOP_CPU_BUSY_PCT="30",
                                 FAKE_GPU_HANG="1")
            self.assertTrue(g.status().startswith("STUCK"), g.guard_log())
            self.assertIn("INCOMPLETE: results not uploaded", g.status())

        def settings_file(g):
            os.mkfifo(g.tmp + "/settings")
            g.run_with_hung_path("(none)", g.tmp + "/settings", expect=1)

        def tar(g):
            g.job_exits()
            g.run_with_hung_path("(none)", PATH=g.hang_tool("tar", g.out), AUTOSTOP_PACK_TIMEOUT_SEC="1")
            self.assertRegex(g.status(), "INCOMPLETE: .*tar did not end")
            self.assertEqual(g.archive_names(), ["guard.log"])
        self.at_once(lambda g, scenario: scenario(g), (every_check,), (settings_file,), (tar,))

    def test_waiting_for_a_hung_path_is_not_idle_time_and_hides_no_progress(self):
        # a heartbeat every 3 s is well within the 5 s, but one round of checks takes longer than that
        def scenario(g, watch, results):
            alive, dead = os.path.join(g.tmp, "alive"), os.path.join(g.tmp, "mount")
            g.keep_writing(alive, every=3)
            g.run_with_hung_path("(none)", PATH=g.hang_tool("find", dead), AUTOSTOP_PROBE_TIMEOUT_SEC="3",
                                 AUTOSTOP_WATCH=watch.format(alive=alive, dead=dead), AUTOSTOP_IDLE_SEC="5",
                                 AUTOSTOP_RESULTS=results.format(alive=alive, dead=dead), AUTOSTOP_CAP_SEC="12")
            self.assertTrue(g.status().startswith("CAP"), g.guard_log())
        self.at_once(scenario, ("{alive} {dead}/a", "{dead}/b"), ("{dead}/a", "{dead}/b {alive}"))

    def test_cpu_use_during_a_slow_check_is_not_lost(self):
        # this job writes nothing, so only its CPU use shows that it is alive
        def scenario(g, slow_pid_file):
            pid_file, hung = g.env["AUTOSTOP_JOB_PID_FILE"], os.path.join(g.tmp, "mount", "DONE")
            g.fake_cpu(80, with_pid_file=False)
            g.later(1.5, lambda: g.write(pid_file, f"{g.JOB_SID}\n"))  # the launcher starts the job after the guard

            def block():
                os.rename(pid_file, pid_file + ".real")
                os.mkfifo(pid_file)
            if slow_pid_file:
                g.later(2.5, block)
                g.later(4.5, lambda: os.replace(pid_file + ".real", pid_file))
            else:  # the first round already takes longer than the 4 s
                g.env["AUTOSTOP_DONE_FILE"] = hung
            g.run_with_hung_path(hung, AUTOSTOP_CPU_BUSY_PCT="30", AUTOSTOP_IDLE_SEC="4", AUTOSTOP_CAP_SEC="13",
                                 AUTOSTOP_JOB_IS_NEW="1",
                                 AUTOSTOP_PROBE_TIMEOUT_SEC="4")
            self.assertTrue(g.status().startswith("CAP"), g.guard_log())
        self.at_once(scenario, (False,), (True,))

    def test_ignored_result_path_is_not_even_looked_up(self):
        drive = os.path.join(self.root, "drive")
        t0 = time.time()
        # it hangs only while the guard looks for changed files
        self.run_with_hung_path("(none)", PATH=self.hang_tool("readlink", drive + "/out", self.box + "/.stamp.next"),
                                AUTOSTOP_IGNORE=drive, AUTOSTOP_RESULTS=drive + "/out", AUTOSTOP_CAP_SEC="3",
                                AUTOSTOP_PROBE_TIMEOUT_SEC="60")
        self.assertLess(time.time() - t0, 40, self.guard_log())

    def test_hung_paths_do_not_hide_the_exit_code_or_the_other_results(self):
        hung, half = os.path.join(self.tmp, "mount", "x"), os.path.join(self.tmp, "half")
        os.makedirs(half)  # this one answers at first, and hangs when its real path is looked up for the packing
        self.later(1.5, lambda: self.job_exits(7))
        self.run_with_hung_path(hung, PATH=self.hang_tool("readlink", half, self.box + "/job.exit"),
                                AUTOSTOP_DONE_FILE=f"{hung} {self.box}/job.exit",
                                AUTOSTOP_RESULTS=f"{hung} {half} {self.out}")
        self.assertRegex(self.status(), "^DONE .*exit code 7")
        for path in (hung, half):
            self.assertIn(f"INCOMPLETE: not packed: {path} did not answer", self.status())
        self.assertIn("VM kept until about", self.status())
        self.assertTrue(any(n.endswith("out/metrics.json") for n in self.archive_names()))

    def test_cap_comes_before_a_long_poll_or_another_round_of_checks(self):
        t0 = time.time()
        self.run_with_hung_path("(none)", PATH=self.hang_tool("find", self.root), AUTOSTOP_PROBE_TIMEOUT_SEC="60",
                                AUTOSTOP_POLL_SEC="60", AUTOSTOP_IDLE_SEC="90", AUTOSTOP_CAP_SEC="3")
        self.assertTrue(self.status().startswith("CAP"), self.guard_log())
        self.assertLess(time.time() - t0, 40)

    def test_env_file_argument(self):
        envfile = os.path.join(self.tmp, "autostop.env")
        with open(envfile, "w", newline="\n") as f:
            f.write("AUTOSTOP_IDLE_SEC=2\nAUTOSTOP_DONE_FILE=''\n")
        p = subprocess.run([BASH, sh_path(GUARD), sh_path(envfile)], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0)
        self.assertIn("idle 2s", self.guard_log())
        self.assertTrue(self.status().startswith("STUCK"))


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(BASH is None, "needs Linux or WSL (the guard runs on Colab's Linux VMs)")
class BoxSideEndToEnd(unittest.TestCase):
    """Runs the launcher's real box-side files (starter, run_job.sh, env file, guard) in a temp dir as /content."""

    def test_exit_code_survives_a_full_disk(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "job_cmd.sh"), "w") as f:
                f.write("exit 7\n")
            os.symlink("/dev/full", os.path.join(d, "job.exit.tmp"))  # writing it fails with "no space left"
            script = cli.RUN_JOB.format(cwd=d, d=d, log=os.path.join(d, "log"), spare=os.path.join(d, "spare"))
            subprocess.run([BASH, "-c", script], stderr=subprocess.DEVNULL, timeout=30)
            self.assertFalse(os.path.exists(os.path.join(d, "job.exit")))
            with open(os.path.join(d, "spare")) as f:
                self.assertEqual(f.read(), "7\n")

    def test_starter_guard_and_job_reach_done(self):
        import argparse
        import sys

        from colab_autostop.sign import Storage

        tmp = tempfile.mkdtemp(prefix="autostop-box-")
        self.addCleanup(shutil.rmtree, tmp, True)
        content, store = os.path.join(tmp, "content"), os.path.join(tmp, "store")
        os.makedirs(os.path.join(content, "out"))
        os.makedirs(store)
        box = os.path.join(content, "autostop")
        a = argparse.Namespace(
            box_dir=box, job_log=os.path.join(content, "logs", "new", "job.log"), no_exit_done=False, done_file=[],
            results=[os.path.join(content, "out")], cap_min=5, url_grace_hours=1, watch=[content], ignore=[],
            idle_min=2, poll_sec=1, gpu_busy_pct=5, cpu_busy_pct="30", done_log=None, done_regex=None, fallback_wait_min=0,
            cwd=content, job="echo training; sleep 2; echo 0.91 > out/acc.txt; echo finished")
        st = Storage("r2", "bkt", "AKID", "secret", account_id="acct")
        stage = os.path.join(content, "autostop-staging-")
        with tempfile.TemporaryDirectory() as t:
            files = cli.build_box_files(a, "jobs/e2e/20260101T000000Z", st, t)
            for name, path in files.items():
                shutil.copy(path, stage + name)
            starter = cli.BOX_STARTER.format(box_dir=box, stage=stage, names=sorted(files), cwd=content,
                                             armed_mark=cli.ARMED_MARK)
        env = dict(os.environ, PATH=FAKES + os.pathsep + os.environ["PATH"], FAKE_STORE=store,
                   TBE_RUNTIME_ADDR="10.0.0.1:9", FAKE_GPU="0")
        p = subprocess.run([sys.executable, "-c", starter], env=env, capture_output=True, text=True, timeout=60)
        self.assertIn(cli.ARMED_MARK, p.stdout, p.stdout + p.stderr)
        released = os.path.join(store, "released")
        for _ in range(60):
            if os.path.exists(released):
                break
            time.sleep(0.5)
        with open(os.path.join(box, "guard.log")) as f:
            log = f.read()
        self.assertTrue(os.path.exists(released), log)
        with open(os.path.join(box, "job.pid")) as f:
            self.assertTrue(f.read().strip().isdigit())
        with open(os.path.join(store, "status.txt")) as f:
            self.assertRegex(f.read(), r"^DONE .*exit code 0")
        cli.check_archive(os.path.join(store, "results.tgz"))  # what `fetch` asks of a real archive
        with tarfile.open(os.path.join(store, "results.tgz")) as t:
            names = t.getnames()
            self.assertTrue(any(n.endswith("out/acc.txt") for n in names), names)
            job_log = [n for n in names if n.endswith("job.log")][0]
            self.assertIn("finished", t.extractfile(job_log).read().decode())
