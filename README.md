# colab-autostop

Run unattended jobs on Google Colab VMs that **upload their own results and release their own VM** when the job
finishes, gets stuck, or hits a hard time cap. The computer that started the job can be asleep, rebooting or
offline the whole time.

[繁體中文說明](https://github.com/kuanlinb/colab-autostop/blob/master/README.zh-TW.md)

## The problem

A Colab runtime keeps billing compute units for as long as it is assigned. The official `colab` CLI and the
notebook UI both keep the session alive while a kernel is active, which is what you want while a job runs, and
exactly what you do not want after it ends or hangs: nothing ends the VM until someone stops it.

The usual fix is a watcher on your laptop that polls the VM and runs `colab stop` at the end. That watcher fails
precisely when it matters: the laptop sleeps, reboots, loses Wi-Fi, or the watcher itself hangs. In the incident
that started this project, a laptop watcher's `colab exec` call hung; a G4 GPU VM whose job had already finished
sat idle for 3 h 40 min and burned about 37 compute units.

`colab-autostop` moves the decision onto the VM. A small bash guard runs next to the job, and when the run is over
it ships the results to object storage with presigned URLs and releases the VM itself.

## How it works

```
laptop: colab-autostop launch                         Colab VM
  0. write and read back a small test object .......> bucket (stops here if that fails)
  1. colab new ......................................> VM assigned
  2. sign two PUT URLs (results.tgz, status.txt)
  3. colab upload: guard, settings, URLs, job .......> /content/autostop/
  4. colab exec a 1-second starter ..................> starts box_guard.sh (detached), waits for "armed",
     (returns right away; every CLI call                then starts your job (detached)
      has a hard time limit and is killed with
      its whole process tree when it overruns)        guard, every 30 s:
                                                        DONE?  STUCK?  CAP?
  ...laptop can now be off...                           on any of them:
                                                          tar results -> curl PUT results.tgz, status.txt
                                                          POST http://$TBE_RUNTIME_ADDR/unassign  (VM released)
any machine with the bucket keys, any time later:
  colab-autostop fetch  <................................ bucket
```

If launching fails after the VM was created (an upload fails, the guard does not arm, `exec` hangs, Ctrl-C), the
launcher stops the VM before exiting. It says `stopped` only when the stop command worked and `colab sessions` then no
longer shows the VM; otherwise, also when the CLI cannot be started any more, it warns that the VM may still be billing
and prints the command that stops it. It stops a VM only when it is sure that the VM is its own: `colab new` reported
success, and the session name, which was free before, now belongs to a VM that was not listed before. It stops that VM
by its endpoint (the id after the name in `colab sessions`), not by the name. In every other case it uploads nothing,
looks again after 30 s, warns about each new VM that may still be billing, and prints the command that stops it. This
happens when `colab new` fails or is killed halfway, which can leave a VM that `colab sessions` lists as `[?]`; that
could also be a notebook you opened in the same minutes. Run the command if the VM is not one you want to keep. The same
goes for a session list that cannot be read.

Do not start two launches with the same session name at the same time. The CLI lets the second one take over the name,
and `colab upload` and `colab exec` accept only a name. The launcher checks that the name still belongs to its VM before
the first upload and again right before it starts the guard, and otherwise stops its VM. It cannot prevent that uploads
in between land on the other VM. If the name was taken over before it first saw its own VM, it takes the other one for
its own, and the first VM can be left without a guard.

This cleanup needs the launcher to be alive. **The VM protects itself only from the moment the launcher prints
`AUTOSTOP ARMED`**, which comes after all uploads. If your computer loses power or the launcher is killed before that,
the VM may have no guard: check `colab sessions`. Keep `--upload` files small and let the job download large inputs, so
that this window stays short.

### Live runs

These runs were made on 2026-11-10 with version 0.1.0. Version 0.2.0 changed the guard and the launcher and has not run
on Colab yet: only the offline tests, and the real CLI 0.8.1 against a simulated Colab.

Setup (Colab CPU runtimes and one G4 GPU runtime, Cloudflare R2, `colab` CLI 0.7.5; every test VM released
itself and `colab sessions` was empty afterwards; launching took about 30 s):

| Run | Job | Result |
|---|---|---|
| DONE | sleeps 75 s, writes `out/acc.txt`, exits 0 | `DONE` 1.5 min after start, exit code 0, result file in the archive |
| STUCK | writes one file, then sleeps | `STUCK` exactly 3 min after the last write (`--idle-min 3`); the job's CPU read 0 % |
| CAP | writes a line every 20 s | `CAP` at the 4 min cap |
| CPU only | `while True: pass`, writes nothing | job CPU read 98 to 99 % of a core, never `STUCK`, `CAP` at the 6 min cap |
| G4 GPU | 5 min of matrix multiplies writing nothing, then holds GPU memory and sleeps (`--cpu-busy-pct off`, so only the GPU reading can keep it alive) | GPU read 100 % then 0 %; survived the 5 silent minutes and was `STUCK` exactly 3 min after the GPU went idle (8 min after start); about 1.2 compute units |

The STUCK run failed with the first version, which used whole-VM CPU: the idle VM's own services kept resetting the
idle timer and the dead job ran to the cap. That is why CPU is now counted for the job's processes only.

Not tested live yet: AWS S3, GCS, and GPU types other than G4. S3 and GCS signing is checked only against the published test
vector and format rules.

### Three end states

| State | When | What is shipped |
|---|---|---|
| `DONE` | a done marker appears: by default the job command exits (its exit code is reported), or any `--done-file` exists, or `--done-regex` matches a line of the log | result paths, job log, guard log |
| `STUCK` | for `--idle-min` minutes (default 20) there was no progress: no file under the watched or result paths was written (ignored folders do not count), GPU utilization stayed below 5 %, and the job's own processes used less than 30 % of one CPU core | whatever exists so far, same archive |
| `CAP` | `--cap-min` minutes (default 720) since the guard started, whatever the job is doing | whatever exists so far |

**The cap ends the run, not the whole bill.** After any end state the VM stays up while the guard packs (at most 1
hour, 2 when the disk is full) and uploads the results. An upload that stalls (under 10 kB/s for 5 minutes) is given
up, but a slow one that keeps moving may take up to 12 hours per try, with 5 tries for each of the two files. The wait
for a manual download (see below) and the retries of the release request come on top. With `launch`, the guard pauses
the job (SIGSTOP) before it packs, so that no file changes in the archive; processes that the job started in a session
of their own go on. A file that the job is writing at that moment is sent half-written, without a warning: write
checkpoints under a temporary name and rename them.

`status.txt` starts with one line such as `DONE 2026-11-10T08:12:40Z done marker found, exit code 0`. It is uploaded
after `results.tgz`. If something is wrong with the results, an `INCOMPLETE:` line follows for each problem: a
`--results` path that does not exist or does not answer, a `tar` that failed (the partial archive is still uploaded),
a file that changed while `tar` read it, or an archive that could not be built or uploaded. Without such a line,
`tar` succeeded and the upload was accepted. The archive keeps the result paths as they are on the VM
(`content/out/...`) and adds the guard's own log as `guard.log`, with a reading of the progress signals every 10
polls. A result path that is a symlink to a folder is packed with the folder's contents; symlinks deeper in the tree
stay links. The guard folder itself (upload URLs) is never packed, so a `--results` path inside it is refused, also when
it is a link that leads out of it.

The job's output goes to `/content/autostop-job.log`, which is always watched, so a job that prints counts as alive.
The launcher sets `PYTHONUNBUFFERED=1` so Python output reaches that log as it is printed.

If the upload fails 5 times, the guard keeps the VM for `--fallback-wait-min` minutes (default 45) and goes on trying.
Until the archive is up, the status says `INCOMPLETE`, so run `fetch` again later. If `tar` failed (also when a file
changed while it was packed), or a `DONE` job without a failing exit code left a `--results` path missing, it keeps the
VM for the same time, so you can still `colab download` from it (the archive is `/content/autostop/results.tgz`, or in
`/dev/shm` when the disk is full). Then it releases the VM anyway. After a crash, `STUCK` or `CAP`, a missing path
is reported but does not keep the VM. If no upload URLs are configured at all, it releases right away. If the release
request fails, the guard tries Colab's own `runtime.unassign()` once and then repeats the request
every minute, 30 requests in all, before giving up.

Every check runs under a time limit of 60 s, separately for `nvidia-smi` and for each path you name (watched paths,
results, done markers, the pid file, the upload URL files), and packing under one of an hour. So a wedged GPU or a hung
network mount does not freeze the guard, but each path that does not answer can delay every round of checks, and with it
the cap, by up to a minute for each time it is checked. This waiting is not taken for idle time: a job that keeps
writing to a path that does answer is not judged `STUCK` because of it. The GPU is read once per round, so a job that
only keeps the GPU busy and writes nothing is looked at less often. Writes and done markers on a path that does not
answer are not seen, and a result path there is reported as `INCOMPLETE`. A hung mount inside a watched folder can hide
writes elsewhere in that folder; give a heartbeat file its own `--watch`. The guard works from `/`, so it does not
matter if the folder you start it in is on such a mount. The guard's own folder (`--box-dir`) must be on the VM's own
disk, because access to it has no time limit.

The guard ignores SIGTERM, SIGINT and SIGHUP, so a `pkill bash` in your job does not end it. To disarm it on purpose,
run `kill -9 $(cat /content/autostop/guard.pid)` on the VM; after that, nothing on the VM releases it.

## Install

Linux, macOS, or Windows with both tools inside WSL. You need the official
[Colab CLI](https://pypi.org/project/google-colab-cli/) 0.8.1 or newer (`launch` refuses older ones, because they cannot
stop a VM by its endpoint), and that needs Python 3.12 or newer. With [uv](https://docs.astral.sh/uv/), which brings a
suitable Python along:

```bash
uv tool install --python 3.12 google-colab-cli    # WSL or a server: add --with keyrings.alt, see below
uv tool install git+https://github.com/kuanlinb/colab-autostop.git
colab sessions   # logs you in
colab sessions   # must not ask again
```

The CLI keeps its login in the system's keyring. WSL and most servers have none; the CLI then asks at every call, and
`launch` cannot use it. With `keyrings.alt` the login is kept in a file instead, **unencrypted**. The alternative is to
log in with gcloud, as the CLI's README describes under `--auth`, and give `--colab "colab --auth adc"`.

This tool alone has no dependencies and runs on Python 3.8+, which is enough for `fetch` and `presign`:
`pip install git+https://github.com/kuanlinb/colab-autostop.git`.

Or from a clone, to run the tests too:

```bash
git clone https://github.com/kuanlinb/colab-autostop.git && cd colab-autostop
pip install .
```

## Quick start

1. Make a private bucket and an access key that can only read and write that bucket (on R2: an API token with
   "Object Read & Write" on one bucket).
2. Tell the tool where it is. Each setting can be given directly, or as `NAME_FILE` pointing to a file that holds
   it, which keeps secrets out of shell history:

   ```bash
   export AUTOSTOP_PROVIDER=r2                 # r2 | s3 | gcs | custom
   export AUTOSTOP_BUCKET=colab-results
   export AUTOSTOP_ACCOUNT_ID=<cloudflare account id>          # R2 only
   export AUTOSTOP_ACCESS_KEY_ID_FILE=~/.secrets/r2_key_id
   export AUTOSTOP_SECRET_ACCESS_KEY_FILE=~/.secrets/r2_secret
   ```

3. Launch:

   ```bash
   colab-autostop launch --session train1 --gpu G4 \
     --upload ./train.tgz=/content/train.tgz \
     --job "tar xzf train.tgz && python train.py --out /content/out" \
     --results /content/out --idle-min 20 --cap-min 360
   ```

4. Later, from anywhere:

   ```bash
   colab-autostop fetch --session train1 --dest ./pulled          # once
   colab-autostop fetch --session train1 --dest ./pulled --wait   # poll until the run has ended
   ```

   Exit code: 0 for `DONE` with exit code 0 (or none known) and nothing reported missing, 4 for `DONE` with a non-zero exit code,
   3 for `STUCK` or `CAP`, 5 when the results are not complete (an `INCOMPLETE:` line in the status), 2 while the run
   has not ended (also for a mistyped command line), 1 on errors. When several apply, a missing archive comes first
   (5, or 1 if the status does not say why), then 3, then 4, then 5. Once there is a status, `fetch` prints it. A
   download that is empty or cut off is an error, and so is an archive that is damaged or does not end with the
   guard's log, unless the status says `INCOMPLETE`. An archive from an earlier fetch then stays as it was.
   `--wait` retries network and server errors and stops waiting for the end of the run after 24 hours
   (`--max-wait-min`). If the computer sleeps past that moment, `fetch` does not look again when it wakes up, so run it
   once more. Once there is a status, the download of the archive may take longer than that.
   `fetch --key <prefix>` works on a machine that has no launch record.
   Fetching a later run with the same session name into the same `--dest` replaces the files there; the earlier one stays in the bucket under its
   own prefix. If a run must be over but there is still no status, check `colab sessions` and try the archive itself:
   `colab-autostop presign get <prefix>/results.tgz`.

If your `colab` CLI is behind a wrapper (another account, another profile), pass it with `--colab` or
`AUTOSTOP_COLAB`, for example `--colab "powershell -NoProfile -File C:\path\colab_b.ps1"`. It gets local paths of the computer that
`launch` runs on, so `--colab "wsl colab"` on Windows cannot upload anything. It has to pass the output of
`colab version` and `colab sessions` through and may not add a line of its own, such as a banner, to the list of
sessions. Extra spaces around the lines and the CLI's own messages (updates, old sessions, keyring) do no harm. Any
other line makes the list unreadable, because it could be a damaged row that hides a VM: `launch` then shows that line
and rents nothing or, after `colab new`, uploads nothing and warns about the VM. The same happens if one of your
sessions has `[` or `]` in its name, if a notice of the CLI looks like a part of a row, or if a future version of the
CLI prints the list in another format.

On native Windows, Git Bash rewrites arguments that look like `/content/out` into `C:/Program Files/Git/content/out`
before Python sees them. Run the launcher from PowerShell or cmd, or set `MSYS_NO_PATHCONV=1` in Git Bash. The
launcher refuses VM paths that are not absolute POSIX paths, so this fails loudly instead of packing nothing.

`status.txt` is uploaded just before the release request, so it cannot say whether the release worked. To be sure
nothing is still billing, check `colab sessions` (the next `colab` command also prunes sessions that Colab has
already ended).

### Storage providers

| `AUTOSTOP_PROVIDER` | Also needs | URL form | Status |
|---|---|---|---|
| `r2` (default) | `AUTOSTOP_ACCOUNT_ID` | `https://<account>.r2.cloudflarestorage.com/<bucket>/<key>` | tested on live Colab runs |
| `s3` | `AUTOSTOP_REGION` (default `us-east-1`); `AUTOSTOP_PATH_STYLE=1` for path-style | `https://<bucket>.s3.<region>.amazonaws.com/<key>` | experimental |
| `gcs` | an [HMAC key](https://cloud.google.com/storage/docs/authentication/hmackeys) | `https://storage.googleapis.com/<bucket>/<key>`, `GOOG4-HMAC-SHA256` | experimental |
| `custom` | `AUTOSTOP_ENDPOINT`, e.g. `https://minio.example.com:9000`, may include a path; a trailing `/<bucket>` is dropped, because the bucket is added anyway | path-style, SigV4 | experimental |

*Experimental* means the signing passes the published AWS test vector and the URL format follows the provider's
documentation, but no upload has been tried against a real bucket of that kind yet. If you use one, please report
whether it worked.

`colab-autostop presign put|get KEY` prints a single presigned URL with the same settings.

### Useful launch options

| Option | Default | Meaning |
|---|---|---|
| `--watch PATH` | `/content` | writes here count as progress (repeatable). Replaces `/content`; the job log, `--done-log` and the `--results` paths count too, except a `--results` path inside an ignored folder |
| `--ignore PATH` | none | more paths that do not count as progress, with everything below them; `/content/.config`, `/content/drive` and `/content/sample_data` are always ignored. A `--results` path inside one is still sent back, but writes there do not count; `launch` and the guard log say so at the start. To count them, name that path in `--watch` too |
| `--gpu-busy-pct N` | 5 | GPU use at or above N % counts as progress; 101 turns the GPU signal off |
| `--cpu-busy-pct N` | 30 | CPU use of the job's own processes at or above N % of one core, averaged over a poll, counts as progress; `off` turns it off |
| `--done-file PATH` | none | extra done marker on the VM |
| `--done-regex RE` | none | DONE when RE matches a line of `--done-log` (default: the job log) |
| `--no-exit-done` | off | for jobs that start a daemon and return at once |
| `--poll-sec N` | 30 | guard check interval; the last one is shortened to end at the cap |
| `--fallback-wait-min N` | 45 | how long the VM is kept when the upload failed or the results are not complete |
| `--skip-storage-check` | off | do not write and read back `<prefix>/storage-check.txt` before renting |
| `--new-timeout`, `--upload-timeout`, `--cli-timeout` | 300, 600, 150 s | hard limits for each CLI call |
| `--keep-on-error` | off | leave the VM up when launching fails, for debugging |

`colab-autostop launch -h` lists all options.

## Using the guard on its own

`colab_autostop/box_guard.sh` is self-contained bash and can be used from a notebook without the launcher. Copy it
to the VM, sign two PUT URLs on your own machine (`colab-autostop presign put <prefix>/results.tgz --expires 86400`),
and start it detached:

```python
import os, subprocess
os.makedirs("/content/autostop", exist_ok=True)
open("/content/autostop/put_results.url", "w").write("<PUT URL for results.tgz>")
open("/content/autostop/put_status.url", "w").write("<PUT URL for status.txt>")
env = dict(os.environ, AUTOSTOP_RESULTS="/content/out", AUTOSTOP_DONE_FILE="/content/out/DONE",
           AUTOSTOP_IDLE_MIN="20", AUTOSTOP_CAP_MIN="360")
subprocess.Popen(["bash", "/content/box_guard.sh"], env=env, start_new_session=True)
```

Your code then writes `/content/out/DONE` when it finishes. To use CPU as a progress signal, write the pid of a
process that leads your job's session to `/content/autostop/job.pid` (or point `AUTOSTOP_JOB_PID_FILE` at it);
without it only file writes and the GPU count. All settings are listed at the top of the script. Times are whole
numbers; if the guard cannot use a value, it does not arm and says so in `/content/autostop/guard.log`, so check that
file for `armed:` after starting it. The same goes for relative paths, for paths with wildcards, `//`, `/./` or `/../`, and for result paths
in the guard folder.

## Security design

- **No long-lived credential ever reaches the VM.** The VM gets two presigned PUT URLs, each valid for exactly one
  object key, only for PUT, and only until the cap plus 24 hours (never more than 7 days, the SigV4 limit). If one
  leaks, the worst case is that someone overwrites those two objects until the URL expires. It cannot read, list or
  delete anything else in the bucket.
- Downloads use GET URLs signed on your machine that expire after 15 minutes.
- Keys are read from the environment or from files. The tool never writes them anywhere; the local launch record
  (`~/.colab-autostop/runs/<session>.json`) holds the session name, start time, GPU, limits, key prefix and the
  storage settings without the keys: provider, bucket, account id, region, endpoint and path style.
- Use a dedicated bucket and a key scoped to that bucket.
- The URLs live in `/content/autostop` on the VM, which is destroyed when the VM is released.

## Limitations

- **Long runs are not tested live.** The longest live run so far lasted about 8 minutes, while the default cap is 12
  hours. The job runs detached, so no notebook cell is active, and the Colab CLI's documentation says that a session
  lasts until it is stopped or Colab reclaims it for inactivity. If Colab reclaims the VM before the run ends, the
  guard dies with it and nothing is uploaded. For long jobs, have the job save checkpoints somewhere else as it goes.
- **The guard starts last.** Until the launcher prints `AUTOSTOP ARMED`, you cannot count on the VM to release itself (see "How
  it works"). A guard killed with SIGKILL, for example when the VM runs out of memory, is not restarted either.
- **Release uses an undocumented endpoint.** The guard POSTs to `http://$TBE_RUNTIME_ADDR/unassign`, the same
  request `google.colab.runtime.unassign()` sends. It is an internal Colab interface with no public documentation
  and may change or disappear. If it fails, the guard logs it, tries `runtime.unassign()` once, then repeats the
  request every minute, 30 requests in all, before it exits. The upload is a separate step before that, but the VM keeps billing until
  Colab reclaims it or you stop it. Keep a backstop of your own (for example a scheduled `colab stop` at cap plus a grace period) for
  anything expensive.
- **Silence looks like a hang.** Progress means "some file under the watched paths was written, or the GPU or the
  CPU is busy". A job that only waits (for a remote API, for a slow download into an unwatched path) and writes
  nothing for longer than `--idle-min` is judged `STUCK`. Raise `--idle-min`, watch more paths, or have the job
  touch a heartbeat file. A job that writes only to Google Drive is in the same position, because `/content/drive` is
  ignored unless `--watch` names a path inside it (not tried live on a Drive mount). Symlinks are followed only when
  the link itself is a `--watch` or `--results` path, not when it sits deeper in a watched folder.
- **CPU counts only for the job's own processes**, meaning every process in the session the launcher starts the
  job in. A first version used whole-VM CPU and a dead job never became `STUCK`: an idle Colab CPU VM's own
  services used 17 to 29 % of a core, with a spike above 30 % every couple of minutes. A daemon your job starts in
  a new session (`setsid`, `start_new_session=True`) is not counted.
- **Busy is not the same as healthy.** A process spinning the GPU or a CPU core in a deadlock, or printing the same
  error forever, is not `STUCK`; only `CAP` ends it. Always set a cap you can afford.
- All results go up as one archive in one PUT request, and S3 and R2 limit that to 5 GiB. Have the job save large
  checkpoints elsewhere.
- `--upload` is for small files. CLI 0.8.1 gives up when sending one takes more than 30 s, which is about 28 MB at
  10 Mbit/s, and `--upload-timeout` does not change that. Send large inputs through your bucket:
  `curl -T data.tgz "$(colab-autostop presign put inputs/data.tgz)"`, and in the job
  `curl -fo data.tgz "<the URL that colab-autostop presign get inputs/data.tgz prints>"`.
- Paths in lists are space separated, so paths containing spaces are not supported. Wildcards (`*`, `?`, `[`) are refused:
  give the folder. So are paths with `//`, `/./` or `/../` in them: write the plain path.
- Signatures carry a timestamp, so the clock of the machine that signs must be roughly right.
- `tar` writes the archive to the VM's disk, so it needs free space about the size of the compressed results.
- A custom endpoint written with an explicit default port (`https://host:443`) may be signed with a host header
  that differs from what curl sends; leave the default port out.
- The guard needs bash, `find`, `tar` and `curl`, which Colab images have.

## Compared with other approaches

| | colab-autostop | `runtime.unassign()` at the end of a notebook, results to Drive | SkyPilot autostop | `colab run` |
|---|---|---|---|---|
| Ends the VM after the job | yes | yes, if the last cell runs | yes | yes |
| Ends a hung or stuck job | yes, progress-based (`STUCK`) and a hard cap | no: the last cell never runs | hard limit only (`wait_for: none`); a hung running job counts as busy | after 30 s without output (`--timeout`), no cap on the total time |
| Works with your computer off | yes | yes | yes | no: the local CLI process drives it |
| Gets results off the VM | object storage, presigned URLs, no credential on the VM | Drive mount, needs an interactive Google sign-in in the session | its own storage mounts | you copy them yourself |
| Runs on Colab | yes | yes | no, Colab is not one of its clouds | yes |

SkyPilot is the right tool on clouds it supports; this project exists because Colab is not one of them and its
runtimes have no autostop of their own.

## Tests

```bash
python -m unittest -v
```

Nothing needs Colab or internet access:

- `tests/test_sign.py`: signatures, including the worked example from the AWS SigV4 query-string documentation,
  and URL formats for R2, S3, GCS and custom endpoints.
- `tests/test_guard.py`: the guard's state machine with a fake `curl`, a fake `nvidia-smi` and a fake
  `/proc/stat` (DONE by exit code or regex, STUCK, CAP, its own writes and ignored paths not counting as progress,
  GPU-busy, CPU of the job's session measured per poll while other sessions' CPU is ignored (also against the real
  `/proc` with a spinning and a sleeping process), a hung `nvidia-smi`, upload failure, release failure, URLs never packed,
  not on Colab, missing or symlinked results, a failed `tar`, files that change while they are packed, paths that never
  answer next to ones that do, a full disk, old file dates, signals, unusable settings), plus the whole VM-side start-up run in a temp folder.
  Needs bash, so it runs on Linux or WSL and is skipped elsewhere (native Windows, macOS).
- `tests/test_launch.py`: the launcher against a fake `colab` CLI wrapped like a shell wrapper would be: hung `exec`
  and hung `new` are killed with their whole process tree; a hung `exec`, failed uploads, an unarmed guard, Ctrl-C
  and a closed output pipe do not leave the VM up; a VM that may not be the launcher's own is reported and not
  stopped; a session name that another launch takes over never gets the guard; an existing session name, an old CLI and
  an unreadable session list are refused; no secret is ever uploaded. The storage check and `fetch` run against
  a small HTTP server on localhost.

## License

MIT. Not affiliated with Google or Colab.
