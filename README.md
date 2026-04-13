# sclang-lint

A static linter and Language Server for SuperCollider's `sclang`.

It hand-rolls a lexer + parser for sclang (no sclang process needed at lint
time), walks the AST, and emits diagnostics for the kinds of bugs you'd
expect from a linter:

- **Easy rules** — pure AST/scope analysis:
  - unused locals and arguments
  - unused/shadowed variables
  - duplicate `var` / `arg` declarations within the same scope
  - `var` declarations that appear after the first statement of a block
    (sclang requires them at the top)
  - reads of locals that have never been assigned
  - reads of environment variables (`~foo`) that are never assigned
    anywhere in the file — catches the common nil-from-undefined-envir-var
    bug. Automatically disabled for files that do dynamic env manipulation
    (`envirPut`, `currentEnvironment.put`, ...) since those can't be
    tracked statically
  - `^` returns and assignment targets that don't make sense
  - all the syntax errors the parser catches

- **Medium rules** — using a one-time class-library dump:
  - unknown class names
  - unknown methods on a statically-known receiver class
    (`Class.staticMethod`, literals like `"foo".bar`, `this.bar`,
    `super.bar`)
  - too many positional arguments / unknown keyword arguments to a method
    whose receiver is known
  - extending an unknown class (`+ Foo { ... }`)
  - calling a getter as if it were a setter:
    `c.alpha(0.3)` when `c.alpha = 0.3` was meant
  - mixing `;` and `,` inside an array literal:
    `[1, 2; 3, 4]` actually evaluates to `[1, 3, 4]` in sclang and is
    almost always a typo
  - a method call passing a String / Symbol / Char / Function literal
    where the parameter is declared numeric — `SinOsc.ar("asd")`,
    `Env.new([0, 1, 0], \lin)`, etc. The check consults the actual method
    definition in the dumped class library: a parameter is only required
    to be numeric if its declared default is a number. So
    `SinOsc.ar("asd")` fires (`freq` defaults to `440`) but
    `ControlSpec.new(0, 1, \exp)` and `SendReply.kr(trig, \cmdName)`
    don't — `warp` defaults to `\lin` and `cmdName` to `'/reply'`, so the
    library itself says those parameters accept symbols. Runs on every
    class- and instance-method call with known metadata, not just UGens.
  - assignment used as the condition of an `if(...)` — almost always a
    `==`-vs-`=` typo
  - unreachable code after a `^return` statement
  - duplicate keys in dict / event literals:
    `(freq: 440, freq: 880)` silently drops the first value
  - `Pbind` / `Pmono` / `Pbindf` called with an odd number of positional
    key-value arguments (handles the fact that `Pmono` and `Pbindf`
    take a leading non-pair arg; splat calls like `Pbind(*pairs)` are
    correctly ignored)
  - every "unknown / undefined" warning now comes with a "did you mean?"
    suggestion — unknown class, unknown method, undefined variable,
    undefined environment variable

The medium-difficulty rules need a JSON dump of the running class library —
generated once with `sclang` itself — because sclang has no static type
information and the linter otherwise can't tell whether a method exists.

## Install

```sh
git clone https://example.invalid/sclang-lint  # or copy the directory
cd sclang-lint
pip install -e .
```

This installs two scripts:

- `sclang-lint`         — the CLI front-end
- `sclang-lint-server`  — the LSP server (stdio)

## Generate the class library dump

The medium rules need to know what classes and methods exist. Run this once
(and re-run it whenever you install/remove a Quark or class extension):

```sh
sclang scripts/dump_class_library.scd
```

That writes `~/.config/SuperCollider/sclang-lint/classlib.json`. Override
the destination with the `SCLANG_LINT_CLASSLIB` environment variable.

The dump uses `Class.allClasses` from a normally-started sclang, so it
**includes everything that's in your live class library**: the standard
SCClassLibrary, every Quark, anything under `~/.local/share/SuperCollider/Extensions`,
and any extra classpaths you've added (e.g. via your `sclang_conf.yaml`).
Re-run the dump after you install a Quark, drop in a new class file, or
bump SuperCollider — the linter only knows about classes that were present
the last time you dumped.

You can run sclang-lint without the dump — it just disables the medium rules.

## CLI usage

```sh
sclang-lint MyClass.sc                          # lint a single file
sclang-lint path/to/dir/                        # walk a directory
sclang-lint --errors-only path/to/dir/          # suppress warnings
echo '...' | sclang-lint -                      # read from stdin
sclang-lint --no-library file.sc                # skip class-library checks
```

Output format is `path:line:col: severity[code]: message`, matching gcc and
working out of the box with vim's `errorformat`.

## nvim setup

`sclang-lint-server` speaks LSP over stdio. Drop this in your `init.lua`:

```lua
vim.api.nvim_create_autocmd('FileType', {
  pattern = 'supercollider',
  callback = function()
    vim.lsp.start({
      name = 'sclang-lint',
      cmd = { 'sclang-lint-server' },
    })
  end,
})
```

That's the whole thing. Two notes on what's in (and what's NOT in) that
snippet:

- **Filetype**, not extension. With [`scnvim`](https://github.com/davidgranstrom/scnvim)
  installed, both `.sc` and `.scd` files get the filetype `supercollider`,
  so the autocmd above covers both. Don't add `'sc'` / `'scd'` to the
  pattern list — those would be file extensions, and `FileType` autocmds
  match against the filetype, not the extension, so they'd never fire.
- **No `root_dir`.** That parameter tells nvim's LSP client which buffers
  should share a single server process: buffers under the same `root_dir`
  attach to one client, buffers under different ones each get their own.
  sclang-lint is purely per-file (no workspace symbols, no cross-file
  analysis), so it doesn't matter — omitting `root_dir` makes nvim run
  the server in single-file mode, which is what you want.

scnvim and sclang-lint don't conflict. scnvim handles execution, post
window, and runtime help; sclang-lint just publishes diagnostics in the
sign column / virtual text.

### Making sure nvim can find the server

`vim.lsp.start` runs `cmd` through your normal `$PATH`, so the binary has
to be visible to nvim — and the PATH inside nvim is whatever it inherited
from the shell that launched it, **not** any venv you happened to install
into.

Check from inside nvim:

```vim
:lua print(vim.fn.exepath('sclang-lint-server'))
```

If that prints an empty string, nvim won't be able to start the server.
Fix it one of three ways:

1. **Hard-code the absolute path** in your autocmd:
   ```lua
   cmd = { '/full/path/to/sclang-lint-server' },
   ```
   Find the path with `which sclang-lint-server` from the same shell where
   you ran `pip install`.

2. **Install with `pipx`** so the binary lands in `~/.local/bin`, which is
   already on most users' PATH:
   ```sh
   pipx install /path/to/sclang-lint
   ```

3. **Symlink** the venv binary into a directory that's already on PATH:
   ```sh
   ln -s /your/venv/bin/sclang-lint-server ~/.local/bin/
   ```

### Optional: nvim-lspconfig

If you prefer registering a config through `nvim-lspconfig` instead of a
raw autocmd:

```lua
local configs = require('lspconfig.configs')
local lspconfig = require('lspconfig')

if not configs.sclang_lint then
  configs.sclang_lint = {
    default_config = {
      cmd = { 'sclang-lint-server' },
      filetypes = { 'supercollider' },
      root_dir = function() return vim.fn.getcwd() end,
      single_file_support = true,
    },
  }
end

lspconfig.sclang_lint.setup({})
```

## Other editors

`sclang-lint-server` is a vanilla LSP server, so it works with any LSP client.

- **VS Code**: a thin extension that runs `sclang-lint-server` for `*.sc`
  / `*.scd` files (similar to other language extensions).
- **Helix**: add to `~/.config/helix/languages.toml`:

  ```toml
  [language-server.sclang-lint]
  command = "sclang-lint-server"

  [[language]]
  name = "supercollider"
  scope = "source.supercollider"
  file-types = ["sc", "scd"]
  language-servers = ["sclang-lint"]
  ```

- **Emacs (eglot)**:

  ```elisp
  (with-eval-after-load 'eglot
    (add-to-list 'eglot-server-programs
                 '((sclang-mode supercollider-mode)
                   . ("sclang-lint-server"))))
  ```

## What this can't do

sclang is fully dynamic. Anything that depends on inferring the type of a
generic `obj` — UGen rate checking, `perform:`-style dispatch, `Pdef` /
`NodeProxy` magic, `doesNotUnderstand`-driven dispatch — is out of scope.
The rules consciously stay conservative on this front: when a class
overrides `doesNotUnderstand`, every method call on it is silently
accepted, so dynamic-dispatch idioms don't pollute your diagnostics.

## Diagnostics codes

| code                | severity | what it means                                            |
|---------------------|----------|----------------------------------------------------------|
| `lex`               | error    | the tokenizer found something it couldn't lex           |
| `syntax`            | error    | the parser couldn't recognize the construct             |
| `var-not-at-top`    | error    | `var` declaration after the first statement in a block  |
| `duplicate-decl`    | error    | duplicate variable / argument in the same scope         |
| `invalid-assign`    | warning  | assignment target the parser didn't understand          |
| `unused-arg`        | warning  | argument is never read; prefix with `_` to suppress     |
| `unused-var`        | warning  | local variable is never read                            |
| `shadowed`          | warning  | a name shadows the same name in an outer scope          |
| `read-before-write` | warning  | local read before being assigned                         |
| `undefined-var`     | warning  | bare name in interpreter/top-level context that isn't declared anywhere (and isn't one of `a`..`z`) |
| `undefined-envir-var` | warning | `~name` read but never assigned anywhere in the file — would return nil at runtime |
| `unknown-class`     | warning  | class name not in the dumped library                    |
| `unknown-method`    | warning  | method missing on a statically-known receiver class      |
| `bad-arity`         | warning  | too many positional arguments to a known method         |
| `unknown-keyword`   | warning  | keyword argument doesn't match any of the method's args |
| `getter-called-with-arg` | warning | `recv.name(x)` where `name` is a 0-arg getter and `name_` is its setter |
| `array-semi`        | warning  | `;` inside an array literal — only the last value survives |
| `bad-arg-type`      | warning  | method got a String/Symbol/Char/Function literal where its declared parameter default was numeric |
| `assign-in-condition` | warning | `if(x = 5)` — assignment used as an `if` condition, likely a typo for `==` |
| `unreachable`       | warning  | statement appears after a `^return` in the same block and can never run |
| `duplicate-dict-key` | warning | the same key appears twice in a `(key: val, ...)` literal |
| `pair-list-odd`     | warning  | `Pbind` / `Pmono` / `Pbindf` / `PmonoArtic` called with an odd number of (key, value) positional arguments |

## Repo layout

```
sclang_lint/
  lexer.py    — tokenizer (mirrors lang/LangSource/PyrLexer.cpp)
  ast.py      — AST node definitions
  parser.py   — hand-rolled recursive descent parser, with error recovery
  symbols.py  — class library JSON loader
  rules.py    — lint rules (easy + medium)
  cli.py      — sclang-lint command line entry point
  lsp.py      — sclang-lint-server LSP entry point (pygls)
scripts/
  dump_class_library.scd  — generates the class library JSON
```
