# Scenarios, faults and events

A scenario is what the decks do, and what to expect of the device under test, on a timeline. It makes a test of a unit or an
emulator the same each time, and it is the way to see how they take what a real network does: a track that changes, a tempo
that moves, a cable that is pulled.

    python -m deckbench --scenario loop-and-stop.json --then-exit

plays it once the bench runs and, with `--then-exit`, leaves when it is over with status 1 if an expectation failed. `--scenario`
can be given again, or a folder, to play a suite in order: the status is 1 if one failed, else 3 if one was skipped, else 0.
Without it the bench goes on, for the page and the API.

## The file

JSON (the standard library reads it, there is nothing to install): `{"name": ..., "steps": [...]}`. A step has `at` (seconds
from the start), `do`, and what the action needs. `deck` is the player number.

    {"name": "a loop and a stop",
     "steps": [
       {"at": 0,   "deck": 2, "do": "on"},
       {"at": 0.5, "deck": 2, "do": "play"},
       {"at": 4,   "deck": 2, "do": "loop", "beats": 4},
       {"at": 8,   "deck": 2, "do": "load", "id": 205, "title": "Another track", "bpm": 124},
       {"at": 12,  "deck": 2, "do": "tempo", "bpm": 126},
       {"at": 14,  "deck": 3, "do": "silence", "seconds": 3},
       {"at": 18,  "do": "loss", "percent": 20},
       {"at": 20,  "do": "expect", "event": "fader_start", "within": 5, "match": {"deck": 2, "action": "stop"}}
     ]}

| action | what it does |
|---|---|
| `on`, `off` | the deck is switched on or off |
| `play`, `stop` | it plays from the first beat of its bar, or stops |
| `sync`, `unsync` | it syncs to the master, or not |
| `master`, `release` | it takes the tempo master role (from the unit, if the unit has it) or lets go of it |
| `loop` (`beats`), `unloop` | a loop of that many beats from the beat it is in, or none |
| `load` (`id`, optional `title` and `bpm`) | a track: its rekordbox id, from the deck's own database, with that title. It starts from its first beat |
| `tempo` (`bpm`) | the pitch fader: the deck plays at that tempo |
| `unplug`, `plug` | the cable is pulled: the deck says nothing and answers nothing, until it is plugged in |
| `silence` (`seconds`) | unplugged for a while, then plugged in |
| `loss` (`percent`) | that share of the datagrams of all the decks is lost (0 for none) |
| `log` (`text`) | a line in the log |
| `expect` (`event`, `within`, `match`) | an event of the device under test is there within `within` seconds (5 by default) |
| `expect_unit` (`match`, `within`, `for`) | what is known of the device under test matches within `within` seconds (5), and then for `for` more seconds if it is given |
| `expect_deck` (`deck`, `match`, `within`, `for`) | the same for a deck: `on`, `play`, `sync`, `master`, `bpm`, `loop`, `unplugged`, `track_rbid`... (`within` is 2 by default) |
| `unit` (`press` or `send`) | press a control of the device under test through an adapter, or send it a raw line |
| `mixer` (`on`, `master`, `channel` with `fader`, `fader_start` or `command`) | the simulated mixer: switch it on, put its master level up or down, move a channel's fader (0 to 100), turn its fader start on, or tell its player to `start` or `stop` (see [mixer.md](mixer.md)) |

| `player` (`player`, then `press` or `load`) | a real player on the network, by its number, with Player control on in Settings: `press` one of its buttons (`play-pause`, `cue`, `sync-on`, `sync-off`, `master`, or `start` and `stop` for fader start), `cue` with `hold` (seconds) to keep CUE down that long, `load` a track by its rekordbox id from `source` (the player whose media has it, the player itself by default) and `slot` (`usb` by default, or `sd`) |
| `expect_player` (`player`, `match`, `within`, `for`) | what that player says of itself: `play`, `sync`, `master`, `on_air`, `state`, `loop`, `bpm`, `pitch`, `bar`, `rbid`, `online`... (`within` is 5 by default) |

`load` can also take `source` (the player whose database the track is in) and `slot`.

A `player` step is sent, never confirmed: the player may ignore it (a button it does not take, a track it is playing, CUE
or PLAY with no track loaded), so follow it with an `expect_player` when the result matters. A `load` is sent from a bench
deck: players take one only from a player 1 to 4, so a bench deck with a number from 1 to 4 that no real device uses must
be on. With four real players there is no such number, and a scenario can only press the buttons of tracks loaded by
hand. Its button presses work on the
CDJ-2000NXS2 and XDJ-1000MK2 (see [link.md](link.md)). A step with `hold` lasts as long as the hold, and the steps after it
wait for it. The **Real players** group of the examples has one that cues, plays, pauses and syncs player 1. For example, a
player loads a track from its own USB, cues and plays, and the scenario checks that it plays. Here 205 stands for a
track's rekordbox id on that USB: a player's card shows the id of the track it has loaded, as `rbid` in its status.

```json
{"name": "a real player plays a track",
 "steps": [
   {"at": 0,  "do": "player", "player": 2, "load": 205},
   {"at": 3,  "do": "expect_player", "player": 2, "match": {"rbid": 205}},
   {"at": 4,  "do": "player", "player": 2, "press": "cue", "hold": 2},
   {"at": 7,  "do": "player", "player": 2, "press": "play-pause"},
   {"at": 7,  "do": "expect_player", "player": 2, "match": {"play": true}, "within": 3}
 ]}
```

On the page: the **Scenario** tab has the JSON in an editor that says what is wrong with it and where, the examples that come with
the bench (`deckbench/examples`, which `--scenario` plays too), the scenarios kept in the browser, OPEN and DOWNLOAD for files, RUN and
STOP. It shows a progress bar and lists each step as it is done, with the expectations that failed. CLEAR empties that list once the run
ends. The API behind it is `POST /api/scenario` (the scenario as the body, 409 while one plays, 400 with the reason if it is not one),
`POST /api/scenario/stop`, `POST /api/scenario/clear` (409 while one plays) and `GET /api/scenario`.

The same things can be done by hand: the page's API ([README](../README.md)) has them, and `Scenario.run(world)` plays one from
Python.

## Recording a mix

RECORD MIX, in the Scenario tab, records what the real players do until it is pressed again. The take becomes a
scenario that does it again on the same players. It opens in the editor and is kept in this browser under its name,
with a number added if that name is taken. If the browser cannot keep it, the page says so: download it from the
editor. The bench's own decks and the device under test are left out.

### Recording a take you can replay

Deckbench sends nothing to the players while recording, and the replay can only press their buttons. So:

- Have every player on the link and stopped when the recording begins.
- Start every track from a hot cue. Stop the player where the track should start, press an empty pad to set a hot cue
  there, then start the track with that pad. On the CUE point, the press that sets the pad also starts the track, as
  CDJs do, and that counts as a start from that pad.
- Or start a track where it loaded: load it, touch nothing, then press PLAY. A jog, a search, a jump or CUE somewhere
  else in between makes it a start that needs a hot cue. Where a track loads depends on the player's auto cue
  setting, so keep that setting the same for the replay.
- Set hot cues on the player, not from Deckbench, and keep one cue on a pad for the whole take. The cues stay on the
  player, so the scenario replays as often as wanted.
- Leave the pitch fader of the tempo master, and of any player without SYNC, where it was. A synced player that
  follows the master may change its tempo.
- Mixer faders and EQ are done by hand. When the mixer reports which channels are on air, each change is noted
  ("player 2 on air"), as a cue for bringing its fader up.

### What is recorded

Deckbench records these, and the replay checks what each press did where it can:

- A load, from the same player's media and slot. A track from rekordbox on a computer or from a CD cannot be loaded
  by the bench, so the setup waits for one that was loaded when the recording began. The load carries the track's
  title and artist when the bench has read them.
- PLAY, a pause, CUE pressed or held. An older CDJ that takes no presses but has fader start gets START and STOP.
- SYNC on or off, and MASTER taken. A player that becomes the master because the master stopped is only checked.
- Ejects, as timed notes and `log` steps. The replay leaves ejecting to you.
- On a CDJ-3000, CDJ-2000NXS2 or XDJ-1000MK2, the loop, hot cue, beat jump, Quantize and Slip commands sent from the
  card or the API. The replay checks the track, and the loop state after a loop button, including a loop start or
  exit when the recording saw one. It cannot check a loop resize, or whether a loop that was left is saved.
- On those three models, Deckbench also works out the hot cues, beat jumps and loops done on the player itself, from
  its statuses as below. Such a step says `inferred` and has an `only_if`: it is done only if the player has the
  track, plays, and loops or not as it did then.

How presses on the player are worked out:

- A landing on a hot cue of the track is that hot cue, even a whole number of beats away, as when a cue is pressed
  again after 16 beats. A CDJ-3000 says its place to the millisecond, and a landing within 40 ms of a hot cue is that
  cue. A place that could be either of two jumps is used for neither. The replay checks where the player says it
  landed.
- A PLAY from a player paused or cued on a hot cue is a press of that hot cue. When the player starts somewhere else,
  as when a hot cue is pressed on it, that place says which cue.
- A hot cue set during the take is read too. When a PLAY or a landing is on no hot cue Deckbench knows, it reads the
  track's cue list again, and it can match an earlier landing with a list read later.
- Any other move of a whole number of beats that the model can jump is a beat jump, unless a cue list read after it
  has a hot cue there.
- A loop of 2 to 32 beats is known once it has gone round, and is made again with the beat loop of that length where
  it starts. A CDJ-3000 says its loop's length, short ones too. Half, double and RELOOP/EXIT follow, and PLAY resumes
  a paused loop. A loop left before it went round is left out.
- A loop of 2 beats or more set with IN and OUT on whole beats is made again with IN and OUT. One that goes back to
  the cue the player started from is made with OUT alone, as the DJ did.

### Drafts

What a take cannot replay is a problem. It is shown under RECORD MIX as it happens, with the player, the time and
what to do instead. A move still being worked out is shown once it has settled, a few seconds later, or after 10
seconds if it waits for a cue list that never comes. A take with problems is kept as a draft: its name begins with
"Draft:", it says `"draft": true`, it lists its `problems`, and it is kept apart from the scenarios. A replay refuses
it with that list. The problems are:

- A PLAY that is not from a hot cue or from where the track loaded. On a model with hot cue pads, that is a PLAY from
  the player's cue, from CUE held, or from where it was paused. A model without pads plays from where it loaded or
  stopped, and a PLAY from anywhere else is a problem on it.
- A pause or CUE held on a model that only has fader start, and any of these on a model with neither.
- A pad used at two places, a pad set from Deckbench, and a hot cue deleted from Deckbench.
- A hot cue used before Deckbench read where its cue is. That includes one pressed from Deckbench before it read the
  track's hot cues, since the replay could set a cue there instead of recalling one. After such a press Deckbench
  reads the cue list again, and the replay checks for the cue that list has on the pad.
- A search or a scratch while playing, a jump that Deckbench cannot tell as a hot cue or a beat jump, and a loop of a
  beat or less on the older players. A search or a scratch while stopped only moves the player, and the next start
  then needs a hot cue.
- A track that loads while the player plays, or one from rekordbox on a computer or a CD loaded during the take.
- A move of 0.05 % or more of the pitch fader of the tempo master or of a player without SYNC. When a player turns
  SYNC off or becomes the master, its fader is watched from then on.
- A player that was playing when the recording began, or came on the link during it.

### Replaying

A replay needs Player control on, and for the loads a bench deck with a number from 1 to 4 that no real player uses.
The media must hold the same tracks with the same ids. Before it runs, RUN checks each player and its model, Player
control, the presses each model takes, that the players are stopped, the bench deck for loads, and each track on its
player's media, with its title compared to the recording's. What is not ready is listed under the scenario's status,
and the scenario runs only if asked to anyway. `POST /api/scenario/check` does the same with the scenario as its body.

The setup comes first. It checks that each player is on the link, the same model and stopped, loads the track each had
when the recording began, and presses MASTER and SYNC as they were. The tempo master must be the same player as in the
recording. Set the pitch faders by hand: the setup compares the fader of the tempo master, and of each player without
SYNC, to the recording's, and ends the replay if one is more than 0.05 % away. The fader of a synced player that
follows the master is not compared. When a player turns SYNC off or becomes the master during the take, the replay
checks its fader again there, and a difference of more than 0.05 % ends the replay. The setup's checks are `required`,
so a missing player, another model or a track that does not load ends the replay there. The recorded changes follow,
each at its time in the recording plus the setup's 12 seconds, or 3 when no player loads a track.

Each player then gets a worker of its own, so presses on one beat to two players go down together. A press with a
`mark` goes down at its place in the music, worked out from that player's latest beat until it goes. A press on a beat
is sent a quarter of a beat early, so a player with Quantize on does it on that beat. A press waits for the second
beat of its pass, since the player may send the first from where it stood. A press that cannot go down within 50 ms of
its place, or whose player has stopped or gone on to a later pass, is missed: it fails and is not pressed. Right
before the button goes down, Deckbench checks again that the replay still runs, that the player is on the same pass
and that the press is not too late. Other steps go by the clock.

Each hot cue press has a `guard` with that cue's place and type, and is `required`. Shortly before the press, up to
two seconds ahead, the replay reads the pad. If it no longer holds that cue, the replay ends there with a message. It
never sets a cue. The read and the press are two messages to the player, so leave that player's pads and track alone
during the replay.

What each press must do is checked while the next steps go on. A failed check says where the replay went another way,
and the replay goes on unless the check is `required`. A step that raises an error ends it. After a start on another
player's beat, the check says how far apart their beats were, in milliseconds (`phase_to`). At the end, the replay
checks that each player played its passes as recorded: where each ended, and where each began, within a beat either
way since a player does not always send the beat it starts on.

### The recorded scenario

The recording counts each player's beats in passes, numbered from 1 in the order they began. A pass ends when the
player jumps, loops back, stops or changes track. A beat lost on the link right before a loop goes round still counts
as the last of its pass.

The scenario's `performance` is the second at which the setup ends and the recorded performance begins. Each step has
`at`, its seconds after the start of the recording plus the setup's time, and for a marked press the moment its button
went down. A press made while a player was playing has a `mark` when Deckbench can place it on a player's beats: a
beat of a pass of that player, and how far from it the button went down. The player is the one the press was quantized
to when it was the tempo master, else the pressed player, else the tempo master or any other player that played. The
pass must have reached its second beat before the press. A quantized press is marked a quarter beat before the beat it
took effect on. For a start, that beat is the one the started player's own beats show it began on. A step without a
mark goes by the clock, moved by how far the latest marked press in the recording was from its `at`. No step of the
performance has `on_beat`. A mark or an `expect` is only on a step of the performance, and `passes` need a
`performance`. A take that breaks these rules is kept as a draft.

A take's scenario says `record_mix`, the version of Record mix that made it. One of another version, one made before
versions, or a `clear` an older version made, is not run: record the take again. A scenario written by hand has no
`record_mix` and runs as it is.

A capture of the link gives a scenario offline: `python -m deckbench.mixrecord CAPTURE.json --out mix.json` reads
Export capture's file or what `--capture` wrote. A capture holds no cue lists and no presses from Deckbench, so a take
that starts from hot cues comes out of it as a draft. The API is `POST /api/mix/start`, `POST /api/mix/stop` (which
answers `{"scenario": ...}`) and `GET /api/mix`.

## Expecting things of the device

`expect_unit` and `expect_deck` take a `match`: a dictionary of key and wanted value. A wanted value is a plain value (equal to
it) or one of these:

| | |
|---|---|
| `{"near": 128, "tol": 0.5}` | a number within `tol` (0.5 by default) of it |
| `{"min": 100, "max": 140}` | a number in that range (an end can be left out) |
| `{"in": [1, 2]}` | one of them |
| `{"not": 3}` | anything but it, also when the key is not known |

What is known of the device is the network's word (`heard`, `master`, `synced`, `playing`, `bpm`...) and what an adapter adds
(`lamp.sync`...): the list is in [adapters.md](adapters.md). A key that is not known never matches. When an expectation fails the
message says what was wrong: `bpm is 126.0 (wanted near 130 +-0.5)`.

An expectation or `player` action can be `required`. If it fails, the scenario ends there.
For example, `{"do": "expect_player", "player": 2, "match": {"online": true}, "required": true}` requires player 2
to be online.

A `player` step can have `only_if`, a match against that player as in `expect_player`. If the match fails, the
command is skipped and the step fails.

A hot cue press can have a `guard`, `{"source", "slot", "rbid", "pad"}` with `"ms"`, and optionally `"loop": false` and
`"stopped": true`, and no other key: a scenario with another one is refused when it is read. The press must be that
pad's `hot-cue-N` or `hot-cue-delete-N`, and a delete
needs `ms`. Before the step waits for its time or beat, the bench reads that track's hot cues from the player. It sends
the press only if the player has that track loaded and the pad holds a cue at `ms` (within a millisecond) of the type
`loop` says. With `stopped`, the player must not be playing. All of it is checked again right before the button goes
down. For a recall, the read before the step's time stands for that one press, for 5 seconds, and only the track and
transport are checked again, so the button goes down on time. A read older than that refuses the press, and so does a
track loaded on the player since, the same one included, or a load or press the bench sent that player since. A delete, or a
press with no read before it, reads the pad anew and checks the track and transport once more after that read. A track loaded in the moment
between that last check and the button can still take the press, during a recording too. A delete is said done only when a cue list read after it shows the pad empty.
Otherwise the step fails and the pad is left as it is. A cue list that does not decode in full counts as not read. A
guarded press does not set a cue on an empty pad, as long as nobody edits that player's pads or loads a track on it
while the step runs.

Any step can be done on a beat. `on_beat` names whose beat: `{"deck": 2}` (a bench deck), `{"player": 3}` (a real player)
or `{"master": true}` (the tempo master, a deck or a player), with `"beat": 1` to 4 for a place in the bar. When the
step's `at` comes, it waits for the next such beat, a bar at most, and is done on it. `"early": 20` does it that many
milliseconds before the beat, for a player that takes a moment to start. The beat is foreseen from the deck's place and
tempo, or from the player's last beat packet, not waited for. A deck or player that is not playing has no beat: the
step is done at once and says so.

```json
{"at": 16, "do": "player", "player": 2, "press": "play-pause", "on_beat": {"master": true, "beat": 1}}
```

Any step can have `when`, a match against the device: the step is done only if it holds at that moment. It brings a device that
keeps its state to where a scenario starts: `{"do": "unit", "press": "sync", "when": {"synced": true}}`.

A scenario can say what it `requires`: `"unit"` (the device has announced itself on the link, waited for up to `unit_wait`
seconds, 10 by default) and `"adapter"` (an adapter is connected, waited for just as long). When one is missing the scenario is
skipped and not failed. The page says so, and the command line ends with status 3.

## Events

The bench writes down what it sees the device under test do. An event is a JSON object: `n` (its place, from 0), `t` (seconds
since the bench started), `kind` and what the kind adds.

| kind | when | what it adds |
|---|---|---|
| `unit_seen` | the unit announces itself with a player number | `number` |
| `unit_master` | the unit takes or leaves the tempo master role | `on` |
| `unit_sync` | the unit's sync flag turns on or off | `on` |
| `unit_play` | the unit starts or stops playing | `on` |
| `on_air` | a deck is told it is on air or off it (by the bench's mixer or another) | `deck`, `on`, `sender` |
| `number_defended` | a deck told another device that the number is in use | `deck`, `claimer` |
| `fader_start` | a fader start packet starts or stops a deck | `deck`, `action` (`start` or `stop`), `sender` |
| `sync_command` | the unit tells a deck to sync, unsync or become the master | `deck`, `command`, `sender` |
| `handoff_request` | the unit asks a deck to yield the master role | `deck`, `sender`, `granted` |
| `db_connect` | something connects to a deck's database | `deck`, `requester` |
| `db_ignored` | a strict deck gave it no answer | `deck`, `requester` |
| `metadata_request` | something asks a deck for a track's title | `deck`, `requester`, `rbid`, `answered`, `title` |

`GET /api/events?since=<n>` lists them, `--events FILE` writes them as they come (a JSON object a line), and in Python
`world.events.wait("fader_start", timeout=2, deck=2, action="stop")` waits for one.

## Strict decks

Real CDJ-2000NXS2 and XDJ-1000MK2 players serve the database to the players 1 to 4 and no others, and they turn the requests
of a device that is not a player they know down. `--strict` does the same: a device with another number (a fifth one) gets no
answer at all, and the unit under test is answered only if it announced itself with the number it asks as. A DJS-1000 in drum
machine mode has no number on the link, so a deck turns its requests down: with `--strict` a mod that reads track titles has
to cope with that (the DJS-1000 mods name the take after the deck instead).
