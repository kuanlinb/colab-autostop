"""Fake colab CLI for the launcher tests. Appends each call to $FAKE_COLAB_LOG (JSON lines).

Behaviour comes from environment variables:
  FAKE_COLAB_HANG     subcommand that sleeps for 120 s instead of answering (e.g. "exec")
  FAKE_COLAB_NEW      "ok" (default), "fail", "late" (new fails, but the session is listed anyway), "slow" (assigns
                      after 4 s), or "orphan" (reports success, but the VM is listed as [?])
  FAKE_COLAB_TAKEN    "1": during the uploads another launch takes the name over (endpoint m-s-other), and the VM that
                      had it is listed as [?]
  FAKE_COLAB_ROW      format of the `sessions` output, with {} for the text (default "{}"), for wrappers that change it
  FAKE_COLAB_VERSION  what `version` prints (default "Version: 0.8.1")
  FAKE_COLAB_ARMED    "1" (default): exec prints the armed mark; "0": prints NOT ARMED
  FAKE_COLAB_UPLOADS  directory where uploaded files are copied (named after the remote path)
  FAKE_COLAB_UPLOAD_FAIL  "1": every upload fails
"""
import json, os, shutil, sys, time


def session():
    """[name, endpoint] of the named VM. The state file holds the name, and the endpoint if it is not m-s-NAME."""
    if not os.path.exists(state):
        return ["", ""]
    name, *endpoint = open(state).read().split()
    return [name, endpoint[0] if endpoint else "m-s-" + name]


def add_unnamed(endpoint):
    with open(unnamed, "a") as f:
        f.write(f"[?] {endpoint} | Hardware: CPU | Shape: Standard | Variant: DEFAULT\n")


def row(text):
    print((os.environ.get("FAKE_COLAB_ROW") or "{}").format(text))


args = sys.argv[1:]
cmd = args[0] if args else ""
log = os.environ["FAKE_COLAB_LOG"]
with open(log, "a") as f:
    f.write(json.dumps(args) + "\n")
state = log + ".session"
unnamed = log + ".unnamed"
if os.environ.get("FAKE_COLAB_HANG") == cmd:
    time.sleep(120)
if cmd == "version":
    print(os.environ.get("FAKE_COLAB_VERSION") or "Version: 0.8.1")
elif cmd == "new":
    mode = (os.environ.get("FAKE_COLAB_NEW") or "ok")
    name = args[args.index("-s") + 1]
    if mode == "slow":
        time.sleep(4)
    if mode == "orphan":
        add_unnamed("m-s-new")
    if mode in ("ok", "late", "slow"):
        open(state, "w").write(name)
    if mode not in ("ok", "slow", "orphan"):
        print("Error: assignment failed"); sys.exit(1)
    print(f"[colab] Session '{name}' created")
elif cmd == "sessions":
    if os.path.exists(unnamed):
        for line in open(unnamed):
            row(line.rstrip("\n"))
    if os.path.exists(state):
        row("[{}] {} | Hardware: CPU | Shape: Standard | Variant: DEFAULT".format(*session()))
    elif not os.path.exists(unnamed):
        row("[colab] No active sessions found on server.")
elif cmd == "upload":
    if os.environ.get("FAKE_COLAB_UPLOAD_FAIL") == "1":
        print("Error: 500 Server Error"); sys.exit(1)
    name, endpoint = session()
    if os.environ.get("FAKE_COLAB_TAKEN") == "1" and endpoint != "m-s-other":
        add_unnamed(endpoint)
        open(state, "w").write(f"{name} m-s-other")
    local, remote = args[-2], args[-1]
    up = os.environ.get("FAKE_COLAB_UPLOADS")
    if up:
        shutil.copy(local, os.path.join(up, remote.strip("/").replace("/", "__")))
    print("uploaded")
elif cmd == "exec":
    if (os.environ.get("FAKE_COLAB_ARMED") or "1") == "1":
        print("AUTOSTOP ARMED guard pid 11 job pid 12")
    else:
        print("AUTOSTOP NOT ARMED; job not started. guard.log:\nunusable setting(s): DONE_REGEX=[AUTOSTOP ARMED[]")
elif cmd == "stop":
    name = args[args.index("-s") + 1]
    if name in session():
        os.remove(state)
    elif os.path.exists(unnamed) and f"[?] {name} " in open(unnamed).read():
        lines = [x for x in open(unnamed) if not x.startswith(f"[?] {name} ")]
        open(unnamed, "w").writelines(lines)
    else:
        print(f"[colab] Session '{name}' not found."); sys.exit(1)
    print("[colab] Session terminated.")
