"""colab-autostop: run unattended jobs on Colab VMs that ship their results and release themselves.

  colab-autostop launch  --session NAME --job "bash train.sh" [--gpu G4] [--upload local=remote ...] ...
  colab-autostop fetch   --session NAME [--dest DIR] [--wait]
  colab-autostop presign put|get KEY [--expires SECONDS]

Storage settings come from AUTOSTOP_* environment variables (see README). Any of them can instead be given as
NAME_FILE pointing to a file that holds the value, so keys can stay in files and out of shell history.
"""
import argparse
import contextlib
import datetime
import errno
import gzip
import http.client
import io
import json
import os
import queue
import re
import shlex
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zlib

from . import __version__, proc
from .sign import MAX_EXPIRES, PROVIDERS, Storage, storage_from

GUARD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "box_guard.sh")
STATE_DIR = os.path.expanduser(os.environ.get("AUTOSTOP_STATE_DIR", "~/.colab-autostop/runs"))
COLAB_IGNORE = "/content/.config /content/drive /content/sample_data"
ARMED_MARK = "AUTOSTOP ARMED"
STOP_WAITS = (0, 15, 30, 60, 120, 240)  # seconds before each try to stop a VM after a failed launch

# All that `colab sessions` (0.8.1) prints when it works: a row for each VM or that there is none, and around that a few
# lines about updates, old sessions and the keyring. The name in a row is "?" when this CLI does not know the VM: a
# notebook opened in the browser, or a `colab new` that was killed before the CLI saved the name. A notice is free text
# from Google, but one that holds a part of a row could hide a VM.
ROW = re.compile(r"\[([^\[\]]+)\] (\S+)( \| Hardware: \S+ \| Shape: \S+ \| Variant: (?:DEFAULT|GPU|TPU)"
                 r"(?: \| \w+: [^|\[\]]+)*)")  # a newer CLI may add columns
NO_VM = "[colab] No active sessions found on server."
OTHER_LINES = re.compile(
    r"\[colab\] (?:Pruned \d+ stale local session\(s\)\.|"
    r"Notice: (?!.*(?:(?<!\[colab)\] \S|\| (?:Hardware|Shape|Variant): )).*|"
    r"A new version of Colab CLI is available: [^|]*|You can run 'colab update --install' to upgrade in place\.|"
    r"Run '[^|]*' to update\.|To silence this check, set [^|]*)|"
    r"Warning: (?:Could not (?:read|save) the OAuth token |Keyring )[^|]*")

# Runs on the VM through `colab exec`. Moves the staged files into place, starts the guard detached and waits
# until it reports armed, and only then starts the job, also detached. The exec itself returns in seconds.
BOX_STARTER = r'''
import os, shutil, subprocess, time
D, STAGE, NAMES, CWD = {box_dir!r}, {stage!r}, {names!r}, {cwd!r}
os.makedirs(D, exist_ok=True)
for n in NAMES:
    shutil.move(STAGE + n, os.path.join(D, n))
def spawn(args, out):
    return subprocess.Popen(args, cwd=CWD, stdin=subprocess.DEVNULL, stdout=open(out, "ab"),
                            stderr=subprocess.STDOUT, start_new_session=True)
guard = spawn(["bash", D + "/box_guard.sh", D + "/autostop.env"], D + "/guard.out")
log, armed = D + "/guard.log", False
for _ in range(60):
    time.sleep(0.5)
    text = open(log).read() if os.path.exists(log) else ""
    if "armed:" in text and "not armed" not in text:
        armed = True
        break
    if guard.poll() is not None:
        break
if armed:
    job = spawn(["bash", D + "/run_job.sh"], D + "/run_job.out")
    with open(D + "/job.pid", "w") as f:  # the job leads its own session; the guard sums that session's CPU
        f.write(str(job.pid))
    print("{armed_mark} guard pid", guard.pid, "job pid", job.pid)
else:
    print("AUTOSTOP NOT ARMED; job not started. guard.log:")
    print(open(log).read() if os.path.exists(log) else "(no guard.log)")
'''

RUN_JOB = """#!/usr/bin/env bash
# written by colab-autostop launch: run the job, then leave its exit code as the done marker
cd {cwd}
export PYTHONUNBUFFERED=1  # Python output reaches the log (and counts as progress) as it is printed
mkdir -p "$(dirname {log})"
bash {d}/job_cmd.sh > {log} 2>&1
code=$?
echo $code > {d}/job.exit.tmp && mv -f {d}/job.exit.tmp {d}/job.exit || echo $code > {spare}  # disk full
"""


def show(text):
    """print() that never raises: a closed output pipe must not get in the way of stopping a VM."""
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        show(text.encode("ascii", "backslashreplace").decode())
    except (OSError, ValueError):
        sys.stdout = open(os.devnull, "w")


def log(msg):
    show(f"[{datetime.datetime.now():%H:%M:%S}] {msg}")


def split_cmd(s):
    """Split a command string; on Windows keep backslashes and drop surrounding quotes."""
    if os.name == "nt":
        return [t[1:-1] if len(t) > 1 and t[0] == t[-1] and t[0] in "\"'" else t for t in shlex.split(s, posix=False)]
    return shlex.split(s)


class Colab:
    """The official colab CLI, every call with a hard time limit."""

    def __init__(self, cmd, timeout):
        self.cmd = cmd
        self.base = split_cmd(cmd)
        self.timeout = timeout
        self.vms = {}  # the last list that could be read, {endpoint: (name, rest of the line)}
        self.seen = {}  # the same from lists after it that could not be read as a whole; good enough for a warning
        self.why = ""  # why the last list could not be read

    def __call__(self, *args, timeout=None):
        try:
            r = proc.run(self.base + list(args), timeout or self.timeout)
        except OSError as e:  # like any other failure: a CLI that vanishes must not keep abort() from its warning
            return proc.Result(127, f"cannot run the colab CLI ({self.cmd}): {e.strerror or e}")
        r.out = re.sub(r"(token=)[^&\s'\"]+", r"\1...", r.out)  # some errors quote a URL with the VM's token
        if r.timed_out:
            log(f"colab {args[0]} hit its {timeout or self.timeout:g} s limit and was killed")
        return r

    def refresh(self):
        """Read `colab sessions` into self.vms. False when it failed or printed any line that is not known: such a line
        can be what is left of a VM's row, and then the list does not prove that the VM is gone."""
        r = self("sessions")
        lines = [x.strip() for x in re.split(r"[\r\n]", r.out) if x.strip()]
        vms = {m[2]: (m[1], m[3]) for m in map(ROW.fullmatch, lines) if m}
        odd = [x for x in lines if not (ROW.fullmatch(x) or x == NO_VM or OTHER_LINES.fullmatch(x))]
        if not r.ok:
            self.why = f"it failed: {r.out.strip()}"
        elif odd:
            self.why = f"it printed a line that is neither a session nor a known message of the CLI: {odd[0]!r}"
        elif bool(vms) == (NO_VM in lines):
            self.why = "it must show either sessions or that there are none"
        else:
            self.vms, self.seen, self.why = vms, {}, ""
            return True
        self.seen.update(vms)
        return False


def storage_args(ap):
    g = ap.add_argument_group("storage (defaults from AUTOSTOP_* environment variables)")
    g.add_argument("--provider", choices=PROVIDERS, help="default: $AUTOSTOP_PROVIDER or r2")
    g.add_argument("--bucket")
    g.add_argument("--account-id", help="R2 account id")
    g.add_argument("--region", help="S3 region (default us-east-1)")
    g.add_argument("--endpoint", help="custom S3-compatible endpoint, e.g. https://minio.local:9000 (may have a path)")
    g.add_argument("--path-style", action="store_true", help="S3: put the bucket in the path")


def storage_of(a, record=None):
    rec = record or {}
    return storage_from(provider=a.provider or rec.get("provider"), bucket=a.bucket or rec.get("bucket"),
                        account_id=a.account_id or rec.get("account_id"), region=a.region or rec.get("region"),
                        endpoint=a.endpoint or rec.get("endpoint"),
                        path_style=a.path_style or rec.get("path_style"))


# ---------------------------------------------------------------- launch

def build_box_files(a, key_prefix, storage, tmp):
    """Write the files the VM needs into tmp; return {name: local path}."""
    d = a.box_dir.rstrip("/")
    job_log = a.job_log
    spare = f"/dev/shm/{d.strip('/').replace('/', '-')}-job.exit"  # in memory, for when the disk is full
    done = [f"{d}/job.exit", spare] if not a.no_exit_done else []
    done += a.done_file
    results = a.results + [job_log]
    expires = min(MAX_EXPIRES, int(a.cap_min * 60 + a.url_grace_hours * 3600))
    logs = [job_log] + ([a.done_log] if a.done_log else [])
    env = {
        "AUTOSTOP_DIR": d,
        "AUTOSTOP_WATCH": " ".join(logs + a.watch),  # output counts as progress whatever --watch says
        "AUTOSTOP_IGNORE": " ".join([COLAB_IGNORE] + a.ignore),  # Colab's own writes never count
        "AUTOSTOP_IDLE_SEC": str(int(a.idle_min * 60)),
        "AUTOSTOP_CAP_SEC": str(int(a.cap_min * 60)),
        "AUTOSTOP_POLL_SEC": str(a.poll_sec),
        "AUTOSTOP_GPU_BUSY_PCT": str(a.gpu_busy_pct),
        "AUTOSTOP_CPU_BUSY_PCT": str(a.cpu_busy_pct),
        "AUTOSTOP_JOB_IS_NEW": "1",
        "AUTOSTOP_DONE_FILE": " ".join(done),
        "AUTOSTOP_DONE_LOG": a.done_log or (job_log if a.done_regex else ""),
        "AUTOSTOP_DONE_REGEX": a.done_regex or "",
        "AUTOSTOP_RESULTS": " ".join(results),
        "AUTOSTOP_FALLBACK_WAIT_SEC": str(int(a.fallback_wait_min * 60)),
    }
    files = {}

    def put(name, text):
        path = os.path.join(tmp, name)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        files[name] = path

    put("autostop.env", "".join(f"{k}={shlex.quote(v)}\n" for k, v in env.items()))
    put("job_cmd.sh", a.job.replace("\r\n", "\n").rstrip("\n") + "\n")
    put("run_job.sh", RUN_JOB.format(cwd=shlex.quote(a.cwd), d=shlex.quote(d), log=shlex.quote(job_log),
                                      spare=shlex.quote(spare)))
    put("put_results.url", storage.presign("PUT", f"{key_prefix}/results.tgz", expires))
    put("put_status.url", storage.presign("PUT", f"{key_prefix}/status.txt", expires))
    files["box_guard.sh"] = GUARD
    return files


def below(path, folder):
    """True for the folder itself and everything in it, as far as the text of the paths tells."""
    return (path.rstrip("/") + "/").startswith(folder.rstrip("/") + "/")


def check_vm_paths(a):
    """Paths on the VM must be absolute POSIX paths. Git Bash rewrites /content/x into C:/Program Files/Git/...
    when it starts a Windows program, which would silently pack and watch the wrong places."""
    paths = [("--cwd", a.cwd), ("--job-log", a.job_log), ("--box-dir", a.box_dir)]
    paths += [(n, p) for n, ps in (("--results", a.results), ("--watch", a.watch), ("--ignore", a.ignore),
                                   ("--done-file", a.done_file)) for p in ps]
    paths += [("--done-log", a.done_log)] if a.done_log else []
    paths += [("--upload", s.split("=", 1)[1]) for s in a.upload if "=" in s]
    for name, p in paths:
        if not p.startswith("/") or "\\" in p or ":" in p or re.search(r"\s", p):
            hint = (" (Git Bash rewrites /paths for Windows programs; run with MSYS_NO_PATHCONV=1)"
                    if ":" in p or "\\" in p else "")
            sys.exit(f"{name} {p!r}: paths on the VM must be absolute POSIX paths without spaces{hint}")
        if name in ("--cwd", "--upload"):
            continue
        if re.search(r"[*?\[]", p):
            sys.exit(f"{name} {p!r}: wildcards (* ? [) are not supported; name the file or the folder it is in")
        if re.search(r"//|/\.\.?(/|$)", p):  # the guard and tar compare paths as text
            sys.exit(f'{name} {p!r}: write the path without "//", "/./" and "/../"')
        if name in ("--results", "--job-log") and below(p, a.box_dir):
            sys.exit(f"{name} {p!r} is in the guard's own folder ({a.box_dir}), which is never sent back")


def uncounted_results(a):
    """[(result path, ignored folder)] for the --results paths whose writes the guard does not count as progress."""
    found = []
    for p in a.results:
        holders = [i for i in COLAB_IGNORE.split() + a.ignore if below(p, i)]
        # a --watch path inside the ignored folder does count
        if holders and not any(below(p, w) and not any(below(i, w) for i in holders) for w in a.watch):
            found.append((p, holders[0]))
    return found


def check_numbers(a):
    """Refuse limits that cannot work before anything is rented."""
    for name in ("cap_min", "poll_sec", "new_timeout", "upload_timeout", "cli_timeout"):
        if not 0 < getattr(a, name) < float("inf"):
            sys.exit(f"--{name.replace('_', '-')} must be more than 0")
    if not a.poll_sec < a.idle_min * 60 < float("inf"):
        sys.exit("--idle-min must be longer than --poll-sec, or the first check would already say STUCK")
    if a.cap_min * 60 < 1:
        sys.exit("--cap-min must be at least one second")
    if not 0 <= a.fallback_wait_min < float("inf"):
        sys.exit("--fallback-wait-min must be 0 or more")
    if not 1 <= a.url_grace_hours < float("inf"):
        sys.exit("--url-grace-hours must be at least 1: a run that ends at the cap still has to upload")
    if a.gpu_busy_pct < 0:
        sys.exit("--gpu-busy-pct must be 0 or more")
    if a.cpu_busy_pct != "off" and not re.fullmatch("[0-9]+", a.cpu_busy_pct):
        sys.exit("--cpu-busy-pct must be a whole number or off")
    if a.cap_min * 60 + 3600 > MAX_EXPIRES:
        sys.exit("--cap-min is too long: the upload URLs (max 7 days) would expire before the cap")


def check_storage(storage, key):
    """Write and read back a small object, so that wrong keys or a wrong bucket show up before a VM is rented."""
    body, step = b"written by colab-autostop launch to test the storage settings\n", "PUT"
    try:
        req = urllib.request.Request(storage.presign("PUT", key, 900), data=body, method="PUT",
                                     headers={"Content-Type": "text/plain"})
        urllib.request.urlopen(req, timeout=60).close()
        step = "GET"
        with urllib.request.urlopen(storage.presign("GET", key, 900), timeout=60) as r:
            if r.read() == body:
                return
        why = "the object that came back is not the one that was written"
    except (OSError, http.client.HTTPException) as e:
        why = str(e)
    sys.exit(f"storage check failed, nothing was rented: {step} {key} in bucket {storage.bucket}: {why}\n"
             "Check the keys, the bucket name and the account id or endpoint (--skip-storage-check skips this).")


def cmd_launch(a):
    if not os.path.exists(GUARD):
        sys.exit(f"box_guard.sh missing next to {__file__}")
    check_vm_paths(a)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", a.session):
        sys.exit(f"--session {a.session!r}: use letters, digits, dot, dash and underscore only, "
                 "starting with a letter or digit")
    if a.session == "colab":
        sys.exit("--session colab: pick another name, the CLI starts its own messages with [colab]")
    check_numbers(a)
    if a.job.rstrip().endswith("&") and not a.no_exit_done:
        sys.exit("--job ends with &, so it would count as finished at once and the VM would be released. Leave out the & "
                 "(the job runs detached anyway), or use --no-exit-done with a done marker")
    for spec in a.upload:
        if "=" not in spec or not os.path.isfile(spec.split("=", 1)[0]):
            sys.exit(f"--upload needs LOCAL=REMOTE with an existing local file: {spec}")
    try:
        storage = storage_of(a)  # fail on missing keys before renting anything
    except ValueError as e:
        sys.exit(str(e))
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    key_prefix = f"{a.key_prefix.strip('/')}/{a.session}/{stamp}"
    colab = Colab(a.colab, a.cli_timeout)

    r = colab("version")
    version = r.out.strip()
    if r.code == 127:  # also what a shell wrapper returns when it does not find the CLI
        sys.exit(f"{version}. Install google-colab-cli, or give the command with --colab or AUTOSTOP_COLAB")
    m = re.search(r"Version:\s*(\d+)\.(\d+)\.(\d+)", version)
    if not m or tuple(map(int, m.groups())) < (0, 8, 1):
        sys.exit("launch needs google-colab-cli 0.8.1 or newer: older ones cannot stop a VM by its endpoint, only by a "
                 f"name that another launch can take over. `colab version` says:\n{version}")

    # An existing session with this name would be reused by mistake: its old guard and done marker would end
    # the new run at once. Refuse instead.
    if not colab.refresh():
        sys.exit(f"could not read `colab sessions`, so nothing was rented: {colab.why}\n"
                 "Run `colab sessions` yourself, twice: the first may ask you to log in, the second must not (if it "
                 "does, see Install in the README). A wrapper around the CLI may not change the list or print lines of "
                 "its own.")
    known = dict(colab.vms)  # the VMs that are not ours
    if any(a.session in (name, endpoint) for endpoint, (name, _) in known.items()):  # `colab stop` takes both
        sys.exit(f"a session named {a.session} already exists; pick another name or stop it first")

    if not a.skip_storage_check:
        check_storage(storage, f"{key_prefix}/storage-check.txt")
    if not a.results:
        log("note: no --results given; only the job log and the guard log will be sent back")
    for path, folder in uncounted_results(a):
        log(f"note: --results {path} is inside {folder}, which is ignored: it is sent back, but writes there do not "
            f"count as progress, so a job that writes only there can end as STUCK. To count them, add "
            f"--watch {path} (and --watch /content, which --watch replaces)")

    # Write the record now, so that a folder that cannot be written shows up before renting. It replaces the record
    # of an older run with the same name only once the new job runs.
    record = {"session": a.session, "key_prefix": key_prefix, "started": stamp, "gpu": a.gpu,
              "idle_min": a.idle_min, "cap_min": a.cap_min, "storage": storage.public_config()}
    record_path = os.path.join(STATE_DIR, f"{a.session}.json")
    record_part = f"{record_path}.{os.getpid()}.part"
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(record_part, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2)
    except OSError as e:
        sys.exit(f"cannot write the launch record: {e}")
    log(f"results will land at {key_prefix}/")

    vm = {"made": False, "endpoint": None}  # made: `colab new` reported success

    def ours():
        """The endpoint of the VM this launch rented, or None as long as that is not certain: `new` succeeded, and the
        name, which was free before, belongs to a VM that was not there before."""
        if vm["made"] and not vm["endpoint"]:
            vm["endpoint"] = next((e for e, (name, _) in colab.vms.items() if name == a.session and e not in known),
                                  None)
        return vm["endpoint"]

    def others():
        """A warning about each new VM that was seen and may be from this launch, without proof that it is. It could
        be the user's own notebook, so it is never stopped here."""
        return "".join(f"\nWARNING: a VM appeared during this launch and may still be billing: [{name}] {e}{rest}\n"
                       "It was not stopped, because it could be a notebook of yours. "
                       f"If it is not, stop it with:\n  {a.colab} stop -s {e}"
                       for e, (name, rest) in {**colab.vms, **colab.seen}.items()
                       if e not in known and e != ours() and name in ("?", a.session))

    def abort(why, waited=False):
        log(f"launch failed: {why}")
        readable = colab.refresh()
        if not ours() and not waited:
            log("waiting 30 s to see whether Colab still assigned a VM; please let this finish")
            time.sleep(30)
            readable = colab.refresh()
        mine = ours()  # always stopped by endpoint: another launch can take the name over at any moment
        if mine and a.keep_on_error:
            note = f"\nleft {a.session} running (--keep-on-error); stop it with:\n  {a.colab} stop -s {mine}"
        elif mine:
            for wait in STOP_WAITS:  # what broke the launch, such as no network, can also be in the way of the stop
                if wait:
                    log(f"{a.session} could not be stopped yet and may still be billing; trying again in {wait} s. "
                        f"By hand: {a.colab} stop -s {mine}")
                    time.sleep(wait)
                stopped = colab("stop", "-s", mine).ok
                if colab.refresh() and (stopped or wait) and mine not in colab.vms:  # an answer can get lost
                    stopped = True
                    break
            else:
                stopped = False
            note = (f"\nstopped {a.session}" if stopped else
                    f"\nWARNING: tried to stop {a.session} but could not confirm it is gone, so it may still be "
                    f"billing. Check `colab sessions`, and stop it with:\n  {a.colab} stop -s {mine}")
        elif readable and not vm["made"]:
            note = "\nRun `colab sessions` again later to be sure that nothing is billing."
        else:
            note = (f"\nWARNING: could not {'find the new VM in' if readable else 'read'} `colab sessions`, so a VM "
                    f"may still be billing. Check the list; if it shows {a.session}, stop it with:\n"
                    f"  {a.colab} stop -s {a.session}")
        sys.exit(f"launch failed: {why}{note}{others()}")

    def confirm():
        """Abort unless a readable list shows that the session name belongs to our VM. `colab upload` and `colab exec`
        take only a name, so this is checked before the first upload and again before the guard is started."""
        for wait in (0, 30):
            if wait:
                time.sleep(wait)
            if colab.refresh() and ours():
                if colab.vms.get(ours(), "?")[0] == a.session:
                    return
                abort(f"the name {a.session} no longer belongs to the VM of this launch, {ours()}")
        abort(f"`colab sessions` did not show which VM is {a.session}" + (colab.why and f": {colab.why}"), waited=True)

    try:
        try:
            start_on_vm(a, colab, storage, key_prefix, abort, vm, confirm)
        except SystemExit:
            raise
        except BaseException as e:  # Ctrl-C or an unexpected error after renting: never leave the VM billing
            abort(f"interrupted ({type(e).__name__}: {e})")
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(record_part)
        raise

    log(f"job running; results will land at {key_prefix}/ ; fetch with: colab-autostop fetch --session {a.session}")
    os.replace(record_part, record_path)
    if others():
        log(others().strip())


def start_on_vm(a, colab, storage, key_prefix, abort, vm, confirm):
    """colab new, upload the guard and the job, start both. Calls abort() on any failure from `new` on."""
    log(f"creating session {a.session} ({a.gpu or 'CPU'})")
    r = colab("new", "-s", a.session, *(["--gpu", a.gpu] if a.gpu else []), timeout=a.new_timeout)
    if not r.ok:  # it may have rented a VM all the same; abort() looks for it
        abort(f"colab new failed:\n{r.out.strip()}")
    vm["made"] = True
    confirm()
    log("session is up")

    stage = "/content/autostop-staging-"
    with tempfile.TemporaryDirectory() as tmp:
        files = build_box_files(a, key_prefix, storage, tmp)
        for name, local in files.items():
            r = colab("upload", "-s", a.session, local, stage + name, timeout=a.upload_timeout)
            if not r.ok:
                abort(f"upload of {name} failed:\n{r.out.strip()}")
        for spec in a.upload:
            local, remote = spec.split("=", 1)
            log(f"uploading {local} -> {remote}")
            r = colab("upload", "-s", a.session, local, remote, timeout=a.upload_timeout)
            if not r.ok:
                abort(f"upload of {local} failed:\n{r.out.strip()}")
        starter = os.path.join(tmp, "start_on_box.py")
        with open(starter, "w", encoding="utf-8", newline="\n") as f:
            f.write(BOX_STARTER.format(box_dir=a.box_dir.rstrip("/"), stage=stage, names=sorted(files),
                                       cwd=a.cwd, armed_mark=ARMED_MARK))
        confirm()
        r = colab("exec", "-s", a.session, "-f", starter, "--timeout", "60", timeout=a.cli_timeout)
    show(r.out.strip())
    # The guard's log, which is printed when it failed, can quote the mark
    if "AUTOSTOP NOT ARMED" in r.out or ARMED_MARK not in r.out:
        abort("the guard did not report armed, so the job may not have started")


# ---------------------------------------------------------------- fetch

class FetchError(Exception):
    """A failed download. `retry`: it may work a little later (network or server trouble). `cut`: it was still going on
    when our own time limit ended it."""

    def __init__(self, why, retry, cut=False):
        super().__init__(why)
        self.retry, self.cut = retry, cut


def check_archive(path):
    """Read the whole archive. The guard packs its log last, and tar then writes two or more empty blocks."""
    try:
        with gzip.open(path) as f:
            last = None
            with tarfile.open(fileobj=f, mode="r:") as t:
                for last in t:
                    pass
            if not last or last.name != "guard.log" or not last.isreg():
                raise tarfile.ReadError("it does not end with the guard's log")
            # tarfile also stops at a damaged header or a missing end, so look at all that follows, up to the checksum
            f.seek(last.offset_data + -(-last.size // 512) * 512)
            empty = 0
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                if chunk.strip(b"\0"):
                    raise tarfile.ReadError("it is damaged after the guard's log")
                empty += len(chunk)
            if empty < 1024:
                raise tarfile.ReadError("its end is missing")
    except (OSError, EOFError, ValueError, zlib.error, tarfile.TarError) as e:
        raise FetchError(f"what came back is not a whole .tgz file from the guard ({e})", retry=False)


def read_object(storage, key, out):
    """Write the object to the open file `out`. False if it does not exist. Raises FetchError for everything else."""
    try:
        with urllib.request.urlopen(storage.presign("GET", key, 900), timeout=300) as r:
            size, got = r.headers.get("Content-Length"), 0
            if r.status != 200:
                raise OSError(f"HTTP {r.status} instead of 200")
            if size is None and not r.chunked:
                raise OSError("the server did not say how long the file is, so a cut-off download would go unnoticed")
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                got += len(chunk)
        if size is not None and got != int(size):
            raise OSError(f"the connection ended after {got} of {size} bytes")
        if not got:
            raise OSError("the file is empty")
        return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            body = b""
            with contextlib.suppress(OSError, http.client.HTTPException):
                body = e.read(4096)
            if b"NoSuchBucket" in body:
                raise FetchError(f"bucket {storage.bucket} does not exist", retry=False)
            return False
        if e.code == 403 and storage.provider == "s3":
            # S3 answers 403 instead of 404 for a missing key when the key pair may not list the bucket
            log("S3 returned 403; treating it as 'not there yet' (it can also mean wrong keys or bucket)")
            return False
        hint = "; check the keys, the bucket name and the account id or endpoint" if e.code in (401, 403) else ""
        raise FetchError(f"{key}: HTTP {e.code} {e.reason}{hint}", retry=e.code in (408, 429) or e.code >= 500)
    except (OSError, http.client.HTTPException) as e:
        local = isinstance(e, OSError) and (e.filename or e.errno == errno.ENOSPC)  # this disk, not the network
        raise FetchError(f"{key}: {e or type(e).__name__}", retry=not local)


def within(seconds, fn, *args):
    """fn(*args), given up after that many seconds. It runs in a thread, because the time limit of a socket starts again
    with every byte. A thread that was given up may go on for a while, so fn must leave the files on this disk alone."""
    answers = queue.Queue()

    def work():
        try:
            answers.put((fn(*args), None))
        except BaseException as e:
            answers.put((None, e))
    threading.Thread(target=work, daemon=True).start()
    try:
        result, error = answers.get(timeout=seconds)
    except queue.Empty:
        raise FetchError(f"no complete answer within {seconds:.3g} s", retry=True, cut=True)
    if error:
        raise error
    return result


def download(storage, key, dest, whole=False, limit=None):
    """True if downloaded, False if the object does not exist. Raises FetchError for everything else, and then leaves
    dest as it was. whole: the file must be a complete archive. limit: seconds for the whole request (small files only).
    """
    tmp = f"{dest}.{uuid.uuid4().hex[:8]}.part"  # another fetch may be writing the same dest
    try:
        if limit is not None:  # before the file is opened: that can be slow too
            memory = io.BytesIO()
            if not within(limit, read_object, storage, key, memory):
                return False
        with open(tmp, "wb") as f:
            if limit is not None:
                f.write(memory.getvalue())
            elif not read_object(storage, key, f):
                return False
        if whole:
            check_archive(tmp)
        os.replace(tmp, dest)
        return True
    except OSError as e:
        raise FetchError(f"{key}: {e}", retry=False)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)


def download_patiently(storage, key, dest, again, whole=False, deadline=None):
    """download(), but network and server trouble is retried as long as again() says so. deadline: it also ends a
    request that is still running."""
    while True:
        limit = min(300, max(0, deadline - time.time())) if deadline else None
        try:
            return download(storage, key, dest, whole, limit)
        except FetchError as e:
            if not e.retry or not again():
                raise
            log(f"{e}; trying again now")


def overdue(record):
    """What to add when a run without a status is long past its cap, or nothing."""
    if "started" not in record or "cap_min" not in record:
        return ""
    started = datetime.datetime.strptime(record["started"] + "+0000", "%Y%m%dT%H%M%SZ%z").timestamp()
    hours = (time.time() - started) / 3600 - record["cap_min"] / 60
    return "" if hours < 2 else (f". Its cap was {hours:.0f} hours ago: unless a large upload is still running, the VM "
                                 "should be gone, without a report. Check `colab sessions`")


def cmd_fetch(a):
    record = {}
    if a.session:
        path = os.path.join(STATE_DIR, f"{a.session}.json")
        if not os.path.exists(path):
            sys.exit(f"no launch record {path}; pass --key instead")
        with open(path, encoding="utf-8") as f:
            record = json.load(f)
    prefix = (a.key or record.get("key_prefix", "")).strip("/")
    if not prefix:
        sys.exit("give --session or --key")
    try:
        storage = storage_of(a, record.get("storage"))
    except ValueError as e:
        sys.exit(str(e))
    name = a.session or prefix.replace("/", "_")
    os.makedirs(a.dest, exist_ok=True)
    status_path = os.path.join(a.dest, f"{name}.status.txt")
    wait = a.max_wait_min * 60 if a.wait else 0  # 0: look once
    deadline = time.time() + wait
    last_try = deadline - min(10, wait / 10)  # one more look right before the end

    def again():
        """Sleep until the next try. False when there is no time left for one, also after waking up too late."""
        now = time.time()
        at = now + a.poll_sec
        if at >= deadline and now < last_try:
            at = last_try
        if at >= deadline:
            return False
        time.sleep(at - now)
        return time.time() < deadline

    answered = False  # the storage said at least once that there is no status yet
    while True:
        try:
            if download_patiently(storage, f"{prefix}/status.txt", status_path, again,
                                  deadline=deadline if wait > 0 else None):
                break
            answered = True
        except FetchError as e:
            if not (e.cut and answered):
                raise
        if not again():
            print("not finished yet at the last look (no status.txt)" + overdue(record))
            return 2
    with open(status_path, encoding="utf-8") as f:
        status = f.read().strip()
    print(f"status: {status}", flush=True)  # before the archive: it can hold the time limit for a manual download
    incomplete = "\nINCOMPLETE:" in status
    results = os.path.join(a.dest, f"{name}.results.tgz")
    got = download_patiently(storage, f"{prefix}/results.tgz", results, again, whole=not incomplete)
    print(f"results: {results if got else 'missing'}")
    if incomplete:
        print("the results are NOT complete, see the INCOMPLETE line(s) above")
    if not got:
        return 5 if incomplete else 1
    if not status.startswith("DONE"):
        return 3
    m = re.search(r"exit code (-?\d+)", status.split("\n")[0])
    if m and m.group(1) != "0":
        return 4
    return 5 if incomplete else 0


# ---------------------------------------------------------------- presign

def cmd_presign(a):
    try:
        storage = storage_of(a)
        print(storage.presign(a.method.upper(), a.key, a.expires))
    except ValueError as e:
        sys.exit(str(e))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="colab-autostop", description=__doc__.split("\n")[0])
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("launch", help="rent a VM, arm the guard, start the job")
    p.add_argument("--session", required=True, help="Colab session name")
    p.add_argument("--job", required=True, help="shell command run on the VM (in --cwd)")
    p.add_argument("--gpu", help="T4, L4, G4, A100, H100; omit for a CPU runtime")
    p.add_argument("--upload", action="append", default=[], metavar="LOCAL=REMOTE",
                   help="extra file to upload before the job starts (remote parent dir must exist)")
    p.add_argument("--results", action="append", default=[], metavar="PATH",
                   help="path on the VM packed into results.tgz (repeatable, no wildcards; the job log is always "
                        "added)")
    p.add_argument("--idle-min", type=float, default=20, help="minutes without progress before STUCK (20)")
    p.add_argument("--cap-min", type=float, default=720,
                   help="hard cap for the job in minutes; packing and uploading come after it (720)")
    p.add_argument("--watch", action="append", default=None, metavar="PATH",
                   help="paths whose writes count as progress, instead of /content; the job log, --done-log and "
                        "--results count too, unless --results is ignored")
    p.add_argument("--ignore", action="append", default=[], metavar="PATH",
                   help="more paths that do not count, with everything below them (always: Colab's own housekeeping "
                        "dirs and /content/drive); a path below one counts only if --watch lists it")
    p.add_argument("--gpu-busy-pct", type=int, default=5, help="GPU use at or above this counts as progress (5)")
    p.add_argument("--cpu-busy-pct", default="30",
                   help="CPU use of the job's own processes at or above this, in %% of one core, "
                        "counts as progress (30; off)")
    p.add_argument("--done-file", action="append", default=[], metavar="PATH",
                   help="extra done marker file on the VM (the job's own exit is always one)")
    p.add_argument("--done-regex", help="DONE when this regex matches a line of --done-log (default: the job log)")
    p.add_argument("--done-log", help="log file searched by --done-regex")
    p.add_argument("--no-exit-done", action="store_true",
                   help="do not treat the job command exiting as DONE (for jobs that start a daemon and return)")
    p.add_argument("--poll-sec", type=int, default=30, help="guard check interval on the VM (30)")
    p.add_argument("--fallback-wait-min", type=float, default=45,
                   help="if the upload fails or the results are not complete, keep the VM this long so you can "
                        "`colab download` (45)")
    p.add_argument("--cwd", default="/content", help="working directory of the job on the VM")
    p.add_argument("--job-log", default="/content/autostop-job.log")
    p.add_argument("--box-dir", default="/content/autostop",
                   help="guard state dir on the VM's own disk, not on a mount (never watched)")
    p.add_argument("--key-prefix", default="colab-autostop", help="object key prefix in the bucket")
    p.add_argument("--url-grace-hours", type=float, default=24,
                   help="upload URLs live cap + this (24, at least 1; max 7 days in total)")
    p.add_argument("--colab", default=os.environ.get("AUTOSTOP_COLAB", "colab"),
                   help="command that runs the colab CLI (default: $AUTOSTOP_COLAB or colab)")
    p.add_argument("--new-timeout", type=float, default=300, help="time limit for `colab new` in seconds")
    p.add_argument("--upload-timeout", type=float, default=600, help="time limit per `colab upload`")
    p.add_argument("--cli-timeout", type=float, default=150, help="time limit for other colab calls")
    p.add_argument("--keep-on-error", action="store_true", help="do not stop the VM when launching fails")
    p.add_argument("--skip-storage-check", action="store_true",
                   help="do not write and read back a small test object before renting the VM")
    storage_args(p)
    p.set_defaults(func=cmd_launch)

    p = sub.add_parser("fetch", help="download status.txt and results.tgz from the bucket")
    p.add_argument("--session", help="session name used at launch (reads the local launch record)")
    p.add_argument("--key", help="key prefix printed at launch, instead of --session")
    p.add_argument("--dest", default=".", help="local folder (default .)")
    p.add_argument("--wait", action="store_true", help="poll until the run has finished")
    p.add_argument("--poll-sec", type=float, default=120)
    p.add_argument("--max-wait-min", type=float, default=24 * 60,
                   help="stop waiting for the end of the run after this long (1440)")
    storage_args(p)
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("presign", help="print a presigned URL (for using box_guard.sh on its own)")
    p.add_argument("method", choices=["put", "get"])
    p.add_argument("key")
    p.add_argument("--expires", type=int, default=3600, help="seconds, at most 604800 (7 days)")
    storage_args(p)
    p.set_defaults(func=cmd_presign)

    a = ap.parse_args(argv)
    if a.cmd == "launch" and not a.watch:
        a.watch = ["/content"]
    try:
        return a.func(a) or 0
    except FetchError as e:
        sys.exit(f"download failed: {e}")


if __name__ == "__main__":
    sys.exit(main())
