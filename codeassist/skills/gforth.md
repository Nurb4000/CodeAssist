---
name: gforth
description: Write, run, and debug Forth programs with Gforth — conventions, verified constructs, common pitfalls, and a run/test loop
slash: gforth
---

# Gforth / Forth Coding Skill

Use this skill when the user wants to write, run, or debug **Forth** code using
**Gforth**, a free implementation of Standard Forth. It covers Forth
conventions, constructs verified against the installed build, common pitfalls,
and a run/test loop.

## Tooling

Prefer the **`gforth` tool** over a raw shell command. It runs in the workspace,
closes stdin so Gforth cannot drop into an interactive prompt, filters the boot
banner, and reports stdout, stderr, and the exit code:

```json
{"code": ": square ( n -- n*n ) dup * ; 7 square . cr"}
{"file_path": "program.fth"}
{"code": ": sq ( n -- n*n ) dup * ;", "inspect_word": "sq"}
```

- `code` **or** `file_path` (not both). Relative paths resolve against the workspace.
- `timeout` defaults to 30 seconds; raise it for long computations.
- `inspect_word` appends the decompiled definition from `see <word>` after a
  successful run.
- A non-zero exit (compile or runtime error) is returned as an error result; the
  exact Gforth error is included.

Shell fallback:

```bash
gforth program.fth                      # run a file
gforth -e ': square dup * ; 7 square . cr' -e bye
```

Pass `bye` as a **separate `-e` argument** (or as the last word inside the
snippet). A bare `bye` CLI argument is treated as a filename, not as Forth code.

Verify the interpreter and version before assuming an extension exists:

```bash
gforth --version
gforth -e 'see word-name' -e bye
```

## Forth Conventions (always follow these)

- **Postfix / Reverse Polish.** Operands precede the operator: `3 4 +` -> 7.
  There are no parentheses for grouping.
- **Stack-effect comments.** Put an accurate `( in -- out )` comment right after
  every word name, preceded by a space: `: square ( n -- n*n ) dup * ;`. They are
  the primary documentation and the main correctness guardrail.
- **Colon definitions.** `: name ( ... -- ... ) body ;`. Keep words small and
  factored; one clear responsibility each.
- **The dictionary is the state.** Data lives on the data stack, loop/control
  state on the return/control stack. Do not hoard values across long words; use
  a `variable` or locals instead.
- **Case-insensitive**, whitespace/token delimited. `\` starts a line comment;
  `( ... )` is a comment (do not omit the space after `(`).
- **Strings.** Use `s" ... "` for a string (address + length) and `." ... "` to
  print one. A bare `"..."` is **not** a string literal.
- `.` prints a value followed by a space; `cr` emits a newline.

## Verified Constructs

These were tested with the packaged Gforth (0.7.3 on Debian/Ubuntu). Prefer them
unless the user's build is known to differ.

### Arithmetic & stack manipulation
```forth
: square ( n -- n*n ) dup * ;       \ 7 square . -> 49
3 4 + .                              \ 7
10 3 mod .                           \ 1
1 2 swap . . cr                      \ 1 2 (then swap leaves 2 1)
```

### Conditionals — use an explicit `then`
Rename to avoid collisions with standard words such as `max`, `abs`, and `sign`:
```forth
: my-max ( n n -- max ) over over > if drop else swap drop then ;
: signum ( n -- -1/0/1 ) dup 0 < if drop -1 else 0 > if 1 else 0 then then ;
: my-abs ( n -- |n| ) dup 0 < if negate then ;
```

Every `if` needs a matching `then`, including after `else`. Do not rely on `;`
to close an unfinished control structure.

### Counted loops — DO/LOOP
`do` takes **`( limit start -- )`**, so `5 0 do` counts 0 through 4:
```forth
: zero-to-four ( -- ) 5 0 do i . loop ;          \ 0 1 2 3 4
: sum1to ( n -- s ) 0 swap 1 + 1 ?do i + loop ;  \ 5 sum1to . -> 15
: evens ( -- ) 10 0 do i . 2 +loop ;             \ 0 2 4 6 8
```
`?do` skips the body when `start >= limit`; `+loop` steps by the value on the
stack. `unloop` exits a loop early. Inside a loop, `i` is the current index.

### BEGIN loops
Both forms work and are the clearest choice when the number of iterations is not
known up front:
```forth
: countdown ( n -- ) begin dup 0 > while dup . 1 - repeat drop ;
: count-up ( n -- ) begin dup . 1 + dup 3 > until drop ;
```

### Recursion — use `recurse`
```forth
: rfact ( n -- n! ) dup 1 > if dup 1 - recurse * else drop 1 then ;
```
A word is not in the dictionary until its `;`, so naming the word inside its own
body raises `Undefined word`. Use `recurse`.

### Locals
```forth
: my-add ( a b -- s ) { a b } a b + ;   \ 3 4 my-add . -> 7
```
Locals are a Gforth extension; keep them short-lived and do not mix them with
complex stack choreography.

### File I/O — check the IOR with `throw`
`open-file` / `create-file` return `( file-id ior )`; `throw` raises on a
non-zero IOR. `create-file` creates or truncates; `open-file` with `r/o` reads an
existing file.
```forth
\ Read a file (buffer must be allocated first; buffer: is not available here)
create buf 4096 allot
s" data.txt" r/o open-file throw constant in
buf 4096 in read-file throw buf swap type
in close-file throw

\ Create/truncate and write
s" out.txt" w/o create-file throw constant out
s" hello" out write-file throw
out close-file throw
```
A successful read returns the byte count; `read-file` consumes the address and
length, so push the buffer address again (`buf swap type`) before printing.

### Inspection
```forth
see word-name     \ decompile a word
.s                \ show the data stack without consuming it
words             \ list dictionary words (very long)
```

## Common Pitfalls

1. **Bare `"..."` is not a string.** Use `s" ... "` or `." ... "`.
2. **DO/LOOP order is `( limit start )`.** `5 0 do` counts 0..4; `0 5 do` starts
   at 5 and counts upward, often looping forever.
3. **Self-reference needs `recurse`.** A word cannot call itself by name until
   after `;`.
4. **`bye` as a CLI argument is a filename.** Use `-e bye` or end the snippet
   with `bye`.
5. **`.` leaves a trailing space.** Use `cr` for a newline and trim when
   comparing output.
6. **Not every Gforth extension is present.** The packaged 0.7.3 build lacks
   `string+`, `pwd`, `which`, `under`, `n@`, `nvar:`, and `buffer:`. Use `char+`,
   `variable`, and `create ... allot` instead, and confirm any other word with
   `see`.
7. **Shell users see the boot banner.** The `gforth` tool filters it; when
   invoking Gforth directly, discard lines starting with `Gforth ` or
   `Gforth comes with`, plus its `Type ... to exit` hint.
8. **File writes need the right open mode.** `open-file` with `w/o` writes at the
   start but does **not** truncate an existing file; use `create-file` to
   replace it.
9. **Do not redefine standard words.** Names such as `max`, `abs`, `sign`, and
   `zeros` already exist; redefining them can break other code. Pick a distinct
   name (`my-max`, `signum`, ...).

## Quick Correctness Checklist

Before declaring a snippet working:
- [ ] Every definition has an accurate `( in -- out )` stack effect.
- [ ] Every `if` / `else` has a matching `then`.
- [ ] Counted loops use `( limit start )` order and the intended bounds.
- [ ] Recursion uses `recurse`, not a self-referential name.
- [ ] Strings use `s" ... "` / `." ... "`, not bare quotes.
- [ ] Exotic extension words were confirmed with `see` on this build.
- [ ] The snippet or file was run and the exit code checked.

## Workflow

1. **Clarify** the task and the expected output.
2. **Write** small, factored words with correct stack effects.
3. **Run** the `gforth` tool with `code` (or `file_path`) and check the exit code.
4. **Verify** the output; if wrong, inspect with `inspect_word`, `see`, `.s`, or
   `words`.
5. **Iterate** on failures, respecting the pitfalls above.
6. **Report** the result and any build-specific caveats.

## Install (if Gforth is missing)

The `gforth` tool runs wherever CodeAssist runs, so install Gforth on that host
or on the test VM you use for verification. The Docker image in this repo
intentionally does **not** bundle Gforth; do not rely on a stock container
having it.

Some distro releases package Gforth (for example Debian 12/bookworm):

```bash
sudo apt-get update && sudo apt-get install -y gforth
gforth --version
```

Others do not: Debian 13/trixie ships only `pforth`. In that case build Gforth
from source into a persistent location such as `/usr/local` (never a temporary
directory):

```bash
sudo apt-get update && sudo apt-get install -y \
    xz-utils build-essential autoconf automake libtool bison flex \
    libffi-dev libiberty-dev binutils-dev
cd /usr/local/src
sudo curl -fsSL \
    https://www.complang.tuwien.ac.at/forth/gforth/Snapshots/current/gforth.tar.xz \
    -o gforth.tar.xz
sudo tar xJf gforth.tar.xz
cd gforth-*
sudo ./configure --prefix=/usr/local
sudo make -j"$(nproc)"
sudo make install
hash -r && gforth --version
```

In a Docker deployment, either run CodeAssist on the host with Gforth installed
or supply Gforth yourself in a custom image; the stock image will not include
it.
