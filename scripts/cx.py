#!/usr/bin/env python3
"""codex-dispatch: run Codex CLI tasks for an Antigravity planner/leader (e.g. Neon) and report progress.

Each task is one persistent Codex thread. `start` opens it and `resume` adds a turn.
Both stream compact progress lines and finish with one `CX_RESULT {json}` line, so the
leader can launch them in the background and act on the exit notification.

Codex writes its --json events straight to a file and runs in its own process group,
so a turn survives this process dying; `wait` re-attaches to it from the files.

Exit codes: 0 complete, 1 failed or lost, 3 timeout, 4 stopped, 2 usage error.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SCHEMA = SKILL_DIR / "references" / "result.schema.json"
CODEX = os.environ.get("CODEX_BIN", "codex")
VERIFIED_CODEX = "0.171.0"
WORKTREE_HOME = Path(os.environ.get("CODEX_DISPATCH_WORKTREES", "~/.codex-dispatch/worktrees")).expanduser()
NETWORK_FLAG = "sandbox_workspace_write.network_access=true"
EXIT = {"complete": 0, "failed": 1, "lost": 1, "timeout": 3, "stopped": 4}
TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SKIP_DIRS = {".git", ".codex-dispatch", "node_modules", "__pycache__", ".venv", "venv"}

REPORT_FOOTER = """

---
Reporting rules (from the dispatcher):
- Your final message must be the JSON report required by the output schema.
- Report only what you actually did and observed. List the commands you actually ran;
  do not claim a check passed unless you ran it.
- If the task conflicts with the code, data or environment, stop that part and explain it
  in `blockers` instead of silently working around it.
"""


def die(msg, code=2):
    print(f"cx: {msg}", file=sys.stderr)
    sys.exit(code)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def git(*args, cwd=None):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        die(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.rstrip("\n")


def in_git(cwd):
    r = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=cwd, capture_output=True, text=True)
    return r.stdout.strip() == "true"


def resolve_root(arg):
    root = Path(arg or os.environ.get("CODEX_DISPATCH_ROOT") or Path.cwd() / ".codex-dispatch").resolve()
    (root / "tasks").mkdir(parents=True, exist_ok=True)
    ignore = root / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n")
    return root


def task_dir(root, task):
    if not TASK_RE.match(task):
        die(f"invalid task id {task!r}: use letters, digits, '.', '_' or '-'")
    return root / "tasks" / task


def load_meta(tdir):
    try:
        return json.loads((tdir / "meta.json").read_text())
    except FileNotFoundError:
        die(f"no task at {tdir}")


def save_meta(tdir, meta):
    tmp = tdir / "meta.json.tmp"
    tmp.write_text(json.dumps(meta, indent=2, ensure_ascii=False))
    os.replace(tmp, tdir / "meta.json")


def pick_turn(meta, n=None):
    if not meta["turns"]:
        die(f"task {meta['task']} has no turns")
    if n and not 1 <= n <= len(meta["turns"]):
        die(f"task {meta['task']} has turns 1..{len(meta['turns'])}")
    return meta["turns"][n - 1] if n else meta["turns"][-1]


def shorten(text, limit=160):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def short_command(cmd):
    m = re.match(r"^/bin/(?:ba|z)?sh -lc (['\"])(.*)\1$", cmd, re.S)
    return shorten(m.group(2) if m else cmd)


def append(path, line):
    if path:
        with open(path, "a") as f:
            f.write(line + "\n")


class Progress:
    """Turns Codex --json events into one-line progress reports, printed and logged."""

    def __init__(self, task, n, t0, log=None, quiet=False):
        self.prefix = f"[{task} t{n}"
        self.t0 = t0
        self.log = log
        self.quiet = quiet
        self.warnings = set()
        self.thread_id = None
        self.outcome = None  # "complete" / "failed" once the turn reports it
        self.usage = None
        self.error = None
        self.last_message = None

    def say(self, text):
        if self.quiet:
            return
        s = int(time.time() - self.t0)
        line = f"{self.prefix} +{s // 60:02d}:{s % 60:02d}] {text}"
        print(line, flush=True)
        append(self.log, line)

    def handle(self, e):
        t = e.get("type")
        if t == "thread.started":
            self.thread_id = e.get("thread_id")
            self.say(f"thread {self.thread_id}")
        elif t == "turn.started":
            self.say("turn started")
        elif t == "turn.completed":
            self.outcome, self.usage = "complete", e.get("usage")
            u = self.usage or {}
            self.say(f"turn completed (tokens in {u.get('input_tokens')}, cached {u.get('cached_input_tokens')}, "
                     f"out {u.get('output_tokens')})")
        elif t == "turn.failed":
            self.outcome, self.error = "failed", e.get("error")
            self.say(f"turn failed: {shorten(json.dumps(self.error, ensure_ascii=False))}")
        elif t == "error":
            self.error = e.get("message")
            self.say(f"error: {shorten(self.error)}")
        elif t in ("item.started", "item.completed"):
            self.handle_item(t == "item.started", e.get("item") or {})

    def handle_item(self, started, item):
        kind = item.get("type")
        if kind == "command_execution":
            code = item.get("exit_code")
            if started:
                self.say(f"$ {short_command(item.get('command', ''))}")
            elif code not in (0, None):
                self.say(f"  exit {code}: {short_command(item.get('command', ''))}")
        elif started:
            if kind == "mcp_tool_call":
                self.say(f"mcp {item.get('server')}.{item.get('tool')}")
            elif kind == "web_search":
                self.say(f"search: {shorten(item.get('query', ''))}")
        elif kind == "agent_message":
            self.last_message = item.get("text")
            self.say(f"msg: {shorten(self.last_message, 200)}")
        elif kind == "file_change":
            changes = item.get("changes") or []
            desc = ", ".join(f"{c.get('kind', '?')} {c.get('path', '?')}" for c in changes) or "file change"
            self.say(f"edit: {shorten(desc)}")
        elif kind == "error":
            msg = item.get("message", "")
            if msg not in self.warnings:
                self.warnings.add(msg)
                self.say(f"warn: {shorten(msg)}")


def iter_events(path):
    if not path.exists():
        return
    with open(path) as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def descendants(pid):
    """PIDs of pid's process tree, snapshot via ps (Codex runs commands in their own process groups)."""
    out = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True).stdout
    children = {}
    for line in out.splitlines():
        p, pp = line.split()
        children.setdefault(int(pp), []).append(int(p))
    found, stack = [], [pid]
    while stack:
        for c in children.get(stack.pop(), []):
            found.append(c)
            stack.append(c)
    return found


def signal_tree(pids, sig):
    groups = set()
    for p in pids:
        try:
            groups.add(os.getpgid(p))
        except (ProcessLookupError, PermissionError):
            pass
    for target, fn in [(g, os.killpg) for g in groups] + [(p, os.kill) for p in pids]:
        try:
            fn(target, sig)
        except (ProcessLookupError, PermissionError):
            pass


def kill_tree(pid, is_alive, grace=10):
    """Stop Codex and everything it started; children outlive Codex otherwise."""
    tree = [pid] + descendants(pid)
    signal_tree(tree, signal.SIGTERM)
    deadline = time.time() + grace
    while time.time() < deadline and (is_alive() or any(alive(p) for p in tree[1:])):
        time.sleep(0.5)
    left = [p for p in tree if alive(p)]
    if left:
        signal_tree(left, signal.SIGKILL)


def follow(tdir, meta, turn, proc=None, timeout=None, quiet_history=False):
    """Tail a turn's events until Codex exits, then record and return the outcome."""
    n = turn["n"]
    events = tdir / turn["events"]
    log = tdir / turn["progress"] if turn.get("progress") else None
    prog = Progress(meta["task"], n, turn["started_ts"], log=log)
    pos, buf, timed_out = 0, "", False

    def drain():
        nonlocal pos, buf
        if not events.exists():
            return
        with open(events) as f:
            f.seek(pos)
            chunk = f.read()
            pos = f.tell()
        buf += chunk
        *lines, buf = buf.split("\n")
        for line in lines:
            if not line.strip():
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            prog.handle(e)
            if prog.thread_id and meta.get("thread_id") != prog.thread_id:
                meta["thread_id"] = prog.thread_id
                save_meta(tdir, meta)

    if quiet_history:  # re-attaching: rebuild state from what already happened without reprinting it
        prog.quiet = True
        drain()
        prog.quiet = False

    # os.kill(pid, 0) succeeds on an unreaped zombie, so our own child is checked with poll().
    is_alive = (lambda: proc.poll() is None) if proc is not None else (lambda: alive(turn["pid"]))
    rc = None
    while True:
        drain()
        if not is_alive():
            drain()
            break
        if timeout and time.time() - turn["started_ts"] > timeout:
            prog.say(f"timeout after {timeout}s, stopping")
            timed_out = True
            kill_tree(turn["pid"], is_alive)
            drain()
            break
        time.sleep(1)
    if proc is not None:
        rc = proc.wait()

    if (tdir / f"turn-{n}.stop").exists():
        status = "stopped"
    elif timed_out:
        status = "timeout"
    elif prog.outcome:
        status = prog.outcome
    elif proc is not None:
        status = "complete" if rc == 0 else "failed"
    else:
        status = "lost"

    result = read_result(tdir, turn)
    if result is None and prog.last_message:
        result = prog.last_message

    turn.update({
        "status": status,
        "exit_code": rc,
        "finished_at": now_iso(),
        "elapsed_s": round(time.time() - turn["started_ts"], 1),
        "usage": prog.usage,
        "error": prog.error,
        "report_status": result.get("status") if isinstance(result, dict) else None,
    })
    return result


def finish(tdir, meta, turn, result):
    """Log the CX_RESULT line before saving the final status, so `tail --follow` always sees it."""
    code = emit_result(tdir, meta, turn, result, log=True)
    save_meta(tdir, meta)
    sys.exit(code)


def emit_result(tdir, meta, turn, result, log=False):
    out = {
        "task": meta["task"],
        "turn": turn["n"],
        "kind": turn["kind"],
        "status": turn["status"],
        "report_status": turn.get("report_status"),
        "thread_id": meta.get("thread_id"),
        "cwd": meta["cwd"],
        "worktree_branch": (meta.get("worktree") or {}).get("branch"),
        "elapsed_s": turn.get("elapsed_s"),
        "exit_code": turn.get("exit_code"),
        "usage": turn.get("usage"),
        "error": turn.get("error"),
        "result": result if not isinstance(result, str) else result[:6000],
        "result_file": str(tdir / turn["result"]),
        "events_file": str(tdir / turn["events"]),
    }
    line = "CX_RESULT " + json.dumps(out, ensure_ascii=False)
    print(line, flush=True)
    if log and turn.get("progress"):
        append(tdir / turn["progress"], line)
    return EXIT.get(turn["status"], 1)


def read_result(tdir, turn):
    f = tdir / turn["result"]
    if not f.exists() or not f.stat().st_size:
        return None
    text = f.read_text()
    try:
        return json.loads(text) if turn["schema"] else text
    except ValueError:
        return text


def run_turn(tdir, meta, args, kind):
    n = len(meta["turns"]) + 1
    if args.prompt_file:
        prompt = Path(args.prompt_file).read_text()
    elif args.prompt:
        prompt = args.prompt
    else:
        die("give --prompt-file or --prompt")
    schema = None if args.schema == "none" else Path(args.schema or DEFAULT_SCHEMA).resolve()
    if schema:
        if not schema.exists():
            die(f"schema not found: {schema}")
        prompt += REPORT_FOOTER
    prompt_file = tdir / f"turn-{n}.prompt.md"
    prompt_file.write_text(prompt)
    turn = {
        "n": n,
        "kind": kind,
        "status": "running",
        "prompt": prompt_file.name,
        "events": f"turn-{n}.events.jsonl",
        "stderr": f"turn-{n}.stderr.log",
        "progress": f"turn-{n}.progress.log",
        "result": f"turn-{n}.result.json" if schema else f"turn-{n}.result.txt",
        "schema": bool(schema),
        "effort": args.effort,
        "model": args.model,
        "started_at": now_iso(),
        "started_ts": time.time(),
    }

    cmd = [CODEX, "exec"] + (["resume"] if kind == "resume" else [])
    cmd += ["--json", "--skip-git-repo-check", "-o", str(tdir / turn["result"])]
    if schema:
        cmd += ["--output-schema", str(schema)]
    if args.effort:
        cmd += ["-c", f'model_reasoning_effort="{args.effort}"']
    if args.model:
        cmd += ["-m", args.model]
    if meta.get("network"):
        cmd += ["-c", NETWORK_FLAG]
    if kind == "start":
        cmd += ["-s", meta["sandbox"], "-C", meta["cwd"]]
        for d in meta.get("add_dirs", []):
            cmd += ["--add-dir", d]
        cmd += ["-"]
    else:
        # resume has no -s/--add-dir and would fall back to a read-only sandbox; re-apply the task's own.
        cmd += ["-c", f'sandbox_mode="{meta["sandbox"]}"']
        if meta.get("add_dirs"):
            cmd += ["-c", f"sandbox_workspace_write.writable_roots={json.dumps(meta['add_dirs'])}"]
        cmd += [meta["thread_id"], "-"]

    with open(prompt_file) as fin, open(tdir / turn["events"], "w") as fout, open(tdir / turn["stderr"], "w") as ferr:
        proc = subprocess.Popen(cmd, cwd=meta["cwd"], stdin=fin, stdout=fout, stderr=ferr,
                                start_new_session=True)
    turn.update({"pid": proc.pid, "cx_pid": os.getpid()})
    meta["turns"].append(turn)
    save_meta(tdir, meta)
    header = (f"[{meta['task']} t{n}] dispatched {kind}: pid {proc.pid}, cwd {meta['cwd']}, "
              f"effort {args.effort or 'config default'}{', network on' if meta.get('network') else ''}, files {tdir}")
    print(header, flush=True)
    append(tdir / turn["progress"], header)
    result = follow(tdir, meta, turn, proc=proc, timeout=args.timeout)
    finish(tdir, meta, turn, result)


def make_worktree(cwd, task, base):
    """Give the task its own git worktree outside the repo, on branch codex/<task>."""
    repo = Path(git("rev-parse", "--show-toplevel", cwd=cwd)).resolve()
    rel = cwd.relative_to(repo)
    base_sha = git("rev-parse", "--verify", f"{base}^{{commit}}", cwd=repo)
    key = hashlib.sha1(str(repo).encode()).hexdigest()[:6]
    path = WORKTREE_HOME / f"{repo.name}-{key}" / task
    branch = f"codex/{task}"
    if path.exists():
        die(f"worktree path already exists: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "-q", "-b", branch, str(path), base_sha, cwd=repo)
    return path / rel, {"repo": str(repo), "path": str(path), "branch": branch, "base": base_sha}


def cmd_start(args):
    root = resolve_root(args.root)
    tdir = task_dir(root, args.task)
    if (tdir / "meta.json").exists():
        die(f"task {args.task} already exists; use `resume` to add a turn")
    cwd = Path(args.cwd).resolve()
    if not cwd.is_dir():
        die(f"cwd is not a directory: {cwd}")
    worktree = None
    if args.worktree:
        if not in_git(cwd):
            die(f"--worktree needs --cwd inside a git repository: {cwd}")
        cwd, worktree = make_worktree(cwd, args.task, args.base)
    tdir.mkdir(parents=True)
    meta = {
        "task": args.task,
        "cwd": str(cwd),
        "sandbox": args.sandbox,
        "network": args.network,
        "add_dirs": [str(Path(d).resolve()) for d in args.add_dir],
        "worktree": worktree,
        "thread_id": None,
        "created_at": now_iso(),
        "turns": [],
    }
    save_meta(tdir, meta)
    run_turn(tdir, meta, args, "start")


def cmd_resume(args):
    tdir = task_dir(resolve_root(args.root), args.task)
    meta = load_meta(tdir)
    last = meta["turns"][-1] if meta["turns"] else None
    if last and last["status"] == "running" and (alive(last.get("pid")) or alive(last.get("cx_pid"))):
        die(f"turn {last['n']} of {args.task} is still running; `wait` for it or `stop` it first")
    if not meta.get("thread_id"):
        die(f"task {args.task} has no Codex thread id recorded; start a new task instead")
    run_turn(tdir, meta, args, "resume")


def cmd_wait(args):
    tdir = task_dir(resolve_root(args.root), args.task)
    meta = load_meta(tdir)
    turn = pick_turn(meta)
    deadline = time.time() + args.timeout if args.timeout else None
    # The dispatching cx process is still alive and will record the result; just wait for it.
    while turn["status"] == "running" and alive(turn.get("cx_pid")):
        if deadline and time.time() > deadline:
            print(f"[{args.task} t{turn['n']}] still running after {args.timeout}s", flush=True)
            sys.exit(3)
        time.sleep(2)
        meta = load_meta(tdir)
        turn = meta["turns"][-1]
    if turn["status"] == "running":
        print(f"[{args.task} t{turn['n']}] dispatcher gone; following Codex pid {turn.get('pid')} from its files",
              flush=True)
        turn["cx_pid"] = os.getpid()
        save_meta(tdir, meta)
        finish(tdir, meta, turn, follow(tdir, meta, turn, proc=None, quiet_history=True))
    sys.exit(emit_result(tdir, meta, turn, read_result(tdir, turn)))


def cmd_stop(args):
    tdir = task_dir(resolve_root(args.root), args.task)
    meta = load_meta(tdir)
    turn = meta["turns"][-1] if meta["turns"] else None
    if not turn or turn["status"] != "running":
        die(f"task {args.task} has no running turn")
    (tdir / f"turn-{turn['n']}.stop").write_text(now_iso())
    kill_tree(turn["pid"], lambda: alive(turn["pid"]))
    print(f"[{args.task} t{turn['n']}] stop sent to Codex pid {turn['pid']}", flush=True)
    for _ in range(10):  # a live dispatcher records the result itself; give it a moment
        meta = load_meta(tdir)
        turn = meta["turns"][-1]
        if turn["status"] != "running" or not alive(turn.get("cx_pid")):
            break
        time.sleep(0.5)
    if turn["status"] == "running" and not alive(turn.get("cx_pid")):
        finish(tdir, meta, turn, follow(tdir, meta, turn, proc=None, quiet_history=True))
    sys.exit(emit_result(tdir, meta, turn, read_result(tdir, turn)))


def cmd_tail(args):
    tdir = task_dir(resolve_root(args.root), args.task)
    meta = load_meta(tdir)
    turn = pick_turn(meta, args.turn)
    if not turn.get("progress"):
        die(f"turn {turn['n']} of {args.task} has no progress log (dispatched by an older cx.py)")
    log = tdir / turn["progress"]
    text = log.read_text() if log.exists() else ""
    for line in text.splitlines()[-args.n:]:
        print(line, flush=True)
    if not args.follow:
        return
    pos = len(text.encode())
    deadline = time.time() + args.timeout if args.timeout else None
    finished_at = None
    while True:
        with open(log) as f:
            f.seek(pos)
            new = f.read()
            pos = f.tell()
        if new:
            print(new, end="", flush=True)
        if "CX_RESULT " in new:
            return
        turn = load_meta(tdir)["turns"][turn["n"] - 1]
        if turn["status"] != "running":
            finished_at = finished_at or time.time()
            if time.time() - finished_at > 3:  # finished by an older cx.py that didn't log CX_RESULT
                return
        elif not alive(turn.get("cx_pid")) and not alive(turn.get("pid")):
            print(f"[{args.task} t{turn['n']}] no live process for this turn; run `wait` to record its outcome",
                  flush=True)
            sys.exit(1)
        if deadline and time.time() > deadline:
            sys.exit(3)
        time.sleep(1)


def cmd_diff(args):
    tdir = task_dir(resolve_root(args.root), args.task)
    meta = load_meta(tdir)
    cwd = Path(meta["cwd"])
    wt = meta.get("worktree")
    if wt and wt.get("removed_at"):
        print(f"worktree was removed at {wt['removed_at']}; its commits are on branch {wt['branch']}")
        print(git("log", "--oneline", f"{wt['base']}..{wt['branch']}", cwd=wt["repo"]) or "(no commits)")
        return
    if cwd.is_dir() and in_git(cwd):
        base = wt["base"] if wt else "HEAD"
        where = f"worktree {wt['path']} (branch {wt['branch']})" if wt else str(cwd)
        print(f"# {where}")
        print(git("status", "--short", "--untracked-files=all", "--", ".", cwd=cwd) or "(no changes)")
        print(f"# diff vs {base[:12]}")
        print(git("diff", "--stat", base, "--", ".", cwd=cwd) or "(no tracked changes)")
        if args.full:
            print(git("diff", base, "--", ".", cwd=cwd))
        return
    # Codex often writes files through shell commands, which leave no file_change event, so also scan mtimes.
    since = meta["turns"][0]["started_ts"] if meta["turns"] else time.time()
    seen = {}
    for dirpath, dirnames, filenames in os.walk(cwd):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            p = Path(dirpath) / name
            try:
                if p.stat().st_mtime >= since:
                    seen[str(p)] = "modified"
            except OSError:
                pass
    for turn in meta["turns"]:
        for e in iter_events(tdir / turn["events"]):
            item = e.get("item") or {}
            if e.get("type") == "item.completed" and item.get("type") == "file_change":
                for c in item.get("changes") or []:
                    seen[c.get("path")] = f"t{turn['n']} {c.get('kind')}"
    print(f"# {cwd} is not a git checkout; files Codex edited or that changed since the task started:")
    for path, what in sorted(seen.items()):
        print(f"{what:<12} {os.path.relpath(path, cwd) if path.startswith(str(cwd)) else path}")
    if not seen:
        print("(none)")


def cmd_clean(args):
    tdir = task_dir(resolve_root(args.root), args.task)
    meta = load_meta(tdir)
    wt = meta.get("worktree")
    if not wt or wt.get("removed_at"):
        die(f"task {args.task} has no worktree to remove")
    turn = meta["turns"][-1] if meta["turns"] else {}
    if turn.get("status") == "running":
        die(f"task {args.task} is still running")
    dirty = git("status", "--porcelain", "--untracked-files=all", cwd=wt["path"])
    if dirty:
        die(f"worktree {wt['path']} has uncommitted changes; commit or discard them first:\n{dirty}")
    git("worktree", "remove", wt["path"], cwd=wt["repo"])
    wt["removed_at"] = now_iso()
    save_meta(tdir, meta)
    print(f"removed worktree {wt['path']}; branch {wt['branch']} kept")


def cmd_status(args):
    root = resolve_root(args.root)
    dirs = [task_dir(root, args.task)] if args.task else sorted(p.parent for p in (root / "tasks").glob("*/meta.json"))
    rows = []
    for tdir in dirs:
        meta = load_meta(tdir)
        turn = meta["turns"][-1] if meta["turns"] else {}
        status = turn.get("status", "new")
        if status == "running" and not alive(turn.get("cx_pid")):
            status = "running (detached)" if alive(turn.get("pid")) else "running? (no process; run wait)"
        result = read_result(tdir, turn) if turn and status in EXIT else None
        summary = result.get("summary") if isinstance(result, dict) else result
        usage = [t.get("usage") or {} for t in meta["turns"]]
        rows.append({
            "task": meta["task"],
            "turns": len(meta["turns"]),
            "status": status,
            "report": turn.get("report_status"),
            "elapsed_s": turn.get("elapsed_s") or (round(time.time() - turn["started_ts"]) if turn else None),
            "tokens_in": sum(u.get("input_tokens") or 0 for u in usage),
            "tokens_out": sum(u.get("output_tokens") or 0 for u in usage),
            "thread_id": meta.get("thread_id"),
            "branch": (meta.get("worktree") or {}).get("branch"),
            "summary": shorten(summary, 100) if summary else None,
        })
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return
    if not rows:
        print(f"no tasks under {root}")
        return
    for r in rows:
        tokens = f"{r['tokens_in'] / 1000:.0f}k/{r['tokens_out'] / 1000:.1f}k"
        print(f"{r['task']:<20} t{r['turns']:<3} {r['status']:<22} report={r['report'] or '-':<8} "
              f"{r['elapsed_s'] or 0:>7}s  tok={tokens:<11} thread={r['thread_id'] or '-'}"
              + (f"  branch={r['branch']}" if r["branch"] else ""))
        if r["summary"]:
            print(f"{'':<20} {r['summary']}")


def cmd_result(args):
    tdir = task_dir(resolve_root(args.root), args.task)
    meta = load_meta(tdir)
    turn = pick_turn(meta, args.turn)
    sys.exit(emit_result(tdir, meta, turn, read_result(tdir, turn)))


def cmd_doctor(args):
    problems = 0

    def report(level, name, detail):
        nonlocal problems
        problems += level == "FAIL"
        print(f"{level:<4} {name}: {detail}", flush=True)

    def run(*cmd):
        try:
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            return 1, str(e)
        return r.returncode, r.stdout + r.stderr

    report("ok" if sys.version_info >= (3, 8) else "FAIL", "python", sys.version.split()[0])
    exe = shutil.which(CODEX)
    if not exe:
        report("FAIL", "codex", f"{CODEX!r} not found on PATH (set CODEX_BIN)")
        sys.exit(1)
    shim = " (cmux shim: adds --dangerously-bypass-hook-trust)" if "cmux-cli-shims" in exe else ""
    report("ok", "codex binary", exe + shim)
    _, out = run(CODEX, "--version")
    m = re.search(r"codex-cli (\S+)", out)
    version = m.group(1) if m else None
    if version == VERIFIED_CODEX:
        report("ok", "codex version", version)
    else:
        report("warn", "codex version", f"{version or out.strip()[:80]}; cx.py was verified on {VERIFIED_CODEX}, "
                                        "run scripts/selftest.py before relying on it")
    _, out = run(CODEX, "exec", "--help")
    missing = [f for f in ("--json", "--output-schema", "--output-last-message", "--sandbox", "--cd", "--add-dir")
               if f not in out]
    report("FAIL" if missing else "ok", "codex exec flags", f"missing {missing}" if missing else "all present")
    _, out = run(CODEX, "exec", "resume", "--help")
    missing = [f for f in ("--json", "--output-schema", "--output-last-message") if f not in out]
    report("FAIL" if missing else "ok", "codex exec resume flags", f"missing {missing}" if missing else "all present")
    code, out = run(CODEX, "login", "status")
    login = [l for l in out.splitlines() if "hook-trust" not in l]
    report("ok" if code == 0 else "FAIL", "codex login", (login[-1] if login else out.strip())[:100])
    try:
        json.loads(DEFAULT_SCHEMA.read_text())
        report("ok", "result schema", str(DEFAULT_SCHEMA))
    except (OSError, ValueError) as e:
        report("FAIL", "result schema", str(e))
    report("ok" if shutil.which("git") else "warn", "git", shutil.which("git") or "not found; --worktree unavailable")
    root = Path(args.root or os.environ.get("CODEX_DISPATCH_ROOT") or Path.cwd() / ".codex-dispatch").resolve()
    existing = next(p for p in [root, *root.parents] if p.exists())  # check without creating anything
    report("ok" if os.access(existing, os.W_OK) else "FAIL", "ledger root", f"{root} (writable via {existing})")

    if args.live:
        tmp = Path(tempfile.mkdtemp(prefix="cx-doctor-"))
        r = subprocess.run([sys.executable, __file__, "--root", str(tmp / "ledger"), "start", "doctor",
                            "--cwd", str(tmp), "--sandbox", "read-only", "--effort", "low", "--schema", "none",
                            "--timeout", "180", "--prompt", "Reply with exactly: CX-DOCTOR-OK"],
                           capture_output=True, text=True)
        line = next((l for l in r.stdout.splitlines() if l.startswith("CX_RESULT ")), None)
        res = json.loads(line[len("CX_RESULT "):]) if line else {}
        ok = res.get("status") == "complete" and "CX-DOCTOR-OK" in str(res.get("result"))
        report("ok" if ok else "FAIL", "live round trip",
               f"{res.get('elapsed_s')}s, thread {res.get('thread_id')}" if ok else (r.stdout + r.stderr)[-400:])
        shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(1 if problems else 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", help="ledger directory (default $CODEX_DISPATCH_ROOT or ./.codex-dispatch)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def turn_opts(p):
        p.add_argument("task")
        p.add_argument("--prompt-file")
        p.add_argument("--prompt")
        p.add_argument("--schema", help="JSON schema for the final report; 'none' for free text")
        p.add_argument("--effort", default="xhigh", help="model_reasoning_effort for this turn (default: xhigh; e.g. low/medium/high/xhigh/max/ultra)")
        p.add_argument("--model")
        p.add_argument("--timeout", type=float, help="stop the turn after this many seconds")

    p = sub.add_parser("start", help="open a new Codex thread for a task")
    turn_opts(p)
    p.add_argument("--cwd", required=True, help="Codex working root (give each parallel task its own)")
    p.add_argument("--sandbox", default="workspace-write", choices=["read-only", "workspace-write"])
    p.add_argument("--add-dir", action="append", default=[], help="extra writable directory")
    p.add_argument("--worktree", action="store_true",
                   help="run in a new git worktree on branch codex/<task> (cwd must be in a git repo)")
    p.add_argument("--base", default="HEAD", help="commit the worktree starts from (default HEAD)")
    p.add_argument("--network", action="store_true", help="allow network access under workspace-write")
    p.set_defaults(fn=cmd_start)

    p = sub.add_parser("resume", help="send a follow-up turn to a task's thread")
    turn_opts(p)
    p.set_defaults(fn=cmd_resume)

    p = sub.add_parser("wait", help="re-attach to a task's latest turn and wait for it")
    p.add_argument("task")
    p.add_argument("--timeout", type=float)
    p.set_defaults(fn=cmd_wait)

    p = sub.add_parser("stop", help="stop a task's running turn and everything it started")
    p.add_argument("task")
    p.set_defaults(fn=cmd_stop)

    p = sub.add_parser("tail", help="show a turn's progress lines; --follow until it ends")
    p.add_argument("task")
    p.add_argument("-n", type=int, default=20)
    p.add_argument("--turn", type=int)
    p.add_argument("--follow", "-f", action="store_true")
    p.add_argument("--timeout", type=float)
    p.set_defaults(fn=cmd_tail)

    p = sub.add_parser("diff", help="show what a task changed (git status/diff, or Codex's file changes)")
    p.add_argument("task")
    p.add_argument("--full", action="store_true", help="print the full diff, not just the stat")
    p.set_defaults(fn=cmd_diff)

    p = sub.add_parser("clean", help="remove a task's worktree once it has no uncommitted changes")
    p.add_argument("task")
    p.set_defaults(fn=cmd_clean)

    p = sub.add_parser("status", help="list tasks and their latest turn")
    p.add_argument("task", nargs="?")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("result", help="print a turn's CX_RESULT again")
    p.add_argument("task")
    p.add_argument("--turn", type=int)
    p.set_defaults(fn=cmd_result)

    p = sub.add_parser("doctor", help="check codex, flags, login and paths; --live runs a tiny real task")
    p.add_argument("--live", action="store_true")
    p.set_defaults(fn=cmd_doctor)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
