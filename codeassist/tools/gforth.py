"""Run and debug Forth code with the Gforth interpreter.

Executes a Forth snippet or a ``.fth`` file using the installed Gforth, captures
stdout/stderr and the exit code, filters Gforth's boot banner, and reports the
result or the exact compile/runtime error. Optionally decompiles a word with
``see``.
"""

import asyncio
import logging
from pathlib import Path

from . import Tool, ToolResult, tool_error
from .security import WorkspaceViolationError, validate_path

log = logging.getLogger(__name__)

# Exact boot-banner lines printed by Gforth before any user output. Matched by
# prefix so real program output that merely mentions "Gforth" is preserved.
BANNER_PREFIXES = (
    "Gforth ",
    "Gforth comes with ABSOLUTELY NO WARRANTY",
    "Type `bye' to exit",
    "Type `help'",
)
SEE_MARKER = "__CODEASSIST_GFORTH_SEE__"
DEFAULT_TIMEOUT = 30


def _filter_banner(text: str) -> str:
    """Drop Gforth's boot banner lines, keeping real program output/errors."""
    return "\n".join(
        line for line in text.splitlines()
        if not line.startswith(BANNER_PREFIXES)
    ).strip()


class GforthTool(Tool):
    name = "gforth"
    description = (
        "Run and debug Forth code with the Gforth interpreter. Execute a Forth "
        "snippet or .fth file, capture stdout/stderr and the exit code, filter "
        "the boot banner, and report success or the exact compile/runtime error. "
        "Optionally decompile a word with `inspect_word`."
    )
    workspace = Path(".")
    parameters = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": (
                    "A Forth snippet to execute, e.g. ': square ( n -- n*n ) "
                    "dup * ; 7 square . cr'. Provide this OR file_path, not both."
                ),
            },
            "file_path": {
                "type": "string",
                "description": (
                    "Path to a .fth file to run (relative paths resolve against "
                    "the workspace). Provide this OR code, not both."
                ),
            },
            "timeout": {
                "type": "integer",
                "description": (
                    "Maximum seconds to wait for Gforth to finish. Default 30."
                ),
            },
            "inspect_word": {
                "type": "string",
                "description": (
                    "If set and the run succeeds, append the decompiled "
                    "definition from `see <word>`."
                ),
            },
        },
        "required": [],
    }

    async def _run(self, args: list[str], timeout: int) -> tuple[str, str, int]:
        """Run Gforth with ``args``; return decoded stdout/stderr and exit code.

        ``stdin`` is closed so Gforth cannot fall into its interactive prompt,
        and the process is killed (not leaked) when the timeout expires.
        """
        proc = await asyncio.create_subprocess_exec(
            "gforth",
            *args,
            cwd=str(self.workspace),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        return (
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
            proc.returncode,
        )

    async def execute(
        self,
        code: str = "",
        file_path: str = "",
        timeout: int = DEFAULT_TIMEOUT,
        inspect_word: str = "",
    ) -> ToolResult:
        """Run Forth code via Gforth and return a formatted result.

        Parameters
        ----------
        code : str
            A Forth snippet to execute (e.g. ': sq ( n -- n*n ) dup * ; 7 sq . cr').
            Provide this OR file_path, not both.
        file_path : str
            Path to a .fth file to run. Relative paths resolve against the workspace.
        timeout : int
            Maximum seconds to wait for Gforth (default 30).
        inspect_word : str
            If set and the run succeeds, append the decompiled definition of this
            word from `see <word>`.
        """
        code = (code or "").strip()
        file_path = (file_path or "").strip()
        inspect_word = (inspect_word or "").strip()

        if not code and not file_path:
            return tool_error(
                "provide either `code` (a Forth snippet) or `file_path` (a .fth file)."
            )
        if code and file_path:
            return tool_error("pass only one of `code` or `file_path`, not both.")

        if inspect_word and any(ch.isspace() for ch in inspect_word):
            return tool_error("inspect_word must be a single word name (no spaces).")

        try:
            timeout = int(timeout)
        except (TypeError, ValueError):
            return tool_error("timeout must be an integer number of seconds.")
        if timeout <= 0:
            return tool_error("timeout must be greater than zero.")

        workspace = Path(self.workspace)
        if not workspace.is_dir():
            return tool_error(f"workspace directory not found: {workspace}")

        is_file = bool(file_path)
        if is_file:
            candidate = Path(file_path)
            if not candidate.is_absolute():
                candidate = workspace / candidate
            try:
                fp = validate_path(str(candidate), workspace)
            except WorkspaceViolationError as exc:
                return tool_error(str(exc))
            if not fp.is_file():
                return tool_error(f"file not found: {fp}")
            base_args = [str(fp)]
        else:
            base_args = ["-e", code]

        # `see` runs in the same process as the definition: a word defined by a
        # snippet is gone by the time a fresh process starts. The marker splits
        # program output from the decompilation that follows it.
        if inspect_word:
            args = [
                *base_args,
                "-e", f".( {SEE_MARKER} ) cr",
                "-e", f"see {inspect_word} bye",
            ]
        else:
            args = [*base_args, "-e", "bye"]

        kind = "file" if is_file else "snippet"
        try:
            stdout_raw, stderr_raw, rc = await self._run(args, timeout)
        except FileNotFoundError:
            return tool_error(
                "gforth was not found on PATH. Install it (see the `gforth` "
                "skill) or ensure it is on PATH, then retry."
            )
        except asyncio.TimeoutError:
            return tool_error(
                f"gforth timed out after {timeout}s while running {kind}. "
                "Check for an infinite loop or raise the `timeout`."
            )
        except OSError as exc:
            return tool_error(f"failed to launch gforth: {exc}")

        stdout = _filter_banner(stdout_raw)
        stderr = _filter_banner(stderr_raw)

        see_part = ""
        if inspect_word:
            # If the marker is present, the program itself ran to completion;
            # a failure after it is the `see` lookup failing, not the program.
            if SEE_MARKER in stdout:
                stdout, see_part = stdout.split(SEE_MARKER, 1)
                stdout = stdout.strip()
                see_part = see_part.strip()
                program_ok = True
            else:
                program_ok = rc == 0
        else:
            program_ok = rc == 0

        out = [f"Gforth run ({kind}) — exit code: {rc}", ""]
        if stdout:
            out.extend(["-- stdout --", stdout])
        if stderr:
            out.extend(["-- stderr --", stderr])
        out.append("")
        out.append("Status: OK" if program_ok else f"Status: FAILED (exit {rc})")

        if inspect_word:
            if see_part:
                out.extend(["", f"-- see {inspect_word} --", see_part])
            elif not program_ok:
                out.extend(["", f"-- see {inspect_word} skipped: run failed --"])
            else:
                out.extend([
                    "", f"-- see {inspect_word} failed --",
                    "the word is not defined or could not be decompiled",
                ])

        return ToolResult(output="\n".join(out), error=not program_ok)
