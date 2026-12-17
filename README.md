# VitaCompanion Plus

VitaCompanion Plus is a taiHEN plugin that lets a computer on the same network
operate a PS Vita: transfer files, launch and quit applications, send
controller and touch input, capture the screen, and read, search and modify the
memory of a running game.

It is a fork of [vitacompanion](https://github.com/devnoname120/vitacompanion)
by devnoname120. Everything upstream provides is still here:

- an FTP server on port 1337;
- a command server on port 1338;
- synthetic buttons, analog sticks and touches through a small kernel module.

The fork adds, on the same command port:

- **Process memory access**: list processes, modules and memory regions; read
  and write memory; search memory for a byte pattern on the console; dump a
  range or snapshot a whole game to a file.
- **Process control**: pause and resume a game, and keep chosen values frozen.
- **Screenshots** of whatever is on screen, without the system screenshot
  shortcut.
- **A self-healing FTP server**: the plugin checks its own FTP greeting and
  restarts the server when it stops answering.
- **`tools/vcmem.py`**, a computer-side tool for value searches, pointer
  lookup and exporting results as VitaCheat codes.

The plugin files and module names are unchanged (`vitacompanion.suprx`,
`vitacompanion_kernel.skprx`), so it installs over upstream 1.11 in place.

> **This plugin can crash your console.** It writes to the memory of running
> software from kernel mode. The access rules below block the cases known to
> be fatal, but it has only been tested on one retail console. Save your game
> first, and expect an occasional hang or reboot while experimenting. Neither
> port asks for a password: anyone on your network can use them.

## Contents

- [Install](#install)
- [Quick start](#quick-start)
- [Commands](#commands)
- [Input](#input)
- [Process memory](#process-memory)
- [vcmem: searching from a computer](#vcmem-searching-from-a-computer)
- [FTP server](#ftp-server)
- [Build](#build)
- [Internals](#internals)
- [Acknowledgements](#acknowledgements)

## Install

Download `vitacompanion.suprx` and `vitacompanion_kernel.skprx` from the
[latest release](https://github.com/00INDEX/vitacompanion-plus/releases/latest),
or [build them](#build). Copy both to `ur0:/tai`, for example with VitaShell's
FTP server (press SELECT in VitaShell). Add the kernel
module under `*KERNEL` and the user module under `*main` in
`ur0:/tai/config.txt`:

```
*KERNEL
ur0:tai/vitacompanion_kernel.skprx

*main
ur0:tai/vitacompanion.suprx
```

Reboot. The kernel module is required: the user module imports its interface
and does not load it itself, so taiHEN has to load both. They must also come
from the same build, because the user module checks the kernel module's
interface version at start-up and refuses to run with a mismatched one. When updating, replace both files and reboot so no older copy
stays loaded.

To check that it is running:

```
echo version | nc IP_OF_VITA 1338
```

## Quick start

Every command is a line of text sent to port 1338. `IP` below is the console's
address.

```sh
# Launch a game, wait for it to load, press START
echo 'launch PCSH10113; wait 25s; press start; wait 150ms; release start' | nc IP 1338

# See what is running and where its memory is
echo 'ps' | nc IP 1338
echo 'maps game' | nc IP 1338

# Read 16 bytes, then write four
echo 'peek game 0x81500000 16' | nc IP 1338
echo 'poke game 0x81500000 9f860100' | nc IP 1338

# Capture the screen to a file on the console and fetch it
echo 'screenshot ux0:data/shot.bin' | nc IP 1338
curl -o shot.bin ftp://IP:1337/ux0:/data/shot.bin
```

For anything beyond single reads and writes, use
[`vcmem.py`](#vcmem-searching-from-a-computer), which wraps these commands.

## Commands

A command ends with a newline (`echo` adds one). Several commands can be
chained with semicolons and run in order; the final semicolon is optional.

| Command | Arguments | What it does |
| --- | --- | --- |
| `help` | none | list the commands |
| `version` | none | show the loaded module version |
| `launch` | `<TITLEID>` | launch an application |
| `quit` | `<TITLEID>` or `all` | quit one application, or all of them |
| `promote` | `<directory>` | install an extracted application directory |
| `reboot` | none | reboot the console |
| `screen` | `on` or `off` | turn the screen on or off |
| `nosleep` | `on`, `off` or `status` | prevent automatic suspend (on by default at boot) |
| `wait` | duration ending in `ms` or `s` | pause before the next chained command |
| `press` | input target and values | press a button, position a stick, start or move a touch |
| `release` | input target, or `all` | release one synthetic input, or all of them |
| `ps` | none | list running applications and their process IDs |
| `modules` | `<target> [file]` | list the modules and segments of a process |
| `maps` | `<target> [file]` | list the memory regions of a process |
| `peek` | `<target> <address> <length>` | read up to 512 bytes as hex |
| `poke` | `<target> <address> <hex>` | write up to 256 bytes |
| `dump` | `<target> <address> <length> <file>` | save a memory range to a file |
| `find` | `<target> <hex> [start end] [align]` | search readable memory for up to 64 bytes; print up to 128 addresses |
| `snapshot` | `<target> <file> [start end] [nopause]` | save every readable region in a range to one file |
| `pause` | `<target>` | suspend a process |
| `resume` | none | resume the paused process |
| `freeze` | `add <target> <address> <hex>`, `list`, `del <index>`, `clear` | keep rewriting a value every 50 ms |
| `screenshot` | `<file> [target]` | save the current framebuffer to a file |
| `ftp` | `status` or `restart` | show the FTP server's threads, refused connections and heap use, or restart it |
| `untar` | `<archive> <folder>` | extract a tar archive on the console into a folder |
| `df` | `[device]` | show the free and total space of a device (`ux0:` by default) |

`untar` makes copying many files fast: FTP opens a connection for every file,
so a folder of thousands of small files takes far longer than one archive of
the same size. Pack the folder on the computer, upload the archive and extract
it on the console:

```
tar --format=ustar -cf data.tar -C somedir .
curl -q -T data.tar ftp://IP_OF_VITA:1337/ux0:/data/data.tar
echo "untar ux0:data/data.tar ux0:data/somedir" | nc IP_OF_VITA 1338
echo "df ux0:" | nc IP_OF_VITA 1338
```

It handles regular files and folders of ustar archives, with names up to
255 characters through the ustar prefix field. Links, pax headers and GNU
long-name entries are skipped, so create the archive with `--format=ustar` as
above. Existing files are overwritten. The reply gives the number of files,
folders and bytes written and the number of members that could not be written.
Delete the archive afterwards if space is short.

`promote` accepts only an extracted application directory, for example
`promote ux0:data/my-homebrew`. It does not extract or install VPK files. If
the directory has no `sce_sys/package/head.bin`, compatible metadata is
generated from `sce_sys/param.sfo`, including a fallback content ID for
homebrew that omits `CONTENT_ID`.

## Input

Buttons:

```
press cross
release cross
```

Button names are `select`, `start`, `up`, `right`, `down`, `left`, `l`, `r`,
`l1`, `r1`, `l2`, `r2`, `l3`, `r3`, `triangle`, `circle`, `cross` (`x` is an
alias), `square` and `ps`.

Analog sticks take coordinates from 0 through 255, with 128 as the centre:

```
press left-stick 0 128
release left-stick
```

Front and rear touches each have four slots, numbered 0 through 3. Repeating
`press` for an active slot moves that touch. Coordinates use the Vita's raw
1920 by 1088 touch space:

```
press front-touch 0 960 544
release front-touch 0
press rear-touch 1 400 300
release rear-touch 1
```

`release all` clears every synthetic button, stick and touch.

Combined with `screenshot`, this is enough to drive menus remotely: send
input, capture, look, repeat. Each round trip takes a few seconds, so it suits
menus and scripted sequences, not action gameplay. System shortcuts handled
outside the application, such as the PS + START screenshot, are not triggered
by synthetic input.

## Process memory

A `<target>` is `game` (the running game), `shell`, or a Title ID. Addresses
and lengths are decimal or `0x` hexadecimal. Data for `poke` and `freeze` is a
hex string in memory order, so the 32-bit value 99999 is `9f860100`.

### What can be touched

Access is decided by the type of the memory block behind each page, not by
whether the address happens to be mapped:

| Memory | Read | Write |
| --- | --- | --- |
| application data: heap, module data segments | yes | yes |
| module code segments | yes | yes, as a patch |
| graphics memory | yes | no |
| everything else: device I/O, system shared libraries, unknown types | no | no |

This matters. Every process has a device I/O area mapped at `0x80000000`, and
a single byte written there powers the console off. `maps` shows the verdict
for each region as `r` (read), `w` (write) and `p` (patch):

```
0x80000000 0x00020000 0x0b100840 ---
0x81000000 0x002c7000 0x0c20d050 r-p
0x812c7000 0x0000f000 0x0c20d060 rw-
0x81500000 0x08c41000 0x0c20d060 rw-
```

The columns are address, size, memory block type and access. Only the Shell
process, where the plugin lives, may call the kernel module, and the kernel
process is never a valid target. Shell's own memory can be read but not
written.

Games are loaded at a different address on every start. A code that should
survive a restart has to be expressed relative to a module segment, which is
what `modules` is for.

### Output files

`modules`, `maps`, `dump`, `snapshot` and `screenshot` write to a file on the
console when given a path; fetch it over FTP. Without a path, `modules` and
`maps` print as much as fits in one response.

A **snapshot** starts with `VCSNAP1\0`, a 32-bit region count and one
`{address, size}` pair of 32-bit values per region, followed by the contents
of the regions in the same order. The default range is `0x80000000` to
`0xC0000000`. The process is suspended while it is copied unless `nopause` is
given. Pages that fail to read are written as zeros and counted in the reply.
A 150 MB game takes about 35 seconds to snapshot and about a minute to fetch.

A **screenshot** starts with `VCFB1\0\0\0` and 32-bit width, height, pitch
and pixel format, followed by `pitch * height` pixels of four bytes each, in
red, green, blue, alpha order. With no target it captures whichever process
owns the display, so it works in games and on LiveArea.

### Freezing values

`freeze add` writes a value immediately and then every 50 ms from a thread on
the console, so the computer does not need to stay connected. Up to 32 entries
of at most 16 bytes each. An entry is dropped once its writes keep failing,
for example after the game exits.

## vcmem: searching from a computer

`tools/vcmem.py` needs Python 3.8 or later and nothing else; with numpy
installed, whole-snapshot comparisons are faster. Set the console's address
once:

```sh
export VITA_HOST=192.168.1.20
```

A search for a known value, here 1500 gold:

```sh
python3 tools/vcmem.py search 1500        # snapshot the game and find 1500
# spend some gold in the game: 1320 left
python3 tools/vcmem.py refine eq 1320     # keep addresses that now hold 1320
python3 tools/vcmem.py list               # candidates, live values, location
python3 tools/vcmem.py poke 0x8153A2F0 99999
```

When the value is not visible, start from `search unknown` and narrow down
with `refine changed`, `unchanged`, `inc` or `dec`; `inc` and `dec` accept an
amount. Types are `u8`, `u16`, `u32` (the default), `i8`, `i16`, `i32` and
`f32`, chosen with `-t`.

| Subcommand | Purpose |
| --- | --- |
| `search <value\|unknown>` | start a search from a fresh snapshot |
| `refine <eq\|changed\|unchanged\|inc\|dec> [value]` | filter the candidates |
| `list` | show candidates with live values and whether they sit in a module or on the heap |
| `peek`, `poke`, `freeze`, `frozen`, `unfreeze` | read, write and freeze |
| `pointer <address>` | find pointers to an address in the last snapshot |
| `export <address> <value>` | print a VitaCheat `.psv` code; `--install` appends it to `ux0:vitacheat/db/<TITLEID>.psv` |
| `shot <file.png>` | save the screen as a PNG |
| `ps`, `modules`, `maps`, `pause`, `resume`, `version` | passed straight to the console |

Search state lives in `~/.vcmem/<TITLEID>/`. The first search takes a full
snapshot; once 256 or fewer candidates remain, refining reads them directly
and is nearly instant.

`export` writes addresses inside a module as module-relative codes (`$B200`)
so they survive the game moving between runs. For an address on the heap it
warns that the code will probably stop working after a restart; use `pointer`
to find a pointer in a module's data segment and pass it as
`--pointer BASE+OFFSET` to get a one-level pointer code instead.

## FTP server

Upload a file with:

```
curl -q -T somefile.zip ftp://IP_OF_VITA:1337/ux0:/somedir/somefile.zip
```

Any FTP client works. The server accepts both Vita-style paths such as
`ux0:/somedir/` and FTP absolute paths such as `/ux0:/somedir/`. It supports
passive mode with `PASV`/`EPSV`, unrestricted IPv4 active mode with
`PORT`/`EPRT`, modern and traditional directory listings, ASCII and binary
transfers, file metadata, and transfer restart and append.

Binary transfers use a fixed pool of four 64 KiB buffers, so up to four
uploads or downloads can run at once. When all four are busy the server keeps
the control connection open and replies
`450 Transfer slot unavailable; retry later.` Simultaneous reads of one path
are allowed, but an overlapping operation involving a writer is rejected with
`450 File busy.` before the destination is opened or truncated. Vita path
aliases are treated as the same file for this check: Unicode case variants, an
omitted slash after the device colon, repeated separators, and `.` and `..`
components. Case mapping uses a fixed one-to-one Unicode table, not the host
process locale.

FTP cannot advertise this limit. Set FileZilla's simultaneous-transfer and
per-site connection limits to four.

### Recovery

Upstream builds could leave the FTP port accepting connections without ever
sending a greeting, which only a reboot fixed. Every 30 seconds the plugin now
connects to its own FTP port and waits up to 10 seconds for the greeting.
After three silent probes in a row it writes the state of the FTP threads to
`ux0:data/vitacompanion_ftp.log` and restarts the server. A connection the
server closes is not counted: that happens when memory is short during large
transfers. A failed probe is only trusted once a probe has worked, so a
console where the probe cannot reach its own port never restarts the server.

Control connections idle for 10 minutes are closed, so a client that vanished
without closing its socket does not keep its slot. `ftp status` prints the
server and client threads, the plugin heap's use, peak and capacity, and the
connections the server closed right after accepting them because a client
thread could not be created or started (with the last error code) or its state
could not be allocated. `ftp restart` restarts the server at once.

Client threads have 32 KiB stacks. With the upstream 64 KiB, SceShell ran out
of memory for new client threads during long uploads with many connections,
which showed up as refused connections in `ftp status`.

To make curl send the full path instead of changing directories first, use the
double-slash form:

```
curl -q --ftp-method nocwd ftp://IP_OF_VITA:1337//ux0:/somedir/
```

## Build

You need [VitaSDK](https://vitasdk.org) with the `taihen` and `libk`
packages (`vdpm install taihen libk`), CMake and Make.

```sh
export VITASDK=/usr/local/vitasdk
export PATH="$VITASDK/bin:$PATH"
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build
```

The build produces `build/vitacompanion.suprx` and
`build/vitacompanion_kernel.skprx`. Check that the build finished without
errors before copying them: a failed build can leave an older `.suprx` next to
a new `.skprx`, and that pair will not start.

Release builds should leave `VITACOMPANION_ENABLE_LOGGING` at its default,
`OFF`, which compiles logging calls and their format strings out entirely.

For a side-by-side test build that does not take over ports 1337 and 1338,
choose other ports and another user-module name:

```sh
cmake -S . -B build/test \
  -DVITACOMPANION_FTP_PORT=1340 \
  -DVITACOMPANION_CMD_PORT=1341 \
  -DVITACOMPANION_MODULE_NAME=vitacompanion_test
```

The tests run on the computer and need only Python and a C compiler:

```sh
python3 -m unittest discover -s tests
python3 tools/test_vcmem.py
```

They exercise the command logic against a simulated process and a simulated
console. The kernel module itself can only be tested on hardware.

## Internals

**Kernel module.** Another process's memory is reached by staging every
transfer through a kernel buffer: target process, kernel, Shell. Five of the
kernel functions it needs live in libraries whose identifiers changed in
firmware 3.63, so they are looked up at start-up under both the 3.60 and the
3.63+ identifiers instead of being imported; a function that cannot be found
leaves its command unavailable instead of stopping the module from loading.
Development and testing were done on a single retail console.

**Heap.** The user module is an injected `-nostdlib` module and provides its
own 1 MiB C heap. At start-up it allocates a cached
`SCE_KERNEL_MEMBLOCK_TYPE_USER_RWDATA` block in the host process and creates a
SceLibKernel mspace over it; `malloc`, `calloc`, `realloc` and `free` use that
mspace. The memory is charged to the host process's normal budget. The FTP
transfer pool reserves 256 KiB of it.

**Adding commands.** Commands are declared in
[`src/cmd_definitions.c`](src/cmd_definitions.c); the memory commands are
implemented in [`src/memory.c`](src/memory.c) and
[`kernel/memory.c`](kernel/memory.c).

## Acknowledgements

- devnoname120 and the contributors to
  [vitacompanion](https://github.com/devnoname120/vitacompanion), which this
  fork is built on.
- xerpi for [vita-ftploader](https://bitbucket.org/xerpi/vita-ftploader/src/87ef1d13a8aa/plugin/?at=master),
  the origin of the FTP code, and cpasjuste for
  [PSP2SHELL](https://github.com/Cpasjuste/PSP2SHELL), which inspired the
  original tool.
- [vitacheat-overlay](https://github.com/Finalcheat/vitacheat-overlay) for
  showing that memory access should be gated on memory block type.

For editor integration with the command server, see
[vitacompanion-VSCODE](https://github.com/imcquee/vitacompanion-VSCODE).

Released under the MIT License; see [LICENSE](LICENSE).
