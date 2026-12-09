---
name: gforth
description: Write idiomatic Forth — stack thinking, factoring, and patterns — then run and debug it with Gforth
slash: gforth
---

# FORTH Coding Skill (with Gforth)

Use this skill to **write good Forth** — idiomatic, well-factored, correct code —
and then run and debug it with **Gforth**, a free implementation of Standard
Forth. Craft is the primary goal: thinking in stacks, factoring words well, and
writing accurate stack effects. Gforth's build-specific quirks are secondary and
listed near the end; they only matter because of this particular build.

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

Verify the interpreter before assuming an extension exists:

```bash
gforth --version                        # the packaged Debian build is 0.7.3
gforth -e 'see word-name' -e bye
```

## Mental Model: Thinking in Forth

Before writing anything, adopt how Forth works:

- **Everything is a stack game.** Values ride the data stack. A word takes
  inputs from below its frame and leaves outputs above it. If you can't state a
  word's `( in -- out )`, you don't yet understand what it does — stop and fix
  that first.
- **Words are tiny composable verbs.** A "program" is a vocabulary of small
  words, each doing one clear thing. Resist long monolithic words; factor into
  pieces you can test in isolation.
- **The dictionary is your state.** For persistent or complex state use a
  `variable` or locals (`{ a b }`) — not a tower of stack slots. Hoarding values
  on the stack across a long word is the most common source of Forth bugs.
- **Read left-to-right, bottom-to-top.** Operands are pushed in order; the last
  thing pushed is on top. Trace every word by hand before running it.

## Core Conventions (always follow these)

- **Postfix / Reverse Polish.** Operands precede the operator: `3 4 +` -> 7, not
  `+ 3 4`. There are no parentheses for grouping; structure comes from word order.
- **Stack-effect comments are the contract.** Put an accurate `( in -- out )`
  right after every word name, preceded by a space:
  `: square ( n -- n*n ) dup * ;`. They are the primary documentation and the
  main correctness guardrail.
- **Colon definitions.** `: name ( ... -- ... ) body ;`. Keep words small and
  factored; one clear responsibility each.
- **Name words as verbs.** `print-total`, `double`, `nth-root` — not `x1` or
  `do_it`.
- **Case-insensitive**, whitespace/token delimited. `\` starts a line comment;
  `( ... )` is a comment (do not omit the space after `(`).
- **Strings.** Use `s" ... "` for a string (address + length) and `." ... "` to
  print one. A bare `"..."` is **not** a string literal.
- `.` prints a value followed by a space; `cr` emits a newline.

## Idiomatic Patterns

Prefer these idioms. They are correct Standard Forth and read cleanly.

### Arithmetic & stack manipulation
```forth
: square ( n -- n*n ) dup * ;       \ 7 square . -> 49
3 4 + .                              \ 7
10 3 mod .                           \ 1
1 2 swap . . cr                      \ 1 2 (swap leaves 2 1)
```
Learn the stack shufflers cold — `dup swap over rot -rot tuck pick` — because
clear shuffling beats clever one-liners.

### Conditionals — use an explicit `then`
Rename to avoid collisions with standard words such as `max`, `abs`, and `sign`:
```forth
: my-max ( n n -- max ) over over > if drop else swap drop then ;
: signum ( n -- -1/0/1 ) dup 0 < if drop -1 else 0 > if 1 else 0 then then ;
: my-abs ( n -- |n| ) dup 0 < if negate then ;
```
Every `if` needs a matching `then`, including after `else`. Do not rely on `;`
to close an unfinished control structure.

### Counted loops — DO / ?DO / +DO
`do` takes **`( limit start -- )`**, so `5 0 do` counts 0 through 4:
```forth
: zero-to-four ( -- ) 5 0 do i . loop ;          \ 0 1 2 3 4
: sum1to ( n -- s ) 0 swap 1 + 1 ?do i + loop ;  \ 5 sum1to . -> 15
: evens ( -- ) 10 0 do i . 2 +loop ;             \ 0 2 4 6 8
```
`?do` skips the body when `start >= limit`; `+loop` steps by the value on the
stack; `unloop` exits a loop early. Inside a loop, `i` is the current index.
Prefer counted loops for "repeat N times".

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

### Strings & output
```forth
s" hello world" type cr
." literal text with /slashes/ and : colons" cr
```

### File I/O — check the IOR with `throw`
`open-file` / `create-file` return `( file-id ior )`; `throw` raises on a
non-zero IOR. `create-file` creates or truncates; `open-file` with `r/o` reads an
existing file.
```forth
\ Read a file (allocate the buffer first; buffer: is not available here)
create buf 4096 allot
s" data.txt" r/o open-file throw constant in
buf 4096 in read-file throw buf swap type
in close-file throw

\ Create/truncate and write
s" out.txt" w/o create-file throw constant out
s" hello" out write-file throw
out close-file throw
```
`read-file` consumes the address and length and returns the byte count, so push
the buffer address again (`buf swap type`) before printing.

### Inspection
```forth
see word-name     \ decompile a word
.s                \ show the data stack without consuming it
words             \ list dictionary words (very long)
```

## Common Pitfalls

1. **Bare `"..."` is not a string.** Use `s" ... "` or `." ... "`.
2. **DO/LOOP order is `( limit start )`.** `5 0 do` counts 0..4; `0 5 do` starts
   at 5 and counts upward, often wrapping and looping forever.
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
   start but does **not** create or truncate a file; use `create-file` to create
   or replace it.
9. **Do not redefine standard words.** Names such as `max`, `abs`, `sign`, and
   `zeros` already exist; redefining them can break other code. Pick a distinct
   name (`my-max`, `signum`, ...).

## Design & Correctness Checklist

Before declaring a snippet working:
- [ ] Every word has an accurate `( in -- out )` stack effect.
- [ ] Each word does one thing; long words are factored into smaller ones.
- [ ] State that must persist uses `variable` or locals, not stack hoarding.
- [ ] Every `if` / `else` has a matching explicit `then`.
- [ ] Counted loops use `( limit start )` order and the intended bounds.
- [ ] Condition loops use `BEGIN ... WHILE ... REPEAT` or `BEGIN ... UNTIL`.
- [ ] Recursion has a base case and uses `recurse`.
- [ ] Strings use `s" ... "` / `." ... "`, not bare quotes.
- [ ] Words are named as verbs.
- [ ] The snippet or file was run and the exit code checked.

## Workflow

1. **Clarify** the task and the expected output.
2. **Design** in Forth: decide the vocabulary of small words, their stack
   effects, and how they compose. Write the stack-effect comments first.
3. **Write** small, factored words following the idioms above.
4. **Run** the `gforth` tool with `code` (or `file_path`) and check the exit code.
5. **Verify** the output; if wrong, hand-trace the stacks, then inspect with
   `inspect_word`, `see`, `.s`, or `words`.
6. **Refactor** toward smaller, clearer words once it works.
7. **Report** the result and any build-specific caveats.

## Environment Notes (verified: Gforth 0.7.3)

- The packaged interpreter on Debian/Ubuntu is **0.7.3**, not 1.0.2. Version
  claims from other machines do not transfer; check `gforth --version`.
- Verified working: `s"`/`."`, `BEGIN/WHILE/REPEAT`, `BEGIN/UNTIL`, `DO/LOOP`,
  `?DO`, `+LOOP`, `recurse`, locals `{ a b }`, `open-file`/`create-file`,
  `char+`, `.s`, `see`, and `words`.
- Missing extensions: `string+`, `pwd`, `which`, `under`, `n@`, `nvar:`,
  `buffer:`.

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
