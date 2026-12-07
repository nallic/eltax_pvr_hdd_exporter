# What is on one of these discs

This describes the layout of a hard disc written by a set-top video recorder that uses the
"LSI VR HDB0" recording format, and why the recordings can be found again from the disc's own
numbers.  It is written to be read on its own: nothing here assumes you have seen the recorder,
and every size and position is something that can be checked with a hex editor or by `--list
--json` in the tool that accompanies this document.  Positions are given in bytes.


## 1. The disc as a whole

A disc of this kind carries no partition table, and nothing an operating system can mount: the
first sectors are empty and the recorder talks to the disc as a plain run of sectors, deciding
itself where everything goes.  What it puts there is a small directory near the front, one large
pool for the recorded stream, and — near both — a little of LSI Logic's own bookkeeping.

| Position | What is there |
| --- | --- |
| 0 – 268,451,839 | empty: reads as zeros |
| 268,451,840 – 274,749,439 | the file system's front matter: descriptors reading `CRedundantABS` and `CLsiPMABS`, each followed by `Copyright LSI Logic, Inc. 2004`, the signature `TFS2`, and a catalogue of file names |
| 274,749,440 – 530,601,983 | empty: reads as zeros |
| 530,601,984 | the master header |
| 530,618,368 | the recording table |
| 530,683,904 | the title directory |
| 543,184,896 – 553,976,990 | a second area of the same kind: the same descriptors and `TFS2` signature, cataloguing a different set of names |
| 553,976,991 – 62,931,666,431 | empty: reads as zeros |
| 62,931,666,432 – 159,484,544,512 | the pool: 47,144,960 packs, 89.9 GiB |
| 159,484,544,513 – 159,742,000,000 | empty: reads as zeros |
| ~159,742,000,000 – 159,773,000,000 | a few kilobytes of further metadata: a second master header near the end of the disc that is a byte-for-byte copy of the live one, titles from earlier recordings, and the same descriptors and `TFS2` signature again |
| 159,773,000,000 – 160,041,885,695 | empty: reads as zeros |

Those are the numbers of a 149 GiB disc; a disc of another capacity has the same structures at
other positions, which is why the tool looks for the master header by its label rather than
assuming where it is.  Everything the recorder knows about its recordings fits in the two
megabytes around the header and directory; everything it records goes into the pool.  The tool
reads the header at the front of the disc.

The file-system areas are worth naming because they are the only other writing on the disc, and
because a reader who finds them will otherwise expect them to hold the answer to where the
recordings are.  Each holds 2,048 entries of 512 bytes; an entry opens with a name in 16-bit
Unicode and carries a single address-like word further along.  The names are those of the
recorder's own bookkeeping files — `/VR_MANGR.IFO`, and under `/rtav/` one `.ttm` and one `.vtm`
file per recording session — and one area also catalogues a `.str` file per session.  On the disc
examined, no entry leads anywhere: the names are there and the data they would describe is not
pointed at.  The recordings are found instead from the stream clock that every pack carries, which
is why recovery works here at all — and why it works on recordings the recorder has deleted, whose
bookkeeping files it has long since discarded.

The recorder does not erase.  When a recording is deleted its entry stays where it is, and the
space its data occupied is simply handed to whatever is recorded next.  So a disc that has been
used for years holds data that belongs to no recording any more, and data that belongs to one
recording is no longer in one piece.  That is the difficulty this format presents, and also the
reason anything at all can be recovered after a recording is deleted.


## 2. The master header

The header is found by a label written at its front: the eleven characters `LSI_VR_HDB0`.  Its
position depends on the disc's capacity; on the 149 GiB disc it sits at byte 530,601,984, which
is sector 1,036,332 with 512-byte sectors.

Three fields matter here, the first two of them 16-bit numbers stored most-significant byte first:

| Position in the header | Meaning |
| --- | --- |
| +0x40 | how many directory slots a disc of this capacity maintains |
| +0x44 and +0x48 | how many slots are in use now — the same number twice |
| +0x800 | the list: the slot numbers in use, ascending, each slot number being 0-based |

The list is the recorder's own statement of which titles its menu shows.  Deleting a recording
takes its slot number off this list; nothing is written to the slot itself.  So "deleted" in this
document means *not in this list*, and a deleted recording is normally just as readable as a live
one — the difference only matters when deciding what the recorder would still have offered.

The list can name a slot that belongs to no recording: on one disc examined while writing this,
the header called 22 slots in use, slot 0 among them, and slot 0 was a filler the recorder counts
but never names — twenty-one titles, and twenty-one rows of the recording table to match.


## 3. The recording table

Sixteen kilobytes after the header: the recorder's list of recordings by number.  It is rows of
64 bytes each, in a space with room for a great many more than any disc holds at once.  A row that
has been freed is left alone, so rows outlive the recordings they named, and a disc used for years
carries a table of old rows above the ones its menu still shows.

| Position in the row | Meaning |
| --- | --- |
| +0x10 | where the recording begins, counted in packs from the beginning of its own session |
| +0x14 | how long the recording is, counted in packs |
| +0x18 | the session's own first time stamp, which a recording that begins at its session's beginning carries as its own first time stamp: 19,624 ticks on the standard-speed class, 17,128 on the slower one |
| +0x24 | the time stamp of its first pack |
| +0x2C | the time stamp of its last pack |
| +0x30 and +0x34 | the recorder's multiplexer settings, whose first byte states which of the two recording speeds was used |

The length at +0x14 is the number to trust.  The two time stamps are a recording's first and last
pack's, so their difference is a duration as well, and the two statements can be compared: on a
disc in good order, every row's duration divided by its pack count gives the same packs-per-second
as its recording speed says.  On a disc in good order every row satisfies that within a few
parts in a thousand, and most rows to one part in ten thousand — the density of a recording is a
fixed property of its speed, so this is a real cross-check and not a rounding accident.  Where the
two disagree by more than that, the row itself is unwell, and it is worth saying so rather than
choosing one of the two silently.

A row that begins at pack 0 of its session and carries the session's own first time stamp is
worth knowing about, because it tells you something stronger than a duration: the recording begins
where a capture session begins, and the pool itself shows where sessions begin (section 7).  Its
declared duration is still sound — it satisfies the density check above like every other row — but
the search does not need it there and does not use it: the recorder's clock and the pool's clock
run on different scales (section 7), and where a recording begins at a session's beginning, its
first time stamp is the session's origin rather than a position the pool can be tested against.
Anchoring the search at the session's beginning is both simpler and stronger: see section 8.


## 4. The title directory

Eighty kilobytes after the header, after the recording table: the titles.  Slots of 6,144 bytes,
twelve sectors each, and as many of them, used or not, as the disc's capacity allows.

| Position in the slot | Meaning |
| --- | --- |
| +0x10 | the title: plain text, ended by a zero, in a field 64 bytes wide |
| +0x50 | what the recording came in on, as the recorder called it — `SCART`, `F-COMP`.  Plain text in the field's first bytes, padded with spaces rather than ended by a zero |
| +0xA0 | when it was recorded: a two-byte year, then month, day, hour, minute, second — all of them ordinary binary numbers, not the encoded-decimal form many devices use |
| +0x10C and +0x114 | the same two time stamps the recording table holds |

Unused slots are not blank: they carry filler names like "Title 7" and dates in 2005.  A slot is
brought together with a row of the recording table by matching that pair of time stamps, because
the two structures otherwise say nothing about each other.  A pair can be held by two slots when
the recorder left a stale copy behind; the one the master header calls in use wins.

The input name begins 64 bytes after the title begins, and runs to the end of that field; this
recorder's longest title on the disc examined is twelve characters, so nothing is lost.  That
shape -- a 64-byte title and an 80-byte source name following it -- is also what a published
account of another machine of this family gives for its recording-name entry.  Whether a recording
came in on the scart input or the front component input is the recorder's own record of provenance,
and the tool keeps it, listing it beside each recording.

So the table gives the length and the position within a session, the title directory gives the
name, the date and the input, and neither gives the position of the bytes in the pool.  That is the gap the
rest of this document is about.


## 5. The pool: what the pictures and sound look like

The pool is a MPEG-2 program stream in pieces called packs.  A pack is exactly 2,048 bytes and
begins with the four bytes `00 00 01 BA`.  What follows is:

| Position in the pack | Meaning |
| --- | --- |
| 0 – 3 | the pack's start code, `00 00 01 BA` |
| 4 – 10 | its clock: a 33-bit count of time, most significant bit first, in three runs of 3, 15 and 15 bits with a `1` bit between the runs, as the note below explains |
| 10 – 13 | where MPEG-2 would put the multiplexer rate and the filler count.  These four read `01 89 C3 F8` on every pack sampled, whatever the recording, and the filler count is zero, so they say nothing |
| 14 – 17 | the packet inside: `00 00 01`, then the stream's number |
| 18 onwards | that packet's own header, then its pictures or sound |

The header is the minimum fourteen-byte form: a packet always begins at byte 14, so nothing is
stuffed between the header and the packet.  It is not, however, a conformant MPEG-2 pack header,
and the difference matters to anyone reading these bytes.  MPEG-2 splits its clock into six
groups of 2, 3, 8, 8, 7 and 3 bits and fixes a marker bit between every pair.  This recorder writes
the same 33 bits in three runs of 3, 15 and 15 with a `1` bit between the runs, beginning one bit
lower than MPEG-2's field does, so the standard's marker bits are simply not there.  Measured over
tens of thousands of packs taken from all along the pool: the four bits this format holds at `1` are
set on every pack, and the top bit of the fifth byte, which MPEG-2 insists is `1`, reads `0` on every
pack.  Tested against the standard's field layout, no pack in the sample satisfies it.

A strict MPEG parser therefore rejects these headers, and one that is not strict reads the clock
wrong: decode the bytes with MPEG-2's split and the numbers jump about incoherently; decode them
with the recorder's and successive packs of one stream differ by a small positive amount, anywhere
between 146 and 6,334 ticks.  So the clock reading of section 7, not a generic parser, is
what everything here rests on, and it is part of why ordinary tools make nothing of the pool even
when handed its bytes.

The stream number at byte 17 says what a pack carries, and on these discs there are three:

| Stream | What it carries | How often |
| --- | --- | --- |
| `0xE0` | the pictures | about 91 % of packs |
| `0xC0` | the sound | about 8 % of packs |
| `0xBB` | the recorder's own bookkeeping, followed by a padding packet that fills the rest of the pack with a filler byte: these packs carry no pictures and no sound at all | 1.0 % of packs, close to exactly one in a hundred |

Those three add up to every pack: nothing in the pool is left unclassified.

A packet header declares how many bytes of pictures or sound it carries, and that declaration —
not the space left over in the pack — is what the data actually is.  Sound packs usually declare
2,028 bytes and deliver 2,020; every fifteenth or so is much shorter and the rest of that pack is
filler.  A reader that counts the pack's remainder instead of its declaration gets the sound's
byte count wrong, and everything built on it with it.

The sound is MPEG-1 Layer II at 256 kilobits a second, 48 kHz, stereo, and every frame on the disc
is like every other: 768 bytes, each beginning `FF FC C4 00`, each 24 milliseconds of programme.
Those figures are consistent with one another, and the consistency is worth checking for yourself
once because it is independent of everything else on the disc — 768 bytes at 256 kilobits a second
is 24 ms, and 24 ms is 1,152 samples at 48 kHz.  So count the frame headers in one recovered
recording, multiply by 24 ms, and you have that recording's duration: on the disc examined, a
recording of declared duration 382.56 s holds 15,941 frames, which is 382.58 s, a difference of one
part in ten thousand.

The sound is therefore a plain run of identical frames, and that fixed size is one of the two
things that make recordings findable.

The pool carries no program map, no table saying which streams a file holds, and nothing that
names a recording or marks where one begins or ends.  A player that is given the bytes of a whole
pool plays everything that ever was recorded on it as one continuous programme.  Nothing in the
pool says which parts belong together: the only thing that does is the clock, and the disc's
directory, which is over at the front of the disc and speaks in counts of packs rather than in
positions on the disc.


## 6. Blocks: how the pool is filled

The recorder does not write the pool as a stream.  It hands itself the pool in blocks of 16 MiB —
8,192 packs — and fills a block before taking the next one.  A recording's blocks are not next to
one another: the disc is shared by several capture sessions over the years, and each block goes to
whichever session needs one at the time.  Three facts follow, and the tool depends on all three.

**A session's last block is only partly used.**  A recording ends when it ends, so the final block
it wrote holds its packs up to some point and then something else: the packs of another session
that owned, or owns, the rest of that block.  On a disc that has been in service for years a
few dozen blocks out of several thousand hold two sessions' packs, and the change in the middle of
such a block is unmistakable in the clock.
Because a session ends exactly where its last pack is, this is a physically observed end of a
recording — the sharpest evidence the disc offers, and the tool uses it as an anchor when the
disc's own numbers agree with it.

**The pack grid runs straight through the blocks.**  A block holds exactly 8,192 packs, every block begins
exactly at a pack header — checked at every block of the disc examined, all 5,755 — and no pack is
split across a boundary.  What is not obvious is the grid's *phase*: the pool begins 1,536 bytes past a 2,048-byte
boundary, and so no pack header on the disc sits at a position that is a multiple of 2,048.  A
reader that assumes headers must be 2,048-aligned in the image looks in the wrong places and finds
nothing.  The safe rule, and the one the tool follows, is to take the first header it can find as
the anchor and step from there in 2,048-byte strides, checking as it goes that the stride keeps
producing headers; and then a position inside a block is simply `pack number modulo 8,192`.  This
phase is a property of where a given recorder chose to start its pool, so it belongs to the disc and
not to the format — one more reason the tool finds the pool by looking rather than by assuming.

Had the pool started, or blocks been sized, so that a pack *did* straddle a block boundary, a
block-at-a-time reader would have to splice that pack together or it would silently lose one pack
per block — silently because a hash of the bytes it read would still match, every byte having been
read.  Nothing in this tool's reading depends on block boundaries at all, so there is no such splice
anywhere in it, and nothing to lose.

**Free blocks are never written, and used blocks are never erased.**  Space the recorder has taken
back from a deleted recording keeps its old contents until something new is written there.  So
"the pool contains more recordings than the directory admits" is normal, and a piece of the pool
that no recording claims may be an old recording, part of one, or a stale tail inside a block.


## 7. The clock

Every pack carries the stream's own clock: a count of 1/90,000 of a second, held in 33 bits in the
eight bytes after the pack's start code, most significant bit first — section 5 explains why the
recorder's split of those bits, and not MPEG's, is the one to read.  It is a 33-bit number, so it
wraps round every 26½ hours.  A single capture session that long is unlikely, and nothing on the
disc examined came close; code that compares two clock values still has to fold the difference into
the wrap rather than subtract it, because nothing on the disc guarantees the session that produced a
given pack was short.

Within one capture session the clock runs forwards from zero, steadily, and its rate tells you how
densely the stream is written.  Recorder boards of this family record at two speeds, and the speed
is written in each recording table row.  The two differ by about a third, and the difference shows
in the disc itself: measured over a whole block, one class advances by about 426 ticks per pack and
the other by about 592.

| | what a block of 8,192 packs holds | packs in a second | total bit rate |
| --- | --- | --- | --- |
| SP | 38.76 s of programme | 211.3 | 3.46 Mbit/s |
| FC | 53.87 s of programme | 152.1 | 2.49 Mbit/s |

Neither of those numbers needs to be assumed: grouping the blocks by their measured clock advance
separates them cleanly, because the two groups are far apart.  They are worth stating because a
recording's declared length in packs and its declared duration in seconds only agree at one of
those two densities, and which one is the recording's recording speed.

The pack header also carries a multiplexer rate, but it is of no use here: every pack on the disc
stamps the same value, whatever class of recording it belongs to, so it says nothing about speed
and cannot even be checked against one.  The speed class comes from the row's mux markers and,
independently, from the measured clock advance, and the two agree on every recording.

Three more properties of the clock do the real work:

- **A session begins at zero.**  Some blocks begin with a pack whose clock reads 0, and those are
  the beginnings of capture sessions: one per session, and nowhere else in the pool does a clock
  read 0.  A disc that has recorded many sessions has that many such blocks.  A recording known to
  begin at its session's beginning therefore begins at one of that handful of places, and nowhere
  else.
- **A session change is obvious.**  Between two packs of one session the clock moves by hundreds of
  ticks.  Between the last pack of one session and the first of the next it moves by millions —
  measured on one disc examined while writing this, dozens of such changes, none of them smaller
  than 6.8 million ticks, and no change in between at all.  A step of 6,480 ticks and one of
  6.8 million are unmistakably different things, so a threshold anywhere between the two behaves
  identically, which is why this tool does not have to guess one.
- **The recorder's declared time stamps are offset from the pool's clock.**  A recording that
  begins with its session has a first time stamp of 19,624 ticks (SP) or 17,128 (FC) in the
  directory, while the pool's clock at that same pack reads 0.  So the directory's time stamps are
  not pool clock values: they are the recorder's own reckoning, ahead of the session clock by a
  fixed amount.  Only *differences* between declared time stamps mean anything, and the tool uses
  them as a length, never as a position.


## 8. How a recording is found in the pool

The directory says how long a recording is, in packs, and where it begins *within its session*, in
packs.  Neither of those is a position on the disc.  What connects them is the clock, because the
clock runs forwards through a recording's own packs and jumps where the recorder changed stream.
The search is in four steps.

**Pieces.**  Every block is read once, and cut at the clock jumps inside it.  The result is a
number of pieces — clock-continuous stretches of packs, a few thousand on a disc with a few
thousand blocks, most of a whole block each.  Within a piece the recording can be trusted to be
contiguous; no reasoning needed.

**Joins.**  A piece ends either because the block ends or because the clock jumps.  Two pieces
joined end to end must look like one stream continuing, and there are two independent tests:

1. *The clock step.*  From the last pack of one piece to the first of the next, the clock has to
   advance by an amount a single pack of this stream could account for.  Measured across a whole
   pool, in-block steps lie between 146 ticks and a little over 6,300, in both recording-speed
   classes; the tool's band is 146 to 6,480, a little wider than what a disc shows, so nothing is
   excluded that the disc itself says is possible — and the band is measured from the disc being
   read, with those two figures as its default.  The floor of 146 is a property of the recorder's
   multiplexer rather than of any particular recording: whatever the speed class, whatever the
   pack, no advance smaller than that has been seen.  It is not zero because a pack is never
   stamped twice.
2. *The sound's frame grid.*  The sound is a run of 768-byte frames, and each pack declares how
   many bytes of sound it carries, so the frame boundaries through any piece can be worked out.
   Two pieces can be one stream only if the first's last frame boundary and the second's first are
   a whole number of frames apart.  This test is completely independent of the clock, and it does
   real work: of the joins the clock allows, it rejects about half.

**The walk.**  A recording's first pack lies at some position within a block — that is what
`start modulo 8,192` gives — and its last pack at another, from the declared length.  Those
positions say nothing about which block, so the search begins at every piece that contains the
first position and follows joins, accumulating packs, until it lands on the last position with the
declared count exactly.  It is the exact count, not an approximation, that decides: a recording
declared as 80,848 packs is 80,848 packs long, and a path accumulating 80,847 or 80,849 is not it
— which makes this a yes-or-no test rather than a scoring rule.

**What the directory can add.**  Three further facts about a recording narrow the search, each of
them the disc's own statement rather than a guess:

- the *declared duration*, used as a corridor: the walk's clock span has to be what the directory
  says, within 450 ticks — which is half of the 0.01 s quantum the recorder's duration field is
  recorded in, so it is that rounding and not a tuned number;
- the *session start*, for a recording that begins at pack 0 of its session: only the blocks that
  begin at clock 0, one per capture session, may start the walk;
- an *end at a break*: that the walk's last pack is also the last pack of its piece — which is
  what the disc should show if the recording ended where the stream stopped being written.  Where
  a block holds two sessions and the change comes exactly at the pack the declared length points
  at, that is a *physical end anchor*: not a search preference but an observation about this
  recording, and the strongest thing the disc offers about where it ends.

Each of the three is sound on its own; combined, they can be more than the truth allows.  A
recording's last pack sits at the end of a piece only if what follows it in the block belongs to a
different stream — and since blocks are re-used without being erased, what follows is quite often
that same recording's own stale material, with no break to find.  The declared duration is
similarly the recorder's own rounded figure, written when the recording was closed.  So a
combination of the rules can enumerate completely and find nothing, and that is not evidence the
recording is missing: it is evidence that this recording does not satisfy that combination.

The rules are therefore tried strongest first, and a rule's answer counts only if its enumeration
finished: one candidate out of a search that ran out of budget is a lower bound, not an answer.
On a disc that had been re-used heavily, most of its recordings had at least one combination of
the rules that enumerated completely and found nothing, from which a weaker rule then produced the
answer.  A search that insisted on its strongest combination would have reported most of the disc's
recordings as missing.

Where the strongest rule that completes leaves more than one placement, the tool does not choose.
It writes the packs that *all* the candidates hold, because those are this recording's bytes
whichever candidate turns out to be right, and it says how many packs of the declared length that
covers.  What it will not do is write a plausible one and call it the recording.


## 9. What the disc cannot tell you

- **Which of several identical placements is right**, when a recording's stream was interrupted and
  the same material was recorded twice, or when a piece fits at more than one point and nothing in
  the clock distinguishes them.  The tool reports the candidates; only the disc's owner can say
  which one was watched.
- **The order of pieces** in a partial answer.  Where a recording's recovered core comes from the
  overlap of several candidate walks, the packs in it are certainly the recording's, but the order
  of the pieces is taken from one candidate and is not itself proven.
- **Whether a piece of pool belongs to a recording at all** when the directory has no entry for it
  any more, its length gone with the row.  Loose material can be listed as clock-continuous pieces,
  but nothing says how long it was or whether it was ever a programme.
- **Anything about recordings the recorder never wrote.**  A disc that was partly imaged, or read
  with a different sector size, or from a board that lays blocks out differently, will not match
  what is described here; the tool says so rather than producing half-answers, and its geometry
  options exist for a disc that differs in exactly that way.
