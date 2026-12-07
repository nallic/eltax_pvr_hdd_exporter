# eltax_hdd_exporter

Recover video recordings from a hard disc written by a set-top recorder that uses the
"LSI VR HDB0" recording format — including recordings the recorder has deleted, and
recordings whose data the recorder scattered across the disc.

The disc's own directory says what was recorded, when, and how long it is, but it does not
say *where the data lies*.  That is the whole problem with these discs: the pictures and
sound sit in one big pool that holds no index, no chapter marks and nothing to say which
pack belongs to which recording, and the recorder reuses the pool's blocks as it goes.  This tool works the positions out from the
disc's own numbers — the stream clock that every pack carries, and the sound stream's frame
grid — and writes out the recordings byte for byte, exactly as they were written.

Where the disc leaves more than one answer, the tool says so instead of picking one.  It
never invents material: what it writes, it can show the disc holds.

`Disc_layout.md`, in this folder, explains the format and how the reasoning works.


## What this format is, and whose discs it reads

The names written on the disc are LSI Logic's, not the name on the shop shelf.  The master header
carries the label `LSI_VR_HDB0`; in a small area 256 MiB into the disc sit `TFS2`, `CRedundantABS`
and `CLsiPMABS`, the last two each followed by `Copyright LSI Logic, Inc. 2004`, with copies of all
of them kept elsewhere on the disc.  LSI Logic made the chip and the software; the rest of the
recorder — the case, the front panel, the on-screen menus — was built around that board by whoever
sold the machine.

Two layers share the disc:

- **TFS2**, named after the signature above, is the recorder's own file system.  It keeps a small
  catalogue: `/VR_MANGR.IFO`, and one pair of files per recording session under `/rtav/`, named
  `VOB00001.ttm` and `VOB00001.vtm` and so on.
- **The pool**, which is most of the disc, is where the recorded MPEG-2 packs go, filled a 16 MiB
  block at a time.  This is the layer the tool reads, and the reason recovery here is a hard
  problem: the catalogue names the session files but, on the disc this was written against, records
  nothing about where their data lies.  So the tool finds recordings from the stream clock that
  every pack carries — which works whether or not the catalogue is up to date, and therefore works
  on recordings the recorder has deleted.

The same software reached the market in machines of several brands, because several brands bought
the same board.  An independent account of one of them — a Salora HDD2510, written up in 2008 and
archived at
<https://web.archive.org/web/20110607040813/http://jeroent.com/salora/?cat=4> — finds the same
things in the same places as this disc does: `CRedundantABS` and `CLsiPMABS` at `0x10004000` and
`0x10004200`, the `TFS2` signature at `0x100051E0`, a catalogue of 2,048 entries of 512 bytes
beginning at `0x10005600` with names in 16-bit Unicode, the same `/rtav/VOB…` file names, a
recording-name entry whose 64-byte title is followed by an 80-byte source name — which is where this
tool reads `SCART` and `F-COMP` from — and picture data in 16 MB blocks beginning at addresses
ending `71ee00`.  That last detail is the same as here: 1,536 bytes into the 2,048-byte pack line,
which is the phase of this disc's pool too.  A reader's comment on the same page reports "the same
file-system (TFS2 by LSILogic)" in a hard-disc recorder badged Sencor.

The machine this format was worked out from is an **Eltax DVR-555HD** from 2005, sold in Denmark.
Its board carries three labels: `LSI LOGIC`, `MODEL:PVR-1000.PCB` and `DVR-555HDA`.  None of that
reaches the disc: nothing the recorder writes names the machine it runs on, only LSI's own strings,
so a disc of this family can arrive with no clue on it about where it came from.

Which is why this tool asks nothing about brands.  It finds the header by its label rather than by
assuming where it sits, and takes its geometry — block size, pack-grid phase, recording rates — from
the disc in hand.  A disc from a differently badged machine of the family ought to read the same
way; it has only been tested on this one, and a disc that is not this format is refused with exit
code 3 rather than guessed at.

To see whether a disc is of this kind without the tool, look for the labels in the first few hundred
megabytes — where they lie depends on the capacity, which is why the tool searches rather than
assuming:

```
dd if=/dev/sdb bs=1M count=600 2>/dev/null | grep -a -o -m3 -E 'LSI_VR_HDB0|TFS2|CRedundantABS'
```

Anything at all coming back means the bookkeeping of this format is on the disc.  The recordings
themselves still have to be worked out, which is the rest of this README.


## What you need

- Python 3.9 or newer, and `numpy` (`pip install numpy`).  Nothing else.
- The disc, or an image of it.  Either works: a file made by `dd`, a partition, or a whole
  device.  It is opened read-only and never written to.
- Optional, only for `--decode-check`: an `ffmpeg` executable.

Reading a whole device usually needs permission: run it with `sudo`, or as a user in the
group that owns the device node.


## Start here

Two commands.  The first one reads the whole disc once; it is the slow part, and it only
has to be done once.

```
python3 eltax_hdd_exporter.py -s disc.json /dev/sdb        # or:  /path/to/image.img
python3 eltax_hdd_exporter.py -i disc.json -l              # what is on it, and how sure
```

The first writes an *analysis index* — a JSON file holding everything the tool worked out from
the disc: the recordings it found, where each one's pieces lie in the pool, and how much
confidence each answer carries.
On a 149 GiB disc the read itself takes about a minute and a half, and matching the
recordings to what was read took ten minutes on the disc this was tested with — the deeper
the pool has been re-used, the longer it runs, and it says which recording it is still
working on.  After that, listing costs a fraction of a second and touches no disc at all.

Then pick what you want and write it out:

```
python3 eltax_hdd_exporter.py -i disc.json -x 3,7,12 -o out DISC    # three recordings
python3 eltax_hdd_exporter.py -i disc.json --all -o out DISC         # everything recoverable
python3 eltax_hdd_exporter.py -i disc.json --verify -o out DISC      # prove files vs disc
```

The numbers come from the listing.  `-o` says where the files go, and the argument at the
end is always the disc — the image or device to read it from.

If you would rather not think about the index at all, `--scan-now` does both steps in one
command and keeps the index in the output directory as `index.json`:

```
python3 eltax_hdd_exporter.py --scan-now --all -o out DISC
```

That is worth doing once, though: keeping the index separate means the long read can be run
with elevated permission and everything afterwards, including the listing, repeated as an
ordinary user without touching the disc again.


## What comes out

Files begin with when the recording was made, as the disc itself recorded it, so a directory
sorted by name is a directory sorted by recording date:

```
2011-06-14_2030_06_THE_HOLIDAY_2467480packs_complete.mpg
2014-08-04_2110_07_A_FILM_TO_KEEP_466944packs_partial.mpg
undated_44_untitled_278528packs_partial.mpg
```

That is `date_time_listing-number_title_pack-count_verdict`.  The listing number stays in the
name because two recordings can share a minute and a title, and because it is the number `-x`
takes.  A recording whose title entry the recorder has overwritten, and so has no date, gets
`undated` and sorts after the dated ones.

The files are the recording's own packs, exactly as they are on the disc: nothing added,
nothing re-ordered, nothing re-encoded.  That means they can be compared byte for byte against
another recovery, and hashed as evidence.  It also means a `partial` file may begin or end in
the middle of a picture group, and a player will show a jump there rather than a smooth cut.

Alongside them:

| File | What it is |
| --- | --- |
| `manifest.json` | every file, its length, its SHA-256, and the byte ranges of the disc it was made from |
| `provenance.tsv` | the same in spreadsheet form, one line per recording, with the verdict, the rule that produced it, and where bytes are shared with another recording |
| `report.txt` | the plain-language summary: what was recovered, what the disc could not decide, and what each verdict means |

Two recordings sometimes turn out to have byte-identical recovered data — the same programme
recorded twice, or two entries the disc cannot tell apart.  By default the second one is a
hard link to the first rather than a second copy, and `provenance.tsv` records that.
`--same-content copy` writes both; `--same-content skip` writes only the first and lists the
rest.


## The four verdicts

| Verdict | What it means | What is written |
| --- | --- | --- |
| `complete` | exactly one placement of the data fits everything the disc says about this recording | the whole recording |
| `partial` | several placements fit; they agree on some pieces and disagree on others | the pieces every candidate agrees on, which are this recording's bytes whichever candidate is right — a stated percentage of the declared length, and never more |
| `conflicting` | the disc's own numbers contradict each other: no set of pieces has the declared length, endpoints and time span at once | nothing |
| `unresolved` | the search ran out of budget, so the candidate list is not final and even an agreement between its entries would not be sound | nothing; raise `--cap` and scan again |

A `partial` recording that shows `nothing` in the listing is the same verdict taken to its
limit: its candidates exist, but they have no pack in common, so nothing can be claimed for
it yet.

Nothing is ever written that the disc does not support.  If 60 % of a recording is claimed
by every candidate and the rest is spread over alternatives, you get the 60 %, and
`provenance.tsv` says so — you do not get a plausible-looking whole file.


## Options

**What to do**

| Option | Meaning |
| --- | --- |
| `-s FILE`, `--pre-scan FILE` | read the disc once and write the analysis index.  The only step that reads the whole pool |
| `-i FILE`, `--index FILE` | use an index written by `-s`.  `-` reads it from standard input.  A compressed index is detected from its contents, so it works compressed, piped, or renamed |
| `-l`, `--list` | list the recordings with their numbers, the date the recorder gave them and the input they came in on.  Without `-i` this reads only the directory — instant, and no verdicts.  With `-i` it adds what can be recovered of each |
| `-x IDX[,IDX...]`, `--export` | export these recordings; give the numbers from the listing, or a recording-table offset in hex as `--json` reports it (`0x1fa09940`), or an exact title |
| `--all`, `-a` | export every recording on the disc.  Same as `--scope all` |
| `--verify` | re-read the byte ranges named in the output's `manifest.json`, hash them, and compare with both the files on disk and the hashes in the manifest.  With no manifest it re-reads the index's ranges.  Give it the same `-i`, `-o` and disc an export would take |

**Where things go**

| Option | Meaning |
| --- | --- |
| `-o DIR`, `--output` | output directory; default `./eltax_export` |
| `--same-content link\|copy\|skip` | when two recordings' recovered bytes are identical: share one file by hard link (default), write both, or write only the first.  If the filesystem has no hard links, a copy is made instead and the report says so |
| `--duplicates` | the same as `--same-content copy` |
| `--stream-map` | also write `FILE.playable.mpg`: the same bytes with a short program map at the front.  These discs carry no such map anywhere, and some players insist on one; the file with the map is for the player, the original stays exact |
| `--decode-check` | after writing, ask ffmpeg to decode each file and report how much picture it finds and how many damaged frames it met.  This is the only check that reads the recovered data *as video*, so it is independent of every hash and every number in the directory.  Needs ffmpeg: `--ffmpeg PATH` if it is not in your `PATH` |

**Which recordings**

| Option | Meaning |
| --- | --- |
| `--scope live` | the recordings the recorder's menu still showed — the default |
| `--scope listed` | those, plus ones the recorder has forgotten but whose entry survives |
| `--scope all` | everything with a usable entry, including entries whose title slot has been reused |
| `--live-only` | the same as `--scope live` |
| `--scan-now` | for a command that needs an index and was not given one: run the pre-scan then, and write the index into the output directory as `index.json` |

**How it is presented**

| Option | Meaning |
| --- | --- |
| `--detail` | with `-l`, add a section listing, for every recording the disc could not settle, the placement that was written and two of the alternatives, as runs of pool blocks |
| `--json` | machine-readable output instead of the table: the geometry, the analysis settings, every recording with its pieces and its ranges |
| `-q`, `--quiet` | no progress, no commentary |
| `--progress auto\|always\|never` | progress display.  `auto`, the default, draws bars only when the output is a terminal; piped to a file it prints a plain line every twenty seconds instead, which stays readable in a log |
| `--version`, `-v` | print the version and stop |

**Pre-scan tuning.**  These change what the analysis concludes, so they belong to `-s` only,
and the index records the values it was made with:

| Option | Meaning |
| --- | --- |
| `--cap N` | how far one recording's candidate search may go, in placements examined.  Default 8,000,000.  Raising it turns some `unresolved` verdicts into answers, and costs time: a deep search on a heavily re-used disc is slow because there genuinely are many placements that fit |
| `--tol TICKS` | how far a declared duration may be trusted, in clock ticks.  Default 450, which is half of the 0.01 s quantum the recorder writes durations in — that is its rounding, not a tuned number |
| `--step-band LO:HI` | the clock steps that still mean "the next pack of the same stream".  Measured from the disc when omitted; the default band is 146..6,480 |
| `--audio-frame N` | the size of one sound frame in bytes, which is the second test on every join.  Default 768: MPEG-1 Layer II at 256 kilobits a second, which is 24 ms of programme and the size these discs use.  A disc recorded with different sound settings needs its own value, or `--no-audio-grid` |
| `--no-audio-grid` | join pieces on the stream clock alone, dropping the second test.  Measured on a disc with 49 recordings: the candidates the disc leaves multiply by more than two, so the search costs that much more and rows run into `--cap` sooner.  Use it when a disc's sound is not written in fixed frames, not otherwise |
| `--gzip-index` | write the index compressed.  It is large and very compressible — on a disc with 49 recordings, 2.8 MiB of text becomes 300 KiB — and `-i` reads either form |
| `--jobs N`, `-j N` | read pool blocks on this many threads.  Default 4; the pass is usually limited by the source's own read speed, so this matters most for an image on fast storage.  Measured on a disc image on ordinary SATA storage: about 1.1 GiB/s, 83 s for an 89.9 GiB pool |

**Geometry, only for a disc this tool does not otherwise read.**  If a disc's structures
are not where the tool looks, or it has a different block size, point it directly:
`--header-offset`, `--table-offset`, `--toc-offset`, `--pool-offset`, `--block-size` (the
recorder's allocation unit, which decides which block of its session a recording's stated
start lies in).  `--no-pool` reads the directory only, which is all `-l` needs.


## Examples

```
# a disc in the machine: look, then read once, then export everything recoverable
sudo python3 eltax_hdd_exporter.py -l /dev/sdb
sudo python3 eltax_hdd_exporter.py -s disc.json /dev/sdb
sudo python3 eltax_hdd_exporter.py -i disc.json --all -o recovered /dev/sdb

# what is there, in a form another program can read
python3 eltax_hdd_exporter.py -i disc.json -l --json > inventory.json

# the two recordings that look most promising, with a player-friendly copy as well
python3 eltax_hdd_exporter.py -i disc.json -x 5,6 --stream-map -o out DISC

# a big recovery, then a check that has nothing to do with this tool's own arithmetic
python3 eltax_hdd_exporter.py -i disc.json --all -o out DISC
python3 eltax_hdd_exporter.py -i disc.json --verify -o out DISC
ffmpeg -i out/2011-06-14_2030_05_FILM_NIGHT_2467480packs_complete.mpg -f null - 2>&1 | tail -1
```


## When something does not work

`eltax_hdd_exporter.py` exits **0** when it did what you asked, **1** when something went
wrong on the way, **2** when the command line or the index is the problem, and **3** when
the disc is not this format.

**"no pack pool found" (exit 3).**  The tool looks for a dense, evenly spaced run of MPEG
packs and found none.  Either the disc is not a recorder disc of this format, or it is only
partly imaged, or its structures are elsewhere.  If you know where they are:
`--pool-offset BYTE`, `--header-offset BYTE`.  A disc that was imaged with the wrong sector
size will not be recognised, and should not be.

**"cannot open ...: Permission denied".**  Raw devices need permission.  `sudo`, or a group
that owns the device node.

**"the index was made from a different source".**  The index carries a fingerprint of the
disc it was built from — its size plus hashes of a few samples — so it cannot be applied to
the wrong disc by accident.  Listing with a mismatched index warns and continues; exporting
refuses, because exported bytes would be named by ranges that do not belong to this disc.
Re-run `-s` against the disc you mean.

**"the source ended early" / "is the image truncated?".**  The image stops before the pool
does.  Re-image the disc, or expect the last recordings to be unrecoverable; the tool will
not pad a recording out with invented bytes.

**A scan that was interrupted.**  Nothing is left half-written: an index is written to a
temporary name and moved into place only when it is complete.  Re-run the scan.

**The scan is slow.**  It is one long read of the pool plus a search per recording.  The
read is bounded by the disc; the search is bounded by how badly the pool has been re-used,
and the progress lines name the recording that is taking time.  `--cap` trades completeness
for time.

**A recording is `partial` and you want the rest.**  The remaining packs lie in one of the
candidate placements the report lists.  No tool can honestly tell you which candidate is
right when the disc does not; `--detail` shows what each one is, so a person can judge — and
`-x` will export the same recording again from an index made with looser settings
(`--no-audio-grid`, a larger `--cap`) if you want to see whether the picture improves.

**Privacy.**  The file names themselves, the index, the listing, `manifest.json` and
`provenance.tsv` all carry the titles and recording dates that are on the disc.  Keep them
accordingly, and consider
`--gzip-index` plus a restrictive file mode if the index will travel.
