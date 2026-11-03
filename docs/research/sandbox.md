# Sandbox research: Claude Code's native sandbox versus a bwrap wrapper

Task `sandbox-research`, 2026-11-03 (round 2, after review `docs/reviews/sandbox-research-1.md`).
Answers the questions of the brief for the objective "an unattended `harness run` session reads
and writes only its project (plus granted paths), cannot install outside the project's own envs,
and the owner keeps 4 free cores". It compares Claude Code's native sandbox with the plan in
`docs/design.md` section 13 (wrap the whole `claude -p` session in bubblewrap).

Machine: Ubuntu kernel 7.0.0-38-generic, 32 cores, Claude Code 2.1.317, bubblewrap 0.11.1,
socat 1.8.1.1, systemd 259, `kernel.apparmor_restrict_unprivileged_userns = 1`. Two AppArmor
files define a profile named `bwrap`: `/etc/apparmor.d/bwrap` (`flags=(unconfined) { userns, }`)
and `/etc/apparmor.d/bwrap-userns-restrict`. The one in force is the second: inside a bwrap
sandbox, `cat /proc/self/attr/current` prints `bwrap//&unpriv_bwrap (enforce)` (the host shell
prints `unconfined`). `unpriv_bwrap` has `allow userns,` and `audit deny capability,` (lines 59,
68, 79 of that file).

## 0. How the evidence was gathered

- Official docs, fetched 2026-11-03 (no page shows a last-updated date):
  [sandboxing], [sandbox-environments], [permissions], [permission-modes], [settings],
  [claude-directory], [authentication], [memory]. Local man page:
  [systemd.resource-control] (systemd 259).
- Commands run on this machine. All experiments ran in the session scratch directory under
  `/tmp/claude-1000/...`, with sentinel files created there. No other project was read
  (except a `ls` existence check on `~/Documents/P_R_O_J_E_C_T_S`, which was only checked
  from inside sandboxes, and the miniconda env names and count). The owner's `~/.claude` was
  not written. **No `claude -p` session was started**: no quota was used.
- Harness code was read (not changed) where the bind list depends on it: `harness/hooks.py`,
  `harness/runner.py`, `harness/usage.py`, `harness/registry.py`.
- The native sandbox could not be watched from inside a real session. This session's own Bash
  is not sandboxed (host namespaces `mnt:[4026531832]`, `net:[4026531833]`, no proxy
  variables, `~/.ssh` readable), and the user and project settings set no `sandbox` key.
  Instead, the Linux behaviour was observed with the standalone
  `@anthropic-ai/sandbox-runtime` (`srt`) 0.0.81 (round 1). The docs call it "the same
  Seatbelt or bubblewrap isolation that the built-in Bash sandbox uses" [sandbox-environments].
  It was installed in the scratch directory only (`npm install --ignore-scripts --prefix
  <scratch>`, Apache-2.0). It needs `rg` on PATH, and the Claude Code binary serves as ripgrep
  when called by the name `rg` (`ln -s ~/.local/share/claude/versions/2.1.317 <scratch>/bin/rg;
  rg --version` printed `ripgrep 14.1.1`). The native rows below are therefore "docs, plus the
  same engine run by hand", not "the Bash tool watched in a live session". The `srt` outputs
  quoted in 1.2, 1.4 and 1.5 come from round 1 and were not rerun in round 2.

## 1. Claude Code's native sandbox: what it restricts

### 1.1 Scope: shell commands only

- "The sandbox covers shell commands only. Claude's file tools, MCP servers, and hooks run
  outside it." The page goes on: "A `denyRead` entry doesn't stop the Read tool, and
  `allowedDomains` doesn't limit WebFetch" [sandboxing]. It covers Bash, PowerShell, Monitor
  and their child processes. Subagents share the parent's sandbox configuration
  [sandboxing, "Scope"].
- Read, Grep, Glob and Edit are covered only by **permission rules**, which run inside the
  Claude Code process (application level, not OS level):
  - `Read(...)` deny rules: "Claude makes a best-effort attempt to apply `Read` rules to all
    built-in tools that read files like Grep and Glob" [permissions].
  - `permissions.blockReadsOutsideWorkingDirectories: true`: "the file tools refuse reads
    there, apart from files Claude Code itself needs". It holds in every mode, including
    `bypassPermissions`, and a `true` from any scope wins over managed settings
    [permissions], [settings, "Exceptions"].
  - `permissions.blockWritesOutsideWorkingDirectories: true` (v2.1.314+): Write, Edit and
    NotebookEdit refuse writes outside the working directories. It "doesn't limit shell
    commands, MCP tools, or the programs hooks run" [permissions].
- The docs' own verdict: "The sandboxed Bash tool on its own constrains only shell commands,
  so it is not sufficient for fully unattended runs in either mode" [sandbox-environments].

### 1.2 Reads: not restricted by default

- Docs: writes default to the working directory, a per-user temp directory and added
  directories. Reads default to "most of the machine, including credential files such as
  `~/.ssh` and `~/.aws/credentials`". "There is no built-in credential deny list"
  [sandboxing].
- Run here (round 1): `srt` with the default-like policy
  `{"filesystem":{"denyRead":[],"allowWrite":["."]}}` (seccomp turned off, see 1.6):

  ```
  secret / READ_OTHER_OK          (sentinel file outside the project: readable)
  ssh_entries=5                   (~/.ssh listable)
  CREDS_READABLE                  (~/.claude/.credentials.json readable)
  OTHER_PROJECTS_LISTABLE         (~/Documents/P_R_O_J_E_C_T_S)
  WRITE_PROJ_OK / WRITE_OTHER_BLOCKED ("Read-only file system") / WRITE_HOME_BLOCKED / WRITE_CLAUDE_BLOCKED
  pypi=000                        (no network with an empty allowlist)
  ```

- Reads can be closed. `sandbox.filesystem.denyRead: ["~/"]` with `allowRead: ["."]` (set in
  project settings or `--settings`, because `.` resolves against that file) [sandboxing].
  Run here with `denyRead:["$HOME", <sentinel dir>]`, `allowRead:["."]`:
  `CREDS_HIDDEN`, `OTHER_PROJECTS_HIDDEN`, the sentinel "No such file or directory", `~` shown
  as an empty tmpfs. A write into a read-denied directory "succeeds" into that tmpfs and is
  lost: the host file was not created (checked).

### 1.3 Can the model turn it off?

- `dangerouslyDisableSandbox`: when a command fails, Claude may retry it unsandboxed. The docs
  give the approval per mode **"in an interactive terminal session"** only: no prompt in
  `bypassPermissions`, a prompt in manual and `acceptEdits`, the classifier in `auto`, denied
  in `dontAsk` [sandboxing, overview]. **What happens to the retry under `claude -p` is not
  documented** on the pages read. Two more rules apply in every case [sandboxing]:
  - "if an allow rule such as `Bash(curl *)` matches the command, it also approves the retry,
    so the command runs outside the sandbox with no prompt". A project allowlist is therefore
    also an unsandboxed-execution list;
  - an ask rule `Bash(dangerouslyDisableSandbox:true)` forces a prompt even in `auto` and
    `bypassPermissions` and beats a matching allow rule.

  `sandbox.allowUnsandboxedCommands: false` makes Claude Code ignore the parameter ("Strict
  sandbox mode"); with it, the mode-dependent and `-p` questions disappear.
- Precedence, highest first: managed, `--settings`, project local, shared project, user
  [settings]. A boolean set in `--settings` (`enabled`, `allowUnsandboxedCommands`,
  `failIfUnavailable`) cannot be overridden by any project or user file. Arrays **merge**,
  so lower files can add `allowWrite`, `allowRead`, `excludedCommands` and domains.
  `allowUnsandboxedCommands: false` given with `--settings` makes the sandbox
  "admin-required". After that, the loosening keys in the repository's `.claude/settings.json`
  and `.claude/settings.local.json` are ignored, but those in `~/.claude/settings.json` still
  apply [sandboxing, "Repository settings under an admin-required sandbox"]. A `denyRead`
  given with `--settings` also makes Claude Code ignore repository `allowRead`/`allowWrite`
  entries beneath it. `allowManagedReadPathsOnly` (managed settings only) keeps only managed
  `allowRead` entries [sandboxing].
- Writing the settings files themselves:
  - Bash: the sandbox's "Protected paths" are write-denied even inside writable directories
    [sandboxing, "Protected paths"], in four groups:
    1. in the working directory **and the directories above it**: the `.claude` settings
       files, `.claude/skills`, `.claude/agents`, `.claude/commands`, `.claude/hooks`,
       `.mcp.json`, and "the files Claude Code runs on its own, such as `.claude/workflows`
       and `.claude/scheduled_tasks.json`";
    2. in the working directory only: `.bashrc`, `.zshrc` and other shell startup files,
       `.gitconfig`, `.vscode/`, `.idea/`, `.git/hooks`, `.git/config`;
    3. files that would make the working directory a bare git repository: top-level `HEAD`,
       `objects`, `refs`, plus `config` and `hooks` there ("A file named `config` is denied
       even with no `HEAD`"; on Linux "a sandboxed command can create one where none
       exists");
    4. `~/.claude` (or `CLAUDE_CONFIG_DIR`): "most of its contents", plus `~/.claude.json`
       and `.credentials.json`.
  - Edit/Write tools: `.claude` and `.claude.json` are protected paths. A write there is
    "routed to the classifier" in `auto`, "Denied" in `dontAsk` and "Allowed" in
    `bypassPermissions` [permission-modes]. With `blockWritesOutsideWorkingDirectories`,
    `~/.claude/settings.json` is out of reach of the file tools.
  - So, natively, `~/.claude/settings.json` is not a channel the session can write (Bash:
    protected path; file tools: outside the working directory and protected). Its merging is
    an **owner-side** loosening: whatever the owner has put there for interactive use (allow
    rules, extra `allowWrite`, domains) also applies to unattended sessions.
  - Settings are reloaded live [settings, "When edits take effect"], so a settings write that
    gets through takes effect in the same session.
- Conclusion: a model cannot turn the native sandbox off if Harness passes
  `--settings '{"sandbox":{"enabled":true,"failIfUnavailable":true,"allowUnsandboxedCommands":false,...}}'`
  and runs in `dontAsk` mode, or in `auto` mode, where the classifier is the only barrier on
  protected-path edits. The guarantee is made by Claude Code's own code, not by the OS.
  Managed settings (`/etc/claude-code/managed-settings.json`, root-owned; that directory does
  not exist here) would also neutralise the owner's user-settings loosening. That is an owner
  decision with a machine-wide effect: it would also apply to interactive sessions.

### 1.4 Network

- Linux: each command runs in its own network namespace with no route out. Traffic leaves
  only through a host-side proxy (HTTP + SOCKS via socat) that checks hostnames against
  `sandbox.network.allowedDomains`. The allowlist starts empty. UDP, QUIC and ICMP cannot
  leave [sandboxing]. "A sandboxed command's `localhost` is private to that command"; a
  direct connection to `127.0.0.1` "doesn't reach servers on the host" [sandboxing].
- Run here (round 1): with `allowedDomains:["pypi.org"]`, `pypi=200` and `github=000`. With an
  empty allowlist, `pypi=000`.
- Limits [sandboxing, "Security limitations"]:
  - There is no TLS inspection, and domain fronting can reach hosts outside the list.
  - In `auto` mode, a command can carry per-command hosts that the classifier approves
    (v2.1.271+), unless `strictAllowlist` is set (not re-verified in round 2).
  - WebFetch and WebSearch are not covered: only `WebFetch(domain:...)` permission rules gate
    them.
  - The model API itself is always an outbound channel.

### 1.5 What breaks (run here under the read-denied policy, round 1)

| Tool | Result |
| --- | --- |
| python of an env under `~/miniconda3` | works once `allowRead` re-opens `~/miniconda3` (`py_imports_ok`) |
| writes to another env / to `~/miniconda3/pkgs` | blocked (good for "no install outside own envs"); the conda package cache is then read-only, so a conda install into the project's env needs `pkgs` writable or a per-project `pkgs_dirs` |
| `pip download` from PyPI | works with `pypi.org` and `files.pythonhosted.org` allowed |
| `pip install --user` | "Successfully installed", but it lands in the tmpfs `~` and is lost: nothing is created on the host (checked) |
| `~/.cache/pip` | invisible under a home read-deny; every run downloads again unless re-allowed |
| `git commit` in the project | works; `.git/hooks` and `.git/config` stay write-denied (docs) |
| git over SSH | works on Linux once the host is allowed on port 22, but a `~/.ssh` deny hides the key [sandboxing] |
| `unshare -U` / nested bwrap / Chromium | refused ("No space left on device" here) unless `allowNestedUserNamespaces`, which "turn[s] off a security boundary" |
| servers on host localhost, DB clients, plain ssh | unreachable (Linux localhost is private to the command) |

### 1.6 A pitfall found on this machine: the seccomp helper fails

With Unix-socket blocking on (the default), every `srt` command failed before running:

```
apply-seccomp: write /proc/self/setgroups (nested userns is capability-restricted; caller must provide CAP_SYS_ADMIN): Permission denied
```

It runs only with `network.allowAllUnixSockets: true`, which turns seccomp off and, with it,
the blocking of Unix sockets. The Claude Code 2.1.317 binary contains the same helper and the
same message (`grep -a "nested userns is capability-restricted"` matches, `apply-seccomp`
appears 15 times). The likely cause is the AppArmor profile stacked on every process bwrap
starts (header): `unpriv_bwrap` allows creating a user namespace but denies capabilities
inside it, and the helper needs `CAP_SYS_ADMIN` in a nested user namespace. Consistent with
that, inside a plain bwrap sandbox here `unshare -U true` succeeds while a nested
`bwrap --ro-bind / / true` fails (2.5). **Not verified**: whether the native Bash sandbox of
a live session fails the same way, falls back, or warns. The `/sandbox` Dependencies tab or
one tiny session would tell.

## 2. Whole-session bubblewrap (design section 13)

### 2.1 Run here

The wall is
`bwrap --die-with-parent --unshare-all --share-net --new-session --ro-bind /usr /usr` (with
`/bin` `/lib` `/lib64` `/sbin` symlinks), plus:

- `--ro-bind /etc /etc --proc /proc --dev /dev --tmpfs /tmp --tmpfs /run`;
- `--ro-bind /run/systemd/resolve /run/systemd/resolve`;
- `--tmpfs $HOME`;
- `--ro-bind` of the Claude Code version file, with a `~/.local/bin/claude` symlink to it;
- `--ro-bind ~/miniconda3`, `--bind <project>`, `--bind <throwaway dir> ~/.claude`.

Results (round 1):

```
CREDS_HIDDEN  OTHER_PROJECTS_HIDDEN  WRITE_PROJ_OK  WRITE_OTHER_BLOCKED  WRITE_HOME_BLOCKED
OTHER_ENV_WRITE_BLOCKED  PKGS_WRITE_BLOCKED  GIT_COMMIT_OK  conda 25.9.1  pypi=200  api.anthropic.com=404 (reachable)
claude --version -> 2.1.317 (Claude Code)      claude auth status -> "loggedIn": false (no real state visible)
sudo -> 'The "no new privileges" flag is set, which prevents sudo from running as root.'
```

- **Pitfall:** `/etc/resolv.conf` points to `/run/systemd/resolve/stub-resolv.conf`. With
  `--tmpfs /run` alone, DNS fails (`pypi=000`). Bind `/run/systemd/resolve` read-only.
- **Pitfall:** bwrap applies mounts in argument order. A `--bind` placed before
  `--tmpfs /tmp` (or `--tmpfs $HOME`) is hidden by it.
- The wall covers every tool: the file tools, hooks and MCP servers all run inside the
  `claude` process tree.

**Read-only overlays inside the writable project.** With `--ro-bind` on `.git/hooks`,
`.git/config` and `.claude`, round 1 got `HOOKS_RO GITCONFIG_RO CLAUDE_DIR_RO`, with
`GIT_COMMIT_STILL_OK` and `PROJECT_RW`. That list is narrower than what Claude Code itself
protects (1.3, four groups). The wall should mask the same set, relative to the project root:
`.claude/` (whole directory: settings, skills, agents, commands, hooks, workflows,
`scheduled_tasks.json`), `.mcp.json`, shell startup files (`.bashrc`, `.zshrc`, and by the
docs' "such as" others like `.profile`), `.gitconfig`, `.vscode/`, `.idea/`, `.git/hooks`,
`.git/config`, and top-level `HEAD`, `objects`, `refs`, `config`, `hooks`. `CLAUDE.md` and
`AGENTS.md` are not in Claude Code's list: they are instructions, written as part of the work
and reviewed at task close (threat table, "persist / inject"). Group 1 also covers the directories **above** the
project; in the wall those are not visible (tmpfs home), except what is bound, so nothing
there needs masking unless a parent directory is bound.

Most of these paths do not exist in a given checkout (`.mcp.json` does not exist here), and
bwrap cannot ro-bind a missing source. Run here in a scratch project:

```
--ro-bind <proj>/.mcp.json <proj>/.mcp.json        -> bwrap: Can't find source path ...: No such file or directory (rc=1)
--ro-bind-try <same>                                -> skipped silently; inside: echo x > .mcp.json -> WROTE (file created on the host)
--ro-bind /dev/null <proj>/.mcp.json                -> inside: "Permission denied"; host keeps an empty -r--r--r-- .mcp.json
--tmpfs <proj>/.idea --remount-ro <proj>/.idea      -> inside: touch .idea/x -> "Read-only file system"; host keeps an empty .idea/
inside, on those mounts: rm -f .mcp.json / mv .idea idea2 -> "Device or resource busy"
```

So `--ro-bind-try` is **not** a protection. A missing file is masked with
`--ro-bind /dev/null <path>`, a missing directory with `--tmpfs <path> --remount-ro <path>`.
Both leave an empty mount point on the host after the session (bwrap creates it inside the
rw project bind), which the supervisor must remove afterwards, only if still empty, and
which shows in `git status` meanwhile. An empty `.mcp.json` inside the wall may also be
parsed by Claude Code as invalid JSON: not tested. The session cannot remove or rename the
mount points (`EBUSY`). An alternative with no placeholders is a post-session check by the
supervisor that none of these paths appeared or changed (detect, not prevent).

**Host-local services.** `--share-net` keeps the host network namespace, so everything bound
to the loopback or to abstract Unix sockets is reachable from inside. Run here (Python
`socket.connect`, nothing sent):

```
host listeners (ss -tln): 127.0.0.1:631 127.0.0.1:6463 127.0.0.1:9277 127.0.0.53:53 127.0.0.54:53 [::1]:631
host abstract sockets (ss -xl): @/tmp/.X11-unix/X0 @/tmp/.X11-unix/X1 @<numeric> ...
== --share-net    tcp 127.0.0.1:631 connected        abstract @/tmp/.X11-unix/X0 connected
== --unshare-net  tcp 127.0.0.1:631 ConnectionRefusedError   abstract @/tmp/.X11-unix/X0 ConnectionRefusedError
```

What a connected client can do depends on each service; the services behind 6463 and 9277
were not identified. The X server needs its cookie: `XAUTHORITY=/run/user/1000/.mutter-Xwaylandauth.*`
and the session D-Bus socket live in `/run/user/1000`, hidden by `--tmpfs /run`; the wall
must not bind `/run/user/1000` nor pass `XAUTHORITY` content. Closing this channel entirely
needs `--unshare-net` plus a proxy to reach the API and package hosts (section 4, point 3).

### 2.2 Exact bind list Claude Code needs

From the docs: the runtime-wrapping guidance says to allow writes to "your project
directory", "Claude Code's configuration paths `~/.claude` and `~/.claude.json`" and the temp
directory (`/tmp` on Linux, or `CLAUDE_CODE_TMPDIR`). It also says to allow
`api.anthropic.com`, `claude.ai` and `platform.claude.com` (the last two for OAuth refresh)
[sandbox-environments]. On this machine:

| Path | Needed for | Proposed access |
| --- | --- | --- |
| `~/.local/share/claude/versions/<v>` + `~/.local/bin/claude` symlink | the binary (`~/.local` is otherwise hidden) | ro |
| `CLAUDE_CONFIG_DIR=<per-session dir>` built by the supervisor | settings, `.claude.json`, backups. **Run here (round 1):** with it set, `claude auth status` wrote `.claude.json` and `backups/` under that directory and nothing in `$HOME`. This avoids single-file bind mounts, whose atomic-rename behaviour was not tested. It must be **recreated from a supervisor template for each session** (see below) | rw, throwaway |
| `<config>/settings.json` (and `CLAUDE.md`, `agents/`, `skills/`, `hooks` if any) inside it | user-level settings and instructions of the unattended session | ro bind of a supervisor-owned file, or absent |
| transcripts `<config>/projects/<encoded>/` | the session's own transcript | rw, **fresh and empty**; the supervisor copies the new `<session>.jsonl` out after exit (see 2.3) |
| auto memory | off: `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` or `"autoMemoryEnabled": false` in `--settings` [memory] | none |
| credentials | best: `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token` (one-year token, model requests only) [authentication], so no credential file is inside. Otherwise the real `~/.claude/.credentials.json` would have to be writable for OAuth refresh; a copy risks refresh-token rotation (not verified) | env var, not a file |
| project checkout | work | rw, with the overlays of 2.1 (full protected-path list, placeholders for missing paths) |
| `~/miniconda3` base | conda, python of the base and of the Harness env | ro, with `--tmpfs ~/miniconda3/envs` then ro binds of only the envs needed (below) |
| the project's own envs + `pkgs` (or per-project `pkgs_dirs`) | conda / pip installs | rw (envs), `pkgs` per owner question 6 |
| `~/miniconda3/envs/harness-stable` (`~/.local/bin/harness` points there) | the Harness hooks (`harness hook ...`) run inside the session | ro |
| `~/.harness/` | **not needed** (below) | not bound |
| `/run/systemd/resolve` | DNS | ro |

**`~/.harness/` is not needed inside.** Round 1 proposed binding it read-only, which would
expose `grants.yaml` (the table claimed it invisible). Checked in the code: `quota.json` is
written by the runner from the stream of `claude -p` (`harness/runner.py:172-174`,
`usage.save_quota`) and read by the runner (`runner.py:217`, `:387`), both outside the wall.
The hooks (`harness/hooks.py`) import neither `registry` nor `usage`; `projects.yaml` is used
by `harness init` (`cli.py:61`). So nothing in `~/.harness/` is bound. If a later hook needs
one file, bind that file alone (`--ro-bind ~/.harness/quota.json ...`), never the directory.
Two related pitfalls in the same code:
- the hook's hand-over (`hooks.py:173`, `:208`) is skipped only when `HARNESS_RUN` is set
  (`runner.py:159`). bwrap keeps the environment unless `--clearenv`; if the wall clears it,
  it must `--setenv HARNESS_RUN 1`, otherwise a hook inside the wall starts a new
  `harness run` (`runner.detach`) inside the wall;
- with `--unshare-all` the wall has its own PID namespace, so `_alive(<runner.pid>)` inside
  sees no process for the supervisor's PID (`hooks.py:189-190`).

**Never bind all of `~/.claude`.** It holds the plaintext transcripts of every project
(`projects/<project>/<session>.jsonl` with "file contents, command output"), plus
`history.jsonl` with the project path of each prompt, and `file-history/`
[claude-directory]. Binding it whole would expose the private projects (project-x and
project-y among them). `~/.claude.json` likewise holds an entry per project (trust,
history, MCP servers) [claude-directory, `claude purge` example].

**Binding even this project's real `~/.claude/projects/<encoded>/` is a channel**, in two
ways (round 1 proposed it rw):
1. *Reads.* It holds every earlier transcript of this project, including the owner's
   interactive sessions, which quote whatever those sessions read outside the project (for
   Harness: other projects' files read by hand, tool results such as fetched pages). An
   unattended session could read them.
2. *Persistence / injection.* It holds the auto memory: "Each project gets its own memory
   directory at `~/.claude/projects/<project>/memory/`", and "The first 200 lines of
   `MEMORY.md`, or the first 25KB ... are loaded at the start of every conversation"
   [memory]. A session that writes there injects text into the owner's next **interactive**
   session, which runs unsandboxed. Writing a transcript `.jsonl` that the owner later
   resumes is the same kind of channel.

Hence the fresh, empty transcript directory, auto memory off, and a copy-out by the
supervisor. Whether a copied-out transcript is accepted by `claude --resume` outside is not
verified (2.3).

**The per-session config directory is itself writable.** A rw `CLAUDE_CONFIG_DIR` lets Bash
inside the wall write `<config>/settings.json` (user scope: its arrays merge, 1.3) and
`<config>/.claude.json` (per-project MCP servers). Claude Code's own protected-path list
covers that directory only for the native Bash sandbox (1.3, group 4), which does not run
inside the wall here (2.5). The effect stays inside the wall, but in the same session (live
reload) it can add allow rules, hooks or MCP servers, or disable hooks such as the PreToolUse
guard. Mitigations: `--settings` booleans for what must not change, settings files bound ro,
and a fresh config directory per session so nothing carries over.

### 2.3 Resume outside the sandbox

Transcripts live at `<config>/projects/<cwd with non-alphanumerics replaced by ->/<session>.jsonl`.
`--resume` looks them up from the working directory [claude-directory], [permissions,
"Move the session"]. With the project bound at the **same absolute path**, copying the
session's `.jsonl` from the throwaway config into the real `~/.claude/projects/<encoded>/`
after exit should let a plain `claude --resume <id>` find it outside. **Not verified by a live
session.** The supervisor (not the session) does the copy, after the session ended, so the
session never writes the real directory; the copied file is still session-written text that
the owner's resumed interactive session will read. One more risk: inside the wall, tool
results quote paths as seen there, so a session resumed outside may refer to paths that differ
(`/tmp` is a fresh tmpfs).

### 2.4 CPU limiting (run here)

Throughput, round 1 (4 busy processes, 3 s each):

| Setting | Total iterations | Ratio |
| --- | --- | --- |
| unlimited | 169,685,127 | 1 |
| `systemd-run --user --scope -p CPUQuota=100%` | 42,737,623 | 0.25 (one core) |
| `taskset -c 0,1` | 87,060,711 | 0.51 (two cores) |

**`AllowedCPUs=` has no effect here (round 1 was wrong).** Run in round 2:

```
$ systemd-run --user --scope -q -p AllowedCPUs=0-1 nproc
32
$ systemd-run --user --scope -q -p AllowedCPUs=0-1 grep Cpus_allowed_list /proc/self/status
Cpus_allowed_list:	0-31
$ systemd-run --user --scope -q -p AllowedCPUs=0-1 sh -c 'systemctl --user show <scope> -p AllowedCPUs -p EffectiveCPUs'
EffectiveCPUs=
AllowedCPUs=0-1
$ cat /sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/cgroup.controllers
cpu memory pids
$ systemctl show user@1000.service -p Delegate -p DelegateControllers
Delegate=yes
DelegateControllers=cpu memory pids
$ systemctl cat user@1000.service | grep Delegate=      # /usr/lib/systemd/system/user@.service
Delegate=pids memory cpu
```

`AllowedCPUs=` "controls the cpuset controller" and "does not guarantee that all of the CPUs
will be used ... as it may be limited by parent units. The effective configuration is
reported as EffectiveCPUs=" [systemd.resource-control]. The user manager is delegated only
`cpu memory pids`, so the setting is recorded and silently ignored. Making it work needs a
root drop-in such as `/etc/systemd/system/user@.service.d/delegate.conf` with
`[Service] Delegate=cpu cpuset io memory pids` (`Delegate=` takes "a (possibly empty) list of
control group controller names" [systemd.resource-control]); no such drop-in exists here.
That is a machine-wide root change: owner decision (question 7).

**What does work without root: `CPUQuota` plus `taskset` inside the scope.** Run in round 2:

```
$ systemd-run --user --scope -q -p CPUQuota=200% taskset -c 0-1 nproc
2
$ systemd-run --user --scope -q -p CPUQuota=200% taskset -c 0-1 sh -c '...'
Cpus_allowed_list:	0-1
0::/user.slice/user-1000.slice/user@1000.service/app.slice/run-p43755-i3184.scope
cpu.max: 200000 100000
```

But `taskset` is **not a boundary**: any process may widen its own affinity again. Run here:

```
$ taskset -c 0-1 sh -c 'echo A $(nproc); taskset -c 0-31 grep Cpus_allowed_list /proc/self/status; echo B $(taskset -c 0-31 nproc)'
A 2
Cpus_allowed_list:	0-31
B 32
```

(and `os.sched_setaffinity(0, range(32))` from Python under `taskset -c 0-1` gave 32 CPUs.)
So:
- `CPUQuota` is the enforced cap: it bounds the total CPU time of everything in the scope,
  including the agents' own commands (closes the gap noted in `docs/technical.md` section 13),
  but not which cores are used;
- `taskset -c <lease>` (plus `OMP_NUM_THREADS` and similar) only makes `nproc` and thread
  pools match the quota, so tools are not throttled for sizing themselves to 32 cores. A
  session can undo it; the quota still holds;
- "at least 4 free cores" in the strict sense (specific cores never touched) needs cpuset,
  i.e. the root drop-in. With `CPUQuota=(32-4)*100%` or less, 4 cores' worth of time stays
  free on average, which is what the quota guarantees.

### 2.5 Nesting: the native sandbox cannot run inside the wall here

Inside the wall, a nested `bwrap --ro-bind / / --unshare-net true`, and `srt ... echo`, both
failed with:
`bwrap: No permissions to create a new namespace, likely because the kernel does not allow non-privileged user namespaces.`
Round 2 narrowed the cause: inside the wall the AppArmor label is
`bwrap//&unpriv_bwrap (enforce)`, and `unshare -U true` succeeds there
(`UNSHARE_U_OK`) while the nested bwrap fails. Creating a user namespace is allowed; what
`unpriv_bwrap` denies is the capabilities bwrap then needs (`audit deny capability,`). The
block is specific to the stacked bwrap profile, not a general user-namespace ban.
So on this machine, "both layered" in the literal sense (Claude Code's Bash sandbox inside
the Harness wall) does not start. With `failIfUnavailable: true`, every Bash command would be
refused ("Sandbox is required but failed to initialize") [sandboxing, troubleshooting].
Making it work would need an AppArmor change (root, owner decision) or another outer
mechanism. Layering of a different kind does work: the wall outside, plus permission rules
inside (`blockReads/WritesOutsideWorkingDirectories`, `dontAsk` or `auto`, `WebFetch`
rules), with no native Bash sandbox.

## 3. Threat table

The native column assumes it is configured as in 1.2-1.3: `--settings` with `enabled`,
`failIfUnavailable`, `allowUnsandboxedCommands:false`, `denyRead:["~/"]`, `allowRead:["."]`,
an allowlist, and both `block*OutsideWorkingDirectories`. The bwrap column assumes the wall
of 2.1-2.2 as corrected in round 2 (full overlay list, narrowed miniconda, no `~/.harness`,
fresh config and transcript directory, auto memory off). "App" means enforced by Claude
Code's own checks, not by the kernel.

| Threat | Native (Bash) | Native (Read/Grep/Glob/Edit) | bwrap whole session |
| --- | --- | --- | --- |
| read another project | blocked (OS, with `denyRead ~`; **not blocked by default**) | blocked (app, `blockReadsOutsideWorkingDirectories`; Grep/Glob "best effort" for deny rules) | blocked (OS; run here). Must not bind all of `~/.claude` |
| read another project through this project's old transcripts | n/a: `~/.claude` read-denied with `denyRead ~` | blocked (app, outside the working directory) | blocked only if the real `~/.claude/projects/<encoded>/` is **not** bound (2.2); round 1's rw bind exposed it |
| read another project's conda env (private non-editable packages) | blocked unless `allowRead` re-opens `~/miniconda3` (then readable) | blocked (app) | blocked with `--tmpfs ~/miniconda3/envs` + per-env binds (run here: only `harness harness-stable` visible of 22 envs, `stable ok 3.12.16`, `conda 25.9.1`); **readable** with a plain `--ro-bind ~/miniconda3`. Shared `pkgs/` stays readable |
| read `~/.ssh` | blocked (OS, with `denyRead`; **readable by default**, run here) | blocked (app) | blocked (OS; run here) |
| read `~/.harness/grants.yaml` | blocked with `denyRead ~` | blocked (app) | blocked if `~/.harness` is not bound (2.2; round 1 bound it ro: **exposed**) |
| write outside project | blocked (OS; run here) | blocked (app, `blockWritesOutsideWorkingDirectories`, v2.1.314+) | blocked (OS; run here) |
| install system-wide / other env / `--user` | blocked (OS: other env and `pkgs` read-only, `--user` lost in tmpfs, run here; no sudo) | blocked (app) | blocked (OS: run here; `sudo` refused by no_new_privs) |
| exfiltrate by network | partly: Bash limited to the allowlist (run here), but domain fronting, WebFetch/WebSearch (rules only) and the model API remain | n/a (WebFetch: permission rules only) | **not blocked** (`--share-net`) |
| reach host-local services (loopback listeners, abstract sockets: X11, others) | blocked: localhost private to the command [sandboxing]; abstract sockets blocked only with seccomp, which fails here (1.6) | n/a | **not blocked** with `--share-net` (run here: `127.0.0.1:631` and `@/tmp/.X11-unix/X0` connected); blocked with `--unshare-net` (run here). X cookie and session D-Bus hidden by `--tmpfs /run` |
| self-grant (widen own access) | blocked for Bash (protected paths) and for repository settings under admin-required. `~/.claude/settings.json` is not session-writable; its arrays merging is owner-side loosening | Edit to `.claude`: denied in `dontAsk`, classifier in `auto`, allowed in `bypassPermissions` | `grants.yaml` not visible. Project config needs the full ro overlay list with placeholders for missing paths (2.1, run here); otherwise a persisted hook or MCP server runs **outside** at the owner's next interactive session. The per-session `CLAUDE_CONFIG_DIR` is writable: same-session widening possible unless its settings files are bound ro; nothing persists if it is recreated per session |
| persist / inject into the owner's next interactive session | memory and transcripts under `~/.claude`: protected (group 4); project `CLAUDE.md`/`AGENTS.md`, docs, code: writable (that is the work) | same; Edit of `~/.claude` outside the working directory | auto memory and transcripts: closed with a fresh transcript directory, auto memory off and a supervisor copy-out (2.2); round 1's rw bind of the real directory was **open**. Project files: open by design, reviewed at task close |
| hooks / MCP servers misbehave | not covered (run outside the sandbox) | not covered | covered (inside the wall) |
| CPU beyond quota | not covered | not covered | total CPU covered by `systemd-run --user --scope -p CPUQuota` (run here); core pinning only advisory (`taskset`, undoable, run here); `AllowedCPUs` ignored without cpuset delegation (run here) |

## 4. Recommendation

Use **bwrap as the wall, with Claude Code's permission settings inside. Do not rely on the
native Bash sandbox for this machine's unattended runs.**

1. Keep the design's whole-session bwrap. It is the only option that puts the file tools,
   hooks and MCP servers behind an OS boundary, and the official docs say the same for
   unattended runs [sandbox-environments]. Change the design's bind list as in 2.2:
   - a per-session `CLAUDE_CONFIG_DIR`, recreated from a supervisor template, its settings
     files bound ro;
   - a fresh, empty transcript directory and auto memory off; the supervisor copies the
     transcript out after exit; never bind the real `~/.claude/projects/<encoded>/`;
   - `CLAUDE_CODE_OAUTH_TOKEN` instead of the credentials file;
   - ro overlays on Claude Code's whole protected-path list (2.1), masking missing paths with
     `--ro-bind /dev/null` / `--tmpfs --remount-ro` (never `--ro-bind-try`), and removing the
     empty placeholders after exit;
   - `~/miniconda3` ro with `--tmpfs ~/miniconda3/envs` and binds of only `harness-stable` and
     the project's envs;
   - nothing from `~/.harness/`; `HARNESS_RUN=1` kept in the environment;
   - `/run/systemd/resolve` ro; `/run/user/<uid>` never bound.

   Wrap the wall in `systemd-run --user --scope -p CPUQuota=<n*100>%` and start the session
   under `taskset -c <lease>` with `OMP_NUM_THREADS=<n>` and similar, so that thread pools
   match the quota. Do not use `AllowedCPUs` unless the owner adds cpuset delegation (2.4).
2. Inside, pass `--settings` with `permissions.blockReadsOutsideWorkingDirectories: true`
   and `blockWritesOutsideWorkingDirectories: true`, use `--permission-mode dontAsk` (or
   `auto`), never `bypassPermissions`, and keep the PreToolUse guard. This is defence in
   depth against a wall misconfiguration.
3. Network is the gap the plain wall leaves (exfiltration and host-local services). To close
   it: `--unshare-net` plus a filtering proxy reachable from inside (a Unix socket bound into
   the wall), either `srt` for the whole process (proxy allowlist: `api.anthropic.com`,
   `claude.ai`, `platform.claude.com`, PyPI, conda) or Harness's own. `srt` here needs
   `allowAllUnixSockets: true` (1.6), and it cannot remap paths the way bwrap does. Either
   option is a new tool dependency and an owner decision. The proxy-into-`--unshare-net`
   setup was not built or tested here.
4. The native Bash sandbox stays useful for **interactive** sessions (objective: "unchanged",
   so only if the owner wants it). On this machine, its default read policy does not protect
   `~/.ssh` or the other projects, and its seccomp layer does not start (1.6).

## 5. Open questions for the owner

1. **Network:** accept an open network for unattended sessions (exfiltration possible, and
   host-local services such as `127.0.0.1:631/6463/9277` and the X11 abstract socket
   reachable), or `--unshare-net` with a domain allowlist? An allowlist means a filtering
   proxy, either `srt` (npm, Apache-2.0, "beta research preview") or Harness's own.
2. **Credentials:** may the owner create a one-year token with `claude setup-token` for
   unattended runs (`CLAUDE_CODE_OAUTH_TOKEN`)? Or should the wall bind the real
   `.credentials.json` writable?
3. **Machine-wide settings:** should a root-owned `/etc/claude-code/managed-settings.json`
   be used? It would make the settings locks unchangeable by any session and neutralise the
   loosening in `~/.claude/settings.json`, but it also applies to interactive sessions.
4. **AppArmor:** accept that the native Bash sandbox, with seccomp and when nested, does not
   work on this Ubuntu configuration (the stacked `unpriv_bwrap` profile denies capabilities)?
   Or change the AppArmor setup (root)?
5. **One live check:** may Harness spend one tiny `claude -p` session to verify, from
   inside the wall, what is not verified here: OAuth refresh behaviour, resume outside the
   wall of a copied-out transcript, how an empty `.mcp.json` placeholder is handled, the
   `dangerouslyDisableSandbox` retry under `-p`, and the native sandbox's seccomp fallback?
6. **Conda package cache:** keep `~/miniconda3/pkgs` shared and writable (cache poisoning
   possible across projects; it is also readable from every wall), or give each project its
   own `pkgs_dirs` (more disk, more downloads)?
7. **CPU pinning:** is a total-CPU cap (`CPUQuota`, no root) enough for "at least 4 free
   cores", or should specific cores be reserved? The latter needs a root drop-in
   `/etc/systemd/system/user@.service.d/delegate.conf` adding `cpuset` to the user
   manager's delegated controllers (machine-wide; it affects every user scope).
8. **Transcripts and memory of unattended sessions:** the recommendation gives each session
   a fresh transcript directory with auto memory off, and copies the transcript out
   afterwards. Should unattended transcripts go into the real `~/.claude/projects/<encoded>/`
   at all (resumable with plain `claude --resume`, but session-written text the owner's next
   interactive session may read), or stay in a separate Harness directory (`.harness/runs/`),
   resumable only with that `CLAUDE_CONFIG_DIR`? Should auto memory be off for unattended
   runs (recommended) or written to a separate `autoMemoryDirectory` the owner reviews?
9. **Placeholders in the checkout:** accept that the wall creates empty `.mcp.json`,
   `.vscode/`, `.idea/`, `HEAD`, `objects`, `refs`, `config`, `hooks` ... mount points in the
   project for the duration of a session (removed afterwards), or prefer a post-session
   check that only detects changes to those paths?

## Sources

- [sandboxing]: https://code.claude.com/docs/en/sandboxing (fetched 2026-11-03; round 2
  re-read: "Protected paths", the `dangerouslyDisableSandbox` retry list, Linux localhost,
  `allowManagedReadPathsOnly`; the last 7.9k characters of the page were not read in round 2)
- [sandbox-environments]: https://code.claude.com/docs/en/sandbox-environments (fetched 2026-11-03)
- [permissions]: https://code.claude.com/docs/en/permissions (fetched 2026-11-03)
- [permission-modes]: https://code.claude.com/docs/en/permission-modes (fetched 2026-11-03)
- [settings]: https://code.claude.com/docs/en/settings (fetched 2026-11-03)
- [claude-directory]: https://code.claude.com/docs/en/claude-directory (fetched 2026-11-03)
- [authentication]: https://code.claude.com/docs/en/authentication (fetched 2026-11-03)
- [memory]: https://code.claude.com/docs/en/memory (fetched 2026-11-03): auto memory location,
  200 lines / 25KB loaded, `autoMemoryEnabled`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY`,
  `autoMemoryDirectory`
- [systemd.resource-control]: local man page, systemd 259 (`man systemd.resource-control`,
  `AllowedCPUs=` and `Delegate=`), read 2026-11-03
- `/etc/apparmor.d/bwrap-userns-restrict` and `/etc/apparmor.d/bwrap` (Ubuntu packages), read
  2026-11-03
- `@anthropic-ai/sandbox-runtime` 0.0.81: npm package README (read locally from the scratch
  install), Apache-2.0. Repository https://github.com/anthropics/sandbox-runtime: not opened.
- bubblewrap 0.11.1 (Ubuntu package): LGPL-2+ (`/usr/share/doc/bubblewrap/copyright`).
  Running it as an external tool is compatible with Harness; nothing is linked or shipped.
- socat 1.8.1.1 (Ubuntu package): needed only for `srt` / the native sandbox. Licence not
  checked.
