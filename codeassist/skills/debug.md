---
name: debug
description: Step-by-step debugging workflow
slash: debug
---

# Debug Skill

Use this skill when the user reports a bug or error. Follow this systematic debugging process.

## Steps

1. **Reproduce the issue**
   - Ask the user for the exact steps to reproduce
   - Use `shell` to run the failing command
   - Capture and analyze the error output
   - Note the exact error message, stack trace, and file/line numbers

2. **Isolate the cause**
   - Read the file(s) mentioned in the stack trace
   - Use `grep` to search for related error patterns
   - Use `read` to examine the failing code and its surrounding context
   - Check recent changes with `git log` and `git diff`
   - If the cause predates the current changes, confirm with `git blame` or a clean-baseline check; record `file:line`, repro, impact, and the evidence. "Pre-existing" is attribution, not a reason to dismiss the bug

3. **Form a hypothesis**
   - Based on the evidence, form 1-3 hypotheses about the root cause
   - Use `question` tool to share your hypotheses with the user
   - Prioritize the most likely hypothesis

4. **Test the hypothesis**
   - Add debug logging or use `shell` to run diagnostic commands
   - Use `symbol_search` to trace data flow through the code
   - Verify the hypothesis with concrete evidence

5. **Implement the fix**
   - If the bug predates your changes, fix it here only when the fix is small, low-risk, and aligned with the current task; otherwise leave it unchanged and add a `todo` item to document it as a follow-up
   - Use `diff_preview` to show the proposed fix before applying
   - Apply the fix with `edit` (prefer surgical changes)
   - Run `test_runner` to verify the fix works (remote VM by default; check the reported target). If dependencies are missing on the VM, install them on the VM with `sudo` and rerun there; do not rerun locally as a workaround
   - Check that no existing tests were broken

6. **Verify the fix**
   - Run the original failing command to confirm it's fixed
   - Run the full test suite with `test_runner`
   - Include any newly found bugs in the final report with location, repro, impact, and whether they predate your changes, even when you did not fix them
   - Use `question` tool to ask the user to confirm the fix

## Debugging Tips

- Start with the error message — it usually contains the key clue
- Check the simplest explanation first (typos, missing imports, wrong paths)
- Use `grep -r "TODO\\|FIXME\\|HACK" --include="*.py"` to find known issues
- If the bug is in a dependency, check the dependency's issue tracker with `websearch`
