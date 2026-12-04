# The decks' sound

Each playing deck is a drum loop in time with it, the same sound the page plays for its Listen button and in the demo: a bass for deck 1, a kick, snare and hat for deck 2, keys for deck 3, a wood block and shaker for deck 4 (decks 5 and 6 take the voices of 1 and 2), each deck in a place of its own in the stereo field. The notes change with the beat of the bar. The loop follows the deck as it plays: its tempo and a change of it, its loop, a stop. A deck that is off, stopped or unplugged is silent. It is a few clicks, not a track, and there
is nothing in it of anyone's music.

    python -m deckbench --numbers 2,3 --on --audio-port 7320

serves it on `tcp://127.0.0.1:7320`, in real time, to each client that connects: **raw stereo 16-bit little-endian samples at
44.1 kHz** (what the DJS-1000 emulator takes as its input: `python app/virtual_djs.py --input-tcp 127.0.0.1:7320`). With
`--audio-decks 2` only that deck is heard. The page's Listen button plays this same sound, streamed from the bench (`GET /api/audio/stream`), when the bench has a sound port. Without one it plays its own copy of the drums. To listen, or to make a file:

    ffplay -f s16le -ar 44100 -ac 2 tcp://127.0.0.1:7320
    ffmpeg -f s16le -ar 44100 -ac 2 -i tcp://127.0.0.1:7320 -t 10 decks.wav

What it is for: a test of a sampler or a recorder that listens to a deck can then record something that is in time with the
deck, start on its bar, stop with it and loop with it, from the first run to the last, with no CDJ and no sound card.

## A track of your own

A deck can play a sound file instead of its drum loop, which is what a sampler or a recorder is then fed:

    python -m deckbench --numbers 2,3 --on --audio-port 7320 --track "2=C:\loops\break.wav@128" --init 2=play

`DECK=FILE@BPM[@START]`: the file, the tempo it was made at, and the seconds of the file before its first beat (default 0). Nothing
finds the beats for you, so the BPM and the start are what you say, and the deck's bar lines are counted from the start you give.
The deck loads it as a track (the unit hears its title, the file's name, and its BPM over the link) and the sound is the file played at
the deck's tempo, the way a CDJ does with its master tempo off: the pitch fader makes it faster and higher or slower and lower, a
synced deck follows the master's tempo, a loop goes round, a stop is silence, and the deck starts the file again each time it loads it.
After the end of the file it is silent.

A PCM WAV (8, 16, 24 or 32 bits, mono or stereo) of 44.1 kHz is read by the bench itself, with no packages. Any other file (mp3,
flac, a WAV of another rate) is read by `ffmpeg`, which has to be on the path, and the whole file is kept in memory (30 minutes at most).
Cut a track down to a loop if it is long. A bench that lives in WSL (the DJS-1000 emulator's `start.py` starts one there) reads the
file where it runs: give it the WSL path (`/mnt/c/loops/break.wav`), not the Windows one.

In the page, the deck's "Load a track" fold has a **Sound file** field and **First beat at**. **Browse** opens the browser's own file
picker: the file is sent to the bench (up to 300 MB) and its path fills the field, so the bench and the browser need not be on the same machine, or on the same side of WSL. The title and the BPM are filled from the
file's name if they are empty (a "128bpm" in it is taken). Or type a path on the machine the bench runs on. The BPM there is the one the
file was made at.

**Where a sent file goes.** A browser tells a page only what is in a file, never where it is, so Browse has to send the bytes. The bench keeps them
on the machine it runs on, in `~/.deckbench/tracks` (`--tracks-dir` or `$DECKBENCH_TRACKS` change it), under a name made of a hash of the contents and
the file's name, such as `3f9a1c20bb-break.wav`. The same file sent twice is one file, and the folder stays between runs, so a path that a session
recorded (a journal, the emulator's REC) is found again. Files unused for a month are removed when the bench starts, and the oldest go if the folder
holds over 2 GB. A file a deck has loaded is never removed. **Clear sent files** in the page's Settings, `POST /api/uploads/clear` and `--clear-uploads`
empty it. Typing a path loads the file where it is and copies nothing. Through the API:

    POST /api/deck/2/load/1002?audio=C:/loops/break.wav&bpm=128&offset=0.05
    POST /api/deck/2/audio/clear
    POST /api/upload?name=break.wav          (the body is the file: the answer has the path to give ?audio=)
    POST /api/audio/source/2                 (the sound port plays only deck 2, a unit's input; `all` for every deck again)
    GET  /api/uploads                        (the folder, and how many files and bytes it holds)
    POST /api/uploads/clear                  (removes them, but not one a deck has loaded)

A file that will not do is answered with 400 and `{"error": ...}`, and nothing changes. The state has each deck's `audio` (its
`file`, `bpm`, `seconds` and `offset`), or null.

## In the page

The **Listen** button of the page plays what the sound port serves: the bench streams the same blocks to the page
(`GET /api/audio/stream`, raw stereo 16-bit 44.1 kHz), so it hears the same decks, the input chosen and the decks' sound files, less the decks a mixer has off the air. The
page keeps about 120 ms of it ahead and plays it slightly faster or slower to follow the bench's clock. The sound port itself ignores the
bench's mixer and its faders, as a sampler records the decks before them, but the stream the page plays leaves out a deck that a mixer has off the air, as the page's own drums do. A chip beside the
button says whether it plays the "bench sound" or the "page drums". The page's own drums, the same voices the port renders, play when
the bench runs no sound port, in the demo, and on a phone whose browser cannot stream. With them, for each deck that plays, the voices
of `deckbench/ui/voices.js` are made with Web Audio from the deck's tempo and place in its bar (the page counts the beats on from the
bench's `phase`, as it does for the beat squares). With the bench's mixer on, only its decks that are on the air are heard. A real mixer on the network does not silence them, since its
faders do not carry their sound. A browser starts sound only after a click, so it is off when the page opens.
It is for hearing the decks. The stream above is what a device under test is fed.

Real players are not heard in Listen: their music comes out of the mixer, and a beat made up for them would only stand
in its way. The **Metronome** in the Sound settings clicks on each beat of the tempo master instead, a bench deck or a
real player, higher on the first beat of the bar. A bench deck that plays a real player's track plays that track's audio (docs/reference.md). Check the
bench's mixer and the phone's media volume if a bench deck that plays is silent.
A suspended browser audio context is reported rather than shown as listening successfully.

The hosted app updates separately from a local Python checkout. To test new frontend changes before publishing them,
open the PC-served page with the token printed at startup. Updating Python alone does not update the hosted page.

The deck's strip shows the file's waveform, faintly, behind its beat grid (from `/api/deck/N/waveform`, 100 values a second): the file is laid
out beat by beat from the tempo you gave and the first beat you said, so a BPM or a start that is wrong can be seen at once, as beats that
do not fall on the hits. A loop shows the jump back in it.

A deck that has a sound file of its own (see above) is not heard as drums in the page: the page fetches the file from the bench
(`/api/deck/N/audio.wav`) and plays it at the deck's tempo, from where the deck is, round its loop, and stops with it. What the Sound
button plays and what the stream carries are then the same file. A deck with no file keeps its voice.
