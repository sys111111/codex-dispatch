#!/usr/bin/env python3
"""End-to-end checks for cx.py against the real Codex CLI. Rerun after upgrading Codex.

Runs small low-effort tasks in a temporary directory: schema report, tail, resume, diff,
timeout, stop, re-attach after the dispatcher dies, and git worktree. Takes a few minutes
and spends real Codex tokens.
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CX = str(Path(__file__).resolve().parent / "cx.py")


class Fail(Exception):
    pass


class Suite:
    def __init__(self, tmp, effort):
        self.tmp = tmp
        self.effort = effort
        self.root = str(tmp / "ledger")
        self.env = dict(os.environ, CODEX_DISPATCH_WORKTREES=str(tmp / "worktrees"))

    def cx(self, *args, expect=None):
        r = subprocess.run([sys.executable, CX, "--root", self.root, *args],
                           capture_output=True, text=True, env=self.env)
        if expect is not None and r.returncode != expect:
            raise Fail(f"cx {' '.join(args[:2])} exited {r.returncode}, expected {expect}\n{r.stdout[-600:]}{r.stderr[-600:]}")
        return r.returncode, r.stdout

    def popen(self, *args):
        return subprocess.Popen([sys.executable, CX, "--root", self.root, *args],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=self.env)

    def start(self, task, cwd, prompt, *extra, expect=0):
        return self.cx("start", task, "--cwd", str(cwd), "--effort", self.effort, "--prompt", prompt, *extra,
                       expect=expect)

    def dir(self, name):
        d = self.tmp / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    def events(self, task):
        return Path(self.root) / "tasks" / task / "turn-1.events.jsonl"

    def meta(self, task):
        return json.loads((Path(self.root) / "tasks" / task / "meta.json").read_text())


def result_of(stdout):
    line = next((l for l in stdout.splitlines() if l.startswith("CX_RESULT ")), None)
    if not line:
        raise Fail(f"no CX_RESULT line in output:\n{stdout[-600:]}")
    return json.loads(line[len("CX_RESULT "):])


def wait_for(cond, timeout, what):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return
        time.sleep(1)
    raise Fail(f"timed out waiting for {what}")


def no_process(pattern):
    out = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True).stdout
    left = [l for l in out.splitlines() if l.strip() == pattern]
    if left:
        raise Fail(f"leftover process: {left}")


def command_started(path):
    return path.exists() and '"command_execution"' in path.read_text()


def check(cond, msg):
    if not cond:
        raise Fail(msg)


def case_basic(s):
    d = s.dir("basic")
    _, out = s.start("basic", d, "Create a file note.txt whose only line is the word alpha, with no punctuation. "
                                 "Verify it with cat note.txt.")
    r = result_of(out)
    check(r["status"] == "complete" and r["report_status"] == "done", f"status {r['status']}/{r['report_status']}")
    check((d / "note.txt").read_text().strip() == "alpha", "note.txt does not contain alpha")
    check(r["thread_id"], "no thread id recorded")


def case_tail(s):
    _, out = s.cx("tail", "basic", "-n", "4", expect=0)
    check("turn completed" in out and "CX_RESULT " in out, f"tail output incomplete:\n{out}")


def case_resume(s):
    thread = s.meta("basic")["thread_id"]
    _, out = s.cx("resume", "basic", "--effort", s.effort, "--prompt",
                  "Append a second line to note.txt containing the word beta, with no punctuation. "
                  "Verify it with cat note.txt.", expect=0)
    r = result_of(out)
    check(r["thread_id"] == thread and r["turn"] == 2, "resume did not continue the same thread")
    check(r["report_status"] == "done", f"resume reported {r['report_status']}: {r['result']}")
    lines = (s.tmp / "basic" / "note.txt").read_text().split()
    check(lines == ["alpha", "beta"], f"note.txt is {lines}")


def case_add_dir(s):
    d, extra = s.dir("adddir"), s.dir("extra")
    s.start("adddir", d, f"Create {extra}/one.txt containing the word one. Verify with cat.", "--add-dir", str(extra),
            expect=0)
    _, out = s.cx("resume", "adddir", "--effort", s.effort, "--prompt",
                  f"Now create {extra}/two.txt containing the word two. Verify with cat.", expect=0)
    check((extra / "one.txt").exists() and (extra / "two.txt").exists(),
          f"--add-dir not writable on start or resume: {result_of(out)['result']}")


def case_diff_plain(s):
    _, out = s.cx("diff", "basic", expect=0)
    check("note.txt" in out, f"diff did not list note.txt:\n{out}")


def case_timeout(s):
    d = s.dir("misc")
    _, out = s.start("timeout", d, "Run the shell command: sleep 61. After it finishes, reply DONE.",
                     "--sandbox", "read-only", "--schema", "none", "--timeout", "25", expect=3)
    check(result_of(out)["status"] == "timeout", "status is not timeout")
    time.sleep(1)
    no_process("sleep 61")


def case_stop(s):
    d = s.dir("misc")
    p = s.popen("start", "stop", "--cwd", str(d), "--effort", s.effort, "--sandbox", "read-only", "--schema", "none",
                "--prompt", "Run the shell command: sleep 62. After it finishes, reply DONE.")
    wait_for(lambda: command_started(s.events("stop")), 120, "the stop task to start its command")
    code, out = s.cx("stop", "stop")
    check(code == 4 and out.count("CX_RESULT ") == 1, f"stop exited {code} with output:\n{out}")
    check(p.wait(timeout=30) == 4, "dispatcher did not exit 4")
    no_process("sleep 62")


def case_detach(s):
    d = s.dir("misc")
    p = s.popen("start", "detach", "--cwd", str(d), "--effort", s.effort, "--sandbox", "read-only", "--schema", "none",
                "--prompt", "Run the shell command: sleep 15. After it finishes, reply with exactly: DETACH-OK")
    wait_for(lambda: command_started(s.events("detach")), 120, "the detach task to start its command")
    p.send_signal(signal.SIGTERM)
    p.wait(timeout=10)
    _, out = s.cx("status", "detach", "--json", expect=0)
    check(json.loads(out)[0]["status"] == "running (detached)", f"status after dispatcher death: {out}")
    _, out = s.cx("wait", "detach", expect=0)
    r = result_of(out)
    check(r["status"] == "complete" and "DETACH-OK" in str(r["result"]), f"wait result: {r['status']} {r['result']}")


def case_worktree(s):
    repo = s.dir("repo")
    g = ["git", "-c", "user.name=cx-selftest", "-c", "user.email=cx@localhost"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "a.txt").write_text("one\n")
    subprocess.run(g + ["add", "a.txt"], cwd=repo, check=True)
    subprocess.run(g + ["commit", "-qm", "init"], cwd=repo, check=True)
    _, out = s.start("wt", repo, "Change a.txt so its only line is: two. Do not commit.", "--worktree", expect=0)
    r = result_of(out)
    wt = Path(s.meta("wt")["worktree"]["path"])
    check(r["worktree_branch"] == "codex/wt", "no worktree branch in result")
    check((repo / "a.txt").read_text() == "one\n", "main checkout was modified")
    check((wt / "a.txt").read_text().strip() == "two", "worktree a.txt was not changed")
    _, out = s.cx("diff", "wt", expect=0)
    check("a.txt" in out, f"diff did not show a.txt:\n{out}")
    s.cx("clean", "wt", expect=2)  # refuses while changes are uncommitted
    subprocess.run(g + ["commit", "-qam", "codex change"], cwd=wt, check=True)
    s.cx("clean", "wt", expect=0)
    check(not wt.exists(), "worktree still exists after clean")
    log = subprocess.run(["git", "log", "--oneline", "codex/wt"], cwd=repo, capture_output=True, text=True).stdout
    check("codex change" in log, "branch lost the commit")


def case_network(s):
    d = s.dir("net")
    _, out = s.start("net", d, "Run exactly once: curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "
                     "https://example.com ; reply with only its stdout, or FAILED: <stderr>.",
                     "--network", "--schema", "none", expect=0)
    check("200" in str(result_of(out)["result"]), f"network result: {result_of(out)['result']}")


CASES = [("basic", case_basic), ("tail", case_tail), ("resume", case_resume), ("diff", case_diff_plain),
         ("add-dir", case_add_dir),
         ("timeout", case_timeout), ("stop", case_stop), ("detach", case_detach), ("worktree", case_worktree)]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", nargs="+", help="run these cases (basic must precede tail/resume/diff)")
    ap.add_argument("--with-network", action="store_true", help="also check --network (needs internet)")
    ap.add_argument("--effort", default="low")
    ap.add_argument("--keep", action="store_true", help="keep the temporary directory")
    args = ap.parse_args()

    cases = CASES + ([("network", case_network)] if args.with_network else [])
    if args.only:
        cases = [c for c in cases if c[0] in args.only]
    tmp = Path(tempfile.mkdtemp(prefix="cx-selftest-")).resolve()
    suite = Suite(tmp, args.effort)
    failed = []
    print(f"cx selftest in {tmp}", flush=True)
    for name, fn in cases:
        t0 = time.time()
        try:
            fn(suite)
            print(f"PASS {name} ({time.time() - t0:.0f}s)", flush=True)
        except Exception as e:  # report every case, keep going
            failed.append(name)
            print(f"FAIL {name} ({time.time() - t0:.0f}s): {e}", flush=True)
    print(f"{len(cases) - len(failed)}/{len(cases)} passed" + (f"; failed: {', '.join(failed)}" if failed else ""))
    if args.keep or failed:
        print(f"kept {tmp}")
    else:
        shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
