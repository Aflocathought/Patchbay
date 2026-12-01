# automap

Generates a `bml-map-pack-v2` pack (docs/maps.md) for a Bitwig build that has no official map, from the previous build's pack and the two `bitwig.jar` files. Pure Python 3, no dependencies, offline; it never runs Bitwig and never writes into a BML install.

## What it does

1. Matches every class, field and method of build X to build Y from the bytecode: structure, strings, constants, call graph, field use and overrides.
2. Carries every remap of X's pack through that match, so Y's pack gets `S__Y` for the same sources S as X's pack, plus `X__Y`.
3. Re-decides every name an installed mod uses (hook `target`, `match.target`, `ADD_METHOD` `from_target`, `opens`, every `uses.tsv` row) with the checks BML's preparation makes: descriptor through the class match, static or instance, and for hooks that rewrite a call or field access, the new body must still contain the matched call. A name is accepted only when one candidate clearly wins. Otherwise it is **flagged** and its row left out, so BML reports the mod as not available on that version instead of loading a wrong guess.

Steps chain: official pack → next build → next build. Each step needs only the previous pack and two jars. A step may also change platform (e.g. macOS 6.1 → Windows 6.1), so Windows and Linux chains can start from a macOS pack.

The output is a normal pack folder, named `<build>-auto1` with `version` `0.0.0-auto`, so it can't be mistaken for an official one:

```
OUT/chain/<build>-auto1/   map.json, builds.json, remap/*.tsv.gz
OUT/chain/<build>-auto1.confidence.tsv.gz   every row with its confidence and whether it was written
OUT/log.txt                per step: match coverage, per mod accepted / flagged refs with the reason
OUT/chain-report.json      the same as data (python3 -m automap.summary OUT/chain-report.json prints tables)
```

Rows below confidence 0.5 are not written to the pack. Every mod reference gets a decision in the log: accepted, or flagged with the reason.

## Run

From `tools/automap/`, with `BML_INSTALL` set to an unpacked BML install (its `maps/` are the official packs, its `mods/` the mods to check; `--maps` and `--mods-dir` override them):

```sh
export BML_INSTALL=~/BML-0.36.0-dev.17-macos

# one step: official macOS 6.1.7 pack + two jars -> macOS 6.1.8 pack (about 5 minutes)
python3 -m automap chain \
  --build macos-6.1.7 <6.1.7>/bitwig.jar \
  --build macos-6.1.8 <6.1.8>/bitwig.jar --out /tmp/am

# would each mod be available with it? (same rule as BML's preparation, docs/maps.md step 6)
python3 validate_mods.py /tmp/am/chain/macos-6.1.8-auto1
```

More `--build KEY JAR` pairs make a longer chain; the first build must have an official pack. Build keys are as in `builds.json` (`macos-6.1.8`, `windows-6.1.8`, `linux-6.1.8`).

`validate_mods.py PACK [MODS_DIR...]` checks the pack's hashes, finds each mod's `built_against` build in `builds.json`, the remap to the target, and a row for every name the mod needs. One line per mod; exit code 1 if any mod would be unavailable. It works on official and generated packs alike, folder or ZIP.

`python3 -m automap.derive --pack <maps>/macos-6.1.4-map1 --platform windows --out DIR` builds a Windows (or Linux) reference pack from official data only: each macOS pack for V also carries `windows-V__macos-V` and `linux-V__macos-V`, and inverting them gives `S__windows-V`. These are used to score the Windows and Linux steps below.

Tests (no Bitwig jars needed; the ones that compile small Java fixtures skip without `javac`):

```sh
python3 -m unittest discover -s tests
```

## Results

All runs offline on real `bitwig.jar` files, against 54 mods (44 from the BML release, 10 third-party). "Checked" means the accepted name was compared with an official map (macOS steps) or with a reference built only from official remaps (Windows/Linux, `automap.derive`). "Wrong" means accepted and different from it.

| Chain | Steps (scored) | Mod refs accepted | checked | wrong | flagged |
|---|---|---|---|---|---|
| macOS 6.1 → 6.1.10 | 13 (6) | 75088 | 33234 | **0** | 6 |
| Windows 6.1 → 6.1.10 | 20 (4) | 115352 | 19711 | **0** | 9 |
| Linux 6.1 → 6.1.10 | 20 (4) | 119543 | 23908 | **0** | 9 |
| Windows 6.1.x → Linux / macOS 6.1.x (x = 4, 7) | 4 (4) | 22131 | 22131 | **0** | 0 |

Whole map (every row, not only what mods use), worst scored step: precision 0.9996 classes / 0.9981 fields / 0.9995 methods over the rows the official map has; recall 95–99 %. Most missing rows are code that changed, which the official maps often leave out too.

All flags are names that don't exist in the earlier build: `Ef.cfM` (used by one mod) and one `hoV.beI` overload (used by two) were added in 6.1.3, and the official 6.1–6.1.2 packs have no row for them either.

Availability with `validate_mods.py`:

| Pack | Mods available |
|---|---|
| official macOS 6.1, 6.1.1, 6.1.2 | 53 / 54 (one mod needs `Ef.cfM`, added in 6.1.3) |
| official macOS 6.1.3, 6.1.4, 6.1.7 | 54 / 54 |
| generated 6.1, 6.1.1, 6.1.2 (macOS, Windows, Linux) | 53 / 54, the same mod |
| generated 6.1.3 … 6.1.10 (macOS, Windows, Linux) | 54 / 54 |

BML's own `loader/prepare-mod.sh`, run offline against the generated macOS 6.1.10 pack: `PREPARE_OK` for every mod except `bte-theme-loader`, which fails the same way with an official pack when no theme is installed.

## Limits

- Generated packs are verified on what mods use, not reviewed row by row. Rows nobody uses are best effort (precision above).
- A name added after the build the chain started from is flagged, never guessed; mapping it needs a person or a newer starting pack.
- It renames, like the official maps. Code Bitwig changed shows up as a flag, not an adapted hook.
