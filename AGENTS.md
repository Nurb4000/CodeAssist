# Project steering

## Test execution

- Run the project test suite only through `test_runner` with its default target. The configured remote test VM is the default; local container execution is a fallback used only when that VM is unreachable.
- Never run the test suite with `pytest`, `npm test`, or similar via `shell`. Do not pass `target: "local"` unless the user explicitly asks for a local comparison.
- Report the target in every result. A failing remote suite is a real failure — never rerun locally to get a pass.
- If a run fell back locally, say why (unconfigured host, SSH/auth failure, rsync failure, timeout). Treat a local fallback or missing-VM-dependency failure as an environment issue: fix VM connectivity/config, or install missing packages/toolchains on the VM (the VM account has `sudo`; the VM is normally reset between projects so deps may need reinstalling) and rerun on the VM. Do not run the suite locally to work around VM setup.

## Runtime location

- CodeAssist normally runs inside its own Docker container (often `/app`), not on a host with Docker available; nested containers are intentionally avoided.
- Do not assume `docker`/`docker compose` is available locally or try to launch containers to run tests. If the runtime location matters, verify it first (`/.dockerenv`, `/proc/1/cgroup`, `pwd`, `/app`) and adapt — local deployments are possible.

## Storage paths

- Do not use `/tmp` for persistent storage, synced work, build/test artifacts, logs, or anything sizeable. It is shared scratch space — commonly size-limited or tmpfs-backed, and periodically cleaned — not a durable location.
- Work inside the workspace. On the dedicated test VM, use its regular filesystem: `$HOME/codeassist-tests` (the configured `remote_test_vm.remote_dir`, default `~/codeassist-tests`) or another explicit path under `$HOME` / `/var/lib`. The VM is dedicated, so persistent directories are fine.
- `/tmp` is acceptable only for tiny throwaway scratch that you delete in the same session.

## Newly discovered bugs

- If you find a bug while debugging or verifying changes, do not dismiss it because it predates the current work. Verify attribution with `git diff`/`git blame` or a baseline check, then document it with `file:line`, repro, impact, and the evidence.
- Fix it directly only when the fix is small, low-risk, and fits the task; otherwise record a follow-up (todo/issue) and report it clearly. "Not from my changes" is never a reason to stay silent.
