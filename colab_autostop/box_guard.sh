#!/usr/bin/env bash
# colab-autostop box guard: runs on the Colab VM next to your job and ends the VM by itself.
#
# Every POLL seconds it checks three things, in this order:
#   DONE  - a done marker exists (a file, or a regex in a log file)
#   CAP   - the hard cap since the guard started has passed
#   STUCK - no progress for IDLE seconds. Progress means a file under the watched or result paths was written, or
#           the GPU or the CPU was busy.
# On any of them it packs the result paths into results.tgz, uploads it and status.txt with presigned PUT URLs
# (no long-lived credential on the VM), then asks the Colab runtime manager to release the VM, the same request
# google.colab.runtime.unassign() sends. The laptop does not need to be on for any of this.
# status.txt starts with one line for the end state. If anything is wrong with the results (a path that does not
# exist, a failed tar, a failed upload), an INCOMPLETE line follows for each problem.
# CAP limits the run, not the packing and the uploads after it: see AUTOSTOP_PACK_TIMEOUT_SEC and put() below.
#
# Usage: box_guard.sh [ENV_FILE]
# Settings come from the environment, or from ENV_FILE (shell code) if given. Lists are space separated. Times and
# counts are whole numbers. Paths are absolute, without wildcards, "." or ".." parts and double slashes. The guard does
# not arm on a value it cannot use.
#   AUTOSTOP_DIR              guard state, logs and the packed archive (default /content/autostop; never watched,
#                             never packed except for guard.log). Must be on the VM's own disk: the guard has no time
#                             limit for its own files.
#   AUTOSTOP_WATCH            paths whose file writes count as progress (default /content). AUTOSTOP_RESULTS and
#                             AUTOSTOP_DONE_LOG always count too, unless they are ignored. A listed path that is
#                             a symlink is followed; symlinks deeper in the tree are not.
#   AUTOSTOP_IGNORE           paths that do not count, with everything below them (default: Colab's own housekeeping
#                             dirs and /content/drive). A path below one counts only if AUTOSTOP_WATCH lists it.
#   AUTOSTOP_IDLE_MIN         minutes without progress before STUCK (default 20; AUTOSTOP_IDLE_SEC overrides)
#   AUTOSTOP_CAP_MIN          hard cap in minutes (default 720; AUTOSTOP_CAP_SEC overrides)
#   AUTOSTOP_POLL_SEC         check interval (default 30)
#   AUTOSTOP_GPU_BUSY_PCT     GPU utilization at or above this counts as progress (default 5; 101 turns it off)
#   AUTOSTOP_JOB_PID_FILE     file holding the pid of the job's session leader (default AUTOSTOP_DIR/job.pid; the
#                             launcher writes it). Without it, CPU is not used as a progress signal.
#   AUTOSTOP_CPU_BUSY_PCT     CPU used by the job's own processes (its session), in % of one core averaged over a
#                             poll, at or above this counts as progress (default 30; "off" turns it off). Only the
#                             job counts: an idle Colab VM's own services use 17-29 % of a core with spikes above.
#   AUTOSTOP_JOB_IS_NEW       1: the job starts after the guard, in a session of its own (the launcher sets this): all its
#                             CPU use counts, and it is paused before its results are packed.
#                             Without it, what the job used before the guard first saw it does not count.
#   AUTOSTOP_DONE_FILE        DONE when any of these files exists; if one holds just a number, it is reported as
#                             the exit code
#   AUTOSTOP_DONE_LOG/_REGEX  DONE when the extended regex matches a line of this log file
#   AUTOSTOP_RESULTS          paths packed into results.tgz, not in AUTOSTOP_DIR (the guard log is always added)
#   AUTOSTOP_PUT_RESULTS_URL_FILE / AUTOSTOP_PUT_STATUS_URL_FILE
#                             files holding the presigned PUT URLs (default AUTOSTOP_DIR/put_results.url and
#                             put_status.url); if neither exists, nothing is uploaded and the VM is still released
#   AUTOSTOP_UPLOAD_RETRIES   tries per upload (default 5), AUTOSTOP_RETRY_SLEEP_SEC between tries (default 20)
#   AUTOSTOP_FALLBACK_WAIT_MIN  if tar fails (also when a file changed while it was packed) or an upload fails, or a
#                             DONE job (exit code 0 or unknown) left a result path missing, wait this long before
#                             releasing anyway, so someone can still `colab download` from the VM (default 45;
#                             AUTOSTOP_FALLBACK_WAIT_SEC overrides)
#   AUTOSTOP_RUNTIME_ADDR     runtime manager address (default: $TBE_RUNTIME_ADDR, set by Colab)
#   AUTOSTOP_RELEASE_TRIES    release attempts before giving up (default 30), AUTOSTOP_RELEASE_RETRY_SEC apart
#                             (default 60)
#   AUTOSTOP_PROBE_TIMEOUT_SEC  time limit for each check, separately for each path in the lists (default 60)
#   AUTOSTOP_PACK_TIMEOUT_SEC   time limit for packing the results (default 3600)
set -u
if [ -n "${1:-}" ]; then  # the NUL at the end tells a whole file from one that stopped answering halfway
  if ! IFS= read -r -d '' -t 20 settings < <(cat "$1" && printf '\0') || ! eval "$settings"; then
    echo "box_guard: cannot read $1" >&2; exit 1
  fi
fi

# The folder the guard was started in may be on a network mount. If that stopped answering, every command would hang.
cd / && unset OLDPWD

secs() {  # secs <seconds> <minutes>: the first if set, else the second in seconds (unusable input is passed on)
  if [ -n "$1" ]; then echo "$1"; elif [[ $2 =~ ^[0-9]+$ ]]; then echo $((10#$2 * 60)); else echo "$2 min"; fi
}

DIR=${AUTOSTOP_DIR:-/content/autostop}
WATCH=${AUTOSTOP_WATCH:-/content}
IGNORE=${AUTOSTOP_IGNORE:-/content/.config /content/drive /content/sample_data}
IDLE_SEC=$(secs "${AUTOSTOP_IDLE_SEC:-}" "${AUTOSTOP_IDLE_MIN:-20}")
CAP_SEC=$(secs "${AUTOSTOP_CAP_SEC:-}" "${AUTOSTOP_CAP_MIN:-720}")
POLL=${AUTOSTOP_POLL_SEC:-30}
GPU_BUSY=${AUTOSTOP_GPU_BUSY_PCT:-5}
CPU_BUSY=${AUTOSTOP_CPU_BUSY_PCT:-30}
PROC_DIR=${AUTOSTOP_PROC_DIR:-/proc}
CLK_TCK=${AUTOSTOP_CLK_TCK:-$(getconf CLK_TCK 2>/dev/null || echo 100)}
DONE_FILES=${AUTOSTOP_DONE_FILE:-}
DONE_LOG=${AUTOSTOP_DONE_LOG:-}
DONE_REGEX=${AUTOSTOP_DONE_REGEX:-}
RESULTS=${AUTOSTOP_RESULTS:-}
PUT_RESULTS=${AUTOSTOP_PUT_RESULTS_URL_FILE:-$DIR/put_results.url}
PUT_STATUS=${AUTOSTOP_PUT_STATUS_URL_FILE:-$DIR/put_status.url}
RETRIES=${AUTOSTOP_UPLOAD_RETRIES:-5}
RETRY_SLEEP=${AUTOSTOP_RETRY_SLEEP_SEC:-20}
FALLBACK_SEC=$(secs "${AUTOSTOP_FALLBACK_WAIT_SEC:-}" "${AUTOSTOP_FALLBACK_WAIT_MIN:-45}")
RUNTIME_ADDR=${AUTOSTOP_RUNTIME_ADDR:-${TBE_RUNTIME_ADDR:-}}
RELEASE_TRIES=${AUTOSTOP_RELEASE_TRIES:-30}
RELEASE_RETRY_SEC=${AUTOSTOP_RELEASE_RETRY_SEC:-60}
PROBE_SEC=${AUTOSTOP_PROBE_TIMEOUT_SEC:-60}
PACK_SEC=${AUTOSTOP_PACK_TIMEOUT_SEC:-3600}

[[ $DIR == /* ]] || { echo "box_guard: AUTOSTOP_DIR=[$DIR] is not an absolute path; guard not armed" >&2; exit 1; }
mkdir -p "$DIR" || exit 1
REAL_DIR=$(cd "$DIR" && pwd -P)
LOG=$DIR/guard.log
ARCHIVE=$DIR/results.tgz
STATUS=$DIR/status.txt
say() { echo "[$(date -u +%FT%TZ)] $*" >> "$LOG"; }
# Everything that touches a path from the settings gets a time limit, and so does nvidia-smi: a network mount or a
# wedged GPU can hang, and one hung probe would freeze the loop before STUCK or CAP could fire. The answers are read
# with `read -t`, because a process stuck inside the kernel does not even die from SIGKILL. Each path is a probe of its
# own, so that one that hangs hides nothing about the others.
limit() { local s=$1; shift; if command -v timeout > /dev/null; then timeout -k 10 "$s" "$@"; else "$@"; fi; }

release() {  # release <why>; never returns. Keeps trying for a while: a VM left up bills by the hour.
  local i code
  say "releasing VM ($1)"
  for i in $(seq 1 "$RELEASE_TRIES"); do
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 60 -X POST "http://$RUNTIME_ADDR/unassign")
    say "unassign http $code (try $i of $RELEASE_TRIES)"
    case $code in 2??) exit 0 ;; esac
    if [ "$i" = 1 ] && command -v python3 > /dev/null; then  # Colab's own wrapper around the same request
      if limit 60 python3 -c "from google.colab import runtime; runtime.unassign()" >> "$LOG" 2>&1; then
        say "runtime.unassign() returned"; exit 0
      fi
    fi
    [ "$i" -lt "$RELEASE_TRIES" ] && sleep "$RELEASE_RETRY_SEC"
  done
  say "could not release the VM; it stays up until Colab reclaims it"
  exit 2
}

url_in() {  # url_in <file>: sets url to its first line, to "none" without such a file, to nothing if it hangs
  read -r -t "$PROBE_SEC" url < <(if [ -f "$1" ]; then cat "$1"; echo; else echo none; fi) || url=
}
put() {  # put <file> <url>; gives up on a stalled transfer, not on a slow one
  local i code
  case $2 in none | '') say "no URL to upload $(basename "$1") to"; return 1 ;; esac
  for i in $(seq 1 "$RETRIES"); do
    code=$(curl -s --path-as-is -o /dev/null -w '%{http_code}' --speed-limit 10000 --speed-time 300 --max-time 43200 \
           -T "$1" "$2")
    case $code in 2??) return 0 ;; esac
    say "upload of $(basename "$1") failed (http $code), try $i of $RETRIES"
    [ "$i" -lt "$RETRIES" ] && sleep "$RETRY_SLEEP"
  done
  return 1
}

notes=()    # what is wrong with the results; one INCOMPLETE line each in status.txt
keep=0      # 1: keep the VM for FALLBACK_SEC before releasing it
missing=0   # 1: a result path does not exist
below() { [[ ${1%/}/ == "${2%/}"/* ]]; }  # below <path> <folder>: the folder itself or anything in it
look() {  # look <path>: prints what it is (missing, file, link to a file or dirlink) and the path it leads to
  if [ ! -e "$1" ]; then echo missing; return; fi
  if [ ! -L "$1" ]; then echo -n "file "; elif [ -d "$1" ]; then echo -n "dirlink "; else echo -n "link "; fi
  readlink -f "$1"
}
pack() {  # results that exist + the guard log; after a tar failure, whatever is in the archive is still sent
  local p kind real rc err what=() skip=(--exclude="$DIR" --exclude="$REAL_DIR")
  # Never pack the guard dir itself (upload URLs, the archive being written); guard.log goes in at the top level.
  for p in $RESULTS; do
    [ "$p" = / ] || p=${p%/}
    read -r -t "$PROBE_SEC" kind real < <(look "$p") || kind=  # on a timeout, half an answer can be there
    case $kind in
      missing) missing=1; notes+=("missing results: $p"); say "result path does not exist: $p"; continue ;;
      '') keep=1; notes+=("not packed: $p did not answer within ${PROBE_SEC}s"); say "${notes[-1]}"; continue ;;
    esac
    if below "$real" "$REAL_DIR"; then
      keep=1; notes+=("not packed: $p is in the guard's own folder"); say "${notes[-1]}"
      continue
    fi
    # A folder behind a link is packed under the link's name (--transform drops the /. again), a file as a link plus
    # the file it points to.
    case $kind in dirlink) p=$p/. ;; link) what+=("$real") ;; esac
    what+=("$p")
    ! below "$REAL_DIR" "$real" || skip+=(--exclude="$p${REAL_DIR#"${real%/}"}")
  done
  # Write through stdout: GNU tar reads "C:/x" in -f as a remote host, and stdout works with every tar.
  for ARCHIVE in "$ARCHIVE" "/dev/shm/colab-autostop-results.$$"; do  # in memory when the disk is full
    rc=; err=
    [ "$ARCHIVE" = "$DIR/results.tgz" ] || head -c 8192 /dev/zero > "/dev/shm/colab-autostop-status.$$"  # room for it
    read -r -t $((10#$PACK_SEC + 20)) rc err < <(
      err=$(exec 2>&1
        limit "$PACK_SEC" tar czf - --transform='s,/\./,/,S' "${skip[@]}" ${what[@]+"${what[@]}"} -C "$DIR" guard.log \
          > "$ARCHIVE")
      rc=$?; err=$(printf %s "$err" | tail -c 2000)
      echo "$rc ${err//$'\n'/; }")
    [[ $err == *"No space left"* ]] || break
  done
  # Exit code 1 counts too: a file that changed while tar read it may be useless.
  if [ "$rc" != 0 ] || [ ! -s "$ARCHIVE" ]; then
    if [ -n "$rc" ]; then rc="tar exit code $rc"; else rc="tar did not end"; fi
    keep=1; notes+=("the archive is damaged or not complete: $rc, ${err##*; }")
    say "${notes[-1]}"
  fi
  [ -s "$ARCHIVE" ] || limit 600 tar czf - -C "$DIR" guard.log 2> /dev/null > "$ARCHIVE"
}

put_status() {  # put_status <first line>; on a full disk the file goes to memory instead
  local f=$STATUS text n
  text=$(
    echo "$1"
    for n in ${notes[@]+"${notes[@]}"} ${unsent:+"$unsent"}; do echo "INCOMPLETE: $n"; done
    [ "$keep$unsent" = 0 ] || echo "VM kept until about $(date -u -d "+$((end - SECONDS)) seconds" +%FT%TZ) for a manual download"
  )
  if ! { echo "$text" > "$f"; } 2>/dev/null; then
    f=/dev/shm/colab-autostop-status.$$
    echo "$text" > "$f"
  fi
  put "$f" "$status_url"
}

upload() {  # upload <first status line>: the archive once, then the status, so that fetch never waits for a finished run
  unsent=
  [ "$sent" = 1 ] || put "$ARCHIVE" "$results_url" && sent=1 || unsent="results not uploaded: no URL, or every try failed"
  [ -z "$first" ] || end=$((SECONDS + 10#$FALLBACK_SEC))  # not earlier: the first upload can take hours
  put_status "$1" && [ -z "$unsent" ]
}

finish() {  # finish <STATE> <reason>; never returns
  local state=$1 reason=$2 code job_code=0 line sid end sent=0 first=1 unsent url results_url status_url
  exit_code
  if [ -n "$code" ]; then reason="$reason, exit code $code"; job_code=$code; fi
  say "$state: $reason"
  line="$state $(date -u +%FT%TZ) $reason"
  # The run is over: nothing may change under tar. A stopped process, unlike a killed one, leaves its files as they are.
  # Only a job of the launcher, which gets a session of its own: another job.pid could be that of this guard's session.
  if [ "${AUTOSTOP_JOB_IS_NEW:-}" = 1 ] && read -r -t "$PROBE_SEC" sid _ < <(job_ticks) && [ "$sid" -gt 1 ]; then
    pkill -STOP -s "$sid" && sleep 1
  fi
  pack
  url_in "$PUT_RESULTS"; results_url=$url
  url_in "$PUT_STATUS"; status_url=$url
  if [ "$results_url $status_url" = "none none" ]; then release "$state, no upload configured"; fi
  # A job that crashed or hung usually lacks some output, and waiting for that only costs money. A job that says it
  # succeeded without leaving its results points to a wrong path, and the results may still be on the disk.
  [ "$missing" = 1 ] && [ "$state" = DONE ] && [ "$job_code" = 0 ] && keep=1
  if [ ! -s "$ARCHIVE" ]; then
    keep=1; sent=1; notes+=("results not uploaded: the archive could not be built")
    say "$state: could not build the archive; not uploading an empty one"
  fi
  until upload "$line"; do
    [ -z "$first" ] || end=$((SECONDS + 10#$FALLBACK_SEC))
    first=; RETRIES=1  # from now on this loop does the retrying, and a try that stalls cannot run far past the end
    [ "$SECONDS" -lt "$end" ] || release "$state, upload failed"
    say "$state: upload failed; keeping the VM for $((end - SECONDS)) s more and trying again"
    sleep "$RETRY_SLEEP"
  done
  say "$state: results and status uploaded"
  [ "$keep" = 1 ] || release "$state, uploaded"
  say "$state: results incomplete; keeping the VM $((end - SECONDS)) s for a manual download, then releasing"
  while [ "$SECONDS" -lt "$end" ]; do sleep $((end - SECONDS)); done  # a stray signal can kill the sleep
  release "$state, results incomplete"
}

is_done() {
  local f
  for f in $DONE_FILES; do
    read -r -t "$PROBE_SEC" _ < <([ -f "$f" ] && echo yes) && return
  done
  [ -n "$DONE_LOG" ] && [ -n "$DONE_REGEX" ] && read -r -t "$PROBE_SEC" _ < <(
    limit "$PROBE_SEC" grep -Eq -- "$DONE_REGEX" "$DONE_LOG" 2>/dev/null && echo yes)
}
exit_code() {  # sets code to the number in the first marker that holds just that, or to nothing
  local f
  for f in $DONE_FILES; do
    read -r -t "$PROBE_SEC" code < <([ -f "$f" ] && tr -d ' \t\r\n' < "$f" && echo) || code=
    [[ $code =~ ^-?[0-9]+$ ]] && return
  done
  code=
}

gpu_util() {  # highest utilization over all GPUs; 0 without a GPU or when nvidia-smi hangs
  local top=
  if command -v nvidia-smi > /dev/null 2>&1; then
    read -r -t "$PROBE_SEC" top < <(
      limit "$PROBE_SEC" nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits 2>/dev/null \
        | tr -dc '0-9\n' | sort -n | tail -n 1)
  fi
  echo "${top:-0}"
}

JOB_PID_FILE=${AUTOSTOP_JOB_PID_FILE:-$DIR/job.pid}
job_ticks() {  # the job's session, and the CPU ticks (user + system, own + reaped children) of every process in it
  local sid
  [ -r "$JOB_PID_FILE" ] || return 1
  sid=$(tr -dc '0-9' < "$JOB_PID_FILE" 2>/dev/null)
  [ -n "$sid" ] || return 1
  # /proc/<pid>/stat: after the last ") " the fields are state ppid pgrp session ... utime(12) stime cutime cstime
  cat "$PROC_DIR"/[0-9]*/stat 2>/dev/null \
    | awk -v sid="$sid" '{ sub(/^.*\) /, ""); if ($4 == sid) t += $12 + $13 + $14 + $15 } END { print sid, t + 0 }'
}
cpu_prev_sid=; cpu_prev_ticks=; cpu_prev_ns=0  # the first reading of each session is only where counting starts
cpu_util() {  # sets cpu = the job's CPU use since the last call, in % of one core (no subshell: keeps the state)
  local sid ticks ns
  cpu=0
  [ "$CPU_BUSY" = off ] && return
  read -r -t "$PROBE_SEC" sid ticks < <(job_ticks) || return  # the next reading then covers this time too
  ns=$(date +%s%N)
  [ "$sid" = "${cpu_prev_sid:-$sid}" ] || cpu_prev_ticks=
  if [ -n "$cpu_prev_ticks" ] && [ "$ns" -gt "$cpu_prev_ns" ] && [ "$ticks" -ge "$cpu_prev_ticks" ]; then
    cpu=$(( (ticks - cpu_prev_ticks) * 100 * 1000000000 / (CLK_TCK * (ns - cpu_prev_ns)) ))
  fi
  cpu_prev_sid=$sid; cpu_prev_ticks=$ticks; cpu_prev_ns=$ns
}

# find arguments: prune the guard's own dir and the ignored paths, then look for any file newer than the stamp.
# -cnewer catches files written with an old modification time (cp -p, rsync -a, tar, unzip).
# The paths are compared as text, so the ignored ones are listed as written and resolved, and find gets resolved ones.
IGNORED=("$DIR" "$REAL_DIR")
for p in $IGNORE; do
  IGNORED+=("${p%/}")
  IFS= read -r -t 10 p < <(readlink -m "$p") && IGNORED+=("$p")
done
PRUNE=(-false)
for p in "${IGNORED[@]}"; do PRUNE+=(-o -path "$p"); done
ignored() {  # ignored <path> [<folder>]: the path is below an ignored one (count only ignored ones below <folder>)
  local i
  for i in "${IGNORED[@]}"; do below "$1" "$i" && below "$i" "${2:-/}" && return 0; done
  return 1
}
scan() {  # scan <stamp> <path>: prints one changed file, if any
  # A file dated in the future is newer than any stamp: it counts when it is written (its ctime), and once more when
  # the clock reaches its date
  local until=()
  [ -e "$1.next" ] && until=(! -newer "$1.next")  # missing when the disk is full
  limit "$PROBE_SEC" find "$2" \( "${PRUNE[@]}" \) -prune \
    -o -type f \( -newer "$1" "${until[@]}" -o -cnewer "$1" \) -print -quit 2>/dev/null
}
scan_result() {  # the same for a result path or --done-log, where --ignore wins, also for the path a link leads to
  local real
  ! ignored "$2" || return  # by its text first: an ignored path may be on a mount that hangs
  real=$(readlink -m "$2")
  ignored "$real" || scan "$1" "$real"
}
moved_since() {  # moved_since <stamp>: sets moved to one changed file, or to nothing
  local p
  moved=
  for p in $WATCH; do
    IFS= read -r -t "$PROBE_SEC" moved < <(scan "$1" "$(readlink -m "$p")"); [ -z "$moved" ] || return
  done
  for p in $RESULTS $DONE_LOG; do
    IFS= read -r -t "$PROBE_SEC" moved < <(scan_result "$1" "$p"); [ -z "$moved" ] || return
  done
}
uncounted() {  # uncounted <result path>: succeeds if it is ignored and not listed in WATCH either
  local real w
  real=$(readlink -m "$1")
  ignored "$1" || ignored "$real" || return
  for w in $WATCH; do
    w=$(readlink -m "$w")
    below "$real" "$w" && ! ignored "$real" "$w" && return 1
  done
  return 0
}
own() {  # own <result path>: it is in the guard's own folder, by its name (tar goes by that) or where it leads to
  below "$1" "$DIR" || below "$1" "$REAL_DIR" || below "$(readlink -m "$1")" "$REAL_DIR"
}

[ -n "$RUNTIME_ADDR" ] || { say "TBE_RUNTIME_ADDR is not set (not a Colab VM?); guard not armed"; exit 1; }
command -v curl > /dev/null || { say "curl not found; guard not armed"; exit 1; }
bad=
want() { [[ $2 =~ $3 ]] || bad="$bad $1=[$2]"; }  # want <name> <value> <regex>
whole='^[0-9]{1,12}$' positive='^0*[1-9][0-9]{0,11}$' positive_dec='^([0-9]*[1-9][0-9]*(\.[0-9]+)?|0+\.[0-9]*[1-9][0-9]*)$'
want IDLE_SEC "$IDLE_SEC" "$positive"
want CAP_SEC "$CAP_SEC" "$positive"
want POLL_SEC "$POLL" "$positive_dec"
want PROBE_TIMEOUT_SEC "$PROBE_SEC" "$positive_dec"
want GPU_BUSY_PCT "$GPU_BUSY" "$whole"
want CPU_BUSY_PCT "$CPU_BUSY" '^([0-9]{1,12}|off)$'
want CLK_TCK "$CLK_TCK" "$positive"
want UPLOAD_RETRIES "$RETRIES" "$positive"
want RETRY_SLEEP_SEC "$RETRY_SLEEP" '^[0-9]+(\.[0-9]+)?$'
want FALLBACK_WAIT_SEC "$FALLBACK_SEC" "$whole"
want RELEASE_TRIES "$RELEASE_TRIES" "$positive"
want RELEASE_RETRY_SEC "$RELEASE_RETRY_SEC" '^[0-9]+(\.[0-9]+)?$'
want PACK_TIMEOUT_SEC "$PACK_SEC" '^0*[1-9][0-9]{0,8}$'
# Wildcards would match other files than the ones that were meant. Other spellings of a path ("//", "/./", "/../") would
# get past the comparisons above and past tar's exclusions, which go by the text.
odd='[[*?\]|//|(^|[/[:space:]])\.\.?([/[:space:]]|$)'
path() { ! [[ $2 =~ $odd ]] || bad="$bad $1=[$2]"; }  # path <name> <value>
paths() { if [[ $2 =~ (^|[[:space:]])[^/[:space:]] ]]; then bad="$bad $1=[$2]"; else path "$@"; fi; }  # for lists
path DIR "$DIR"
[ -n "$bad" ] || path DIR "$REAL_DIR"
paths WATCH "$WATCH"
paths IGNORE "$IGNORE"
paths DONE_FILE "$DONE_FILES"
path DONE_LOG "$DONE_LOG"
want DONE_LOG "$DONE_LOG" '^(/|$)'
grep -Eq -- "$DONE_REGEX" /dev/null 2> /dev/null; [ $? -lt 2 ] || bad="$bad DONE_REGEX=[$DONE_REGEX]"
paths RESULTS "$RESULTS"
want JOB_PID_FILE "$JOB_PID_FILE" '^/'
want PUT_RESULTS_URL_FILE "$PUT_RESULTS" '^/'
want PUT_STATUS_URL_FILE "$PUT_STATUS" '^/'
if [ -z "$bad" ]; then
  for p in $RESULTS; do
    read -r -t 10 p < <(own "$p" && echo "$p") && bad=" RESULTS=[$p] (in the guard's own folder)" && break
  done
fi
if [ -n "$bad" ]; then
  say "unusable setting(s):$bad; guard not armed"
  echo "box_guard: unusable setting(s):$bad; guard not armed" >&2
  exit 1
fi
# `pkill bash` in a job must not take the guard down with it: note the signal and carry on.
for sig in TERM INT HUP; do
  # shellcheck disable=SC2064
  trap "say 'got SIG$sig; still guarding'" "$sig"
done
echo $$ > "$DIR/guard.pid"
if [ "${AUTOSTOP_JOB_IS_NEW:-}" = 1 ]; then cpu_prev_ticks=0; cpu_prev_ns=$(date +%s%N); else cpu_util; fi
cpu_busy_txt=${CPU_BUSY}%; [ "$CPU_BUSY" = off ] && cpu_busy_txt=off
say "armed: idle ${IDLE_SEC}s, cap ${CAP_SEC}s, poll ${POLL}s, gpu busy ${GPU_BUSY}%, cpu busy ${cpu_busy_txt}," \
    "watch [$WATCH], done files [$DONE_FILES]"

start=$SECONDS; last_move=$SECONDS
touch "$DIR/.stamp"
for p in $RESULTS $DONE_LOG; do
  read -r -t "$PROBE_SEC" p < <(uncounted "$p" && echo "$p") || continue
  note="note: writes to $p do not count as progress (ignored folder); list it in AUTOSTOP_WATCH if they should"
  say "$note"
  echo "box_guard: $note" >&2
done
while true; do
  left=$((start + 10#$CAP_SEC - SECONDS)); [ "$left" -gt 0 ] || left=0  # do not sleep past the cap
  if [ "${POLL%.*}" -lt "$left" ]; then sleep "$POLL"; else sleep "$left"; fi
  if is_done; then finish DONE "done marker found"; fi
  if [ $((SECONDS - start)) -ge "$CAP_SEC" ]; then finish CAP "hard cap of ${CAP_SEC}s reached"; fi
  now=$SECONDS  # STUCK goes by this moment: time spent waiting for a check that hangs is not idle time
  touch "$DIR/.stamp.next"
  moved_since "$DIR/.stamp"
  mv -f "$DIR/.stamp.next" "$DIR/.stamp"
  gpu=$(gpu_util)
  cpu_util
  polls=$((${polls:-0} + 1))
  if [ $((polls % 10)) = 1 ]; then  # a reading now and then, to tune the thresholds afterwards
    cpu_txt="${cpu}% of one core"; [ "$CPU_BUSY" = off ] && cpu_txt=off
    say "poll $polls: file written: $([ -n "$moved" ] && echo yes || echo no), gpu ${gpu}%," \
        "cpu ${cpu_txt}, no progress for $((now - last_move))s"
  fi
  if [ -n "$moved" ] || [ "${gpu:-0}" -ge "$GPU_BUSY" ]; then
    last_move=$SECONDS
  elif [ "$CPU_BUSY" != off ] && [ "${cpu:-0}" -ge "$CPU_BUSY" ]; then
    last_move=$SECONDS
  fi
  if [ $((now - last_move)) -ge "$IDLE_SEC" ]; then
    finish STUCK "no file written, GPU and CPU idle for ${IDLE_SEC}s"
  fi
done
