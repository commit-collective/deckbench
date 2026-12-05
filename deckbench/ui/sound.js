/* Sound in the page: a drum pattern for each deck that plays, on its beat, made with Web Audio. It is only what the page shows turned
 * into sound (the decks' tempo and place in the bar): nothing is sent to the device under test. A deck that has a sound file of its own
 * is heard as the file, played at the deck's tempo, and not as drums. With a mixer on, only the decks that are on the air are heard, as
 * on a real mixer. For the sound the bench itself serves, see docs/audio.md (--audio-port). */
"use strict";

const Sound = (() => {
  const LOOKAHEAD = 0.18;                     /* seconds of beats scheduled ahead of the clock */
  const s = {ctx: null, on: false, timer: null, last: {}, played: 0, clicks: 0,   /* played: how many beats were sounded (for a check) */
             volume: 0.4, metronome: false,
             files: {}, buffers: {}};   /* files: the sound file each deck plays now; buffers: the files got from the bench, by deck and name */

  /* The beats of a deck between two moments (seconds, the page's clock), as {k, time, beat}: k counts the beats of the deck's
   * timeline, beat is its place in the bar (1 to 4, as in a loop). `offset` is what to add to the page's clock to get the bench's.
   * phase is [the bench's time, the beat position at that time, the tempo], as the state has it. */
  s.beats = (deck, from, to, offset) => {
    if (!deck.phase) return [];
    const [t, pos, bpm] = deck.phase, rate = bpm / 60;
    if (!(rate > 0)) return [];
    const posAt = (w) => pos + (w + offset - t) * rate;
    const out = [], going = deck.loop && pos < deck.loop_from + deck.loop;      /* a deck that was moved past its loop has left it behind */
    for (let k = Math.ceil(posAt(from) - 1e-9); k <= Math.floor(posAt(to)); k++) {
      let at = k;
      if (going && at >= deck.loop_from + deck.loop) at = deck.loop_from + ((at - deck.loop_from) % deck.loop);
      /* bar_shift: a real track's grid that starts elsewhere in its bar */
      out.push({k, at, time: t + (k - pos) / rate - offset, beat: (((at + (deck.bar_shift || 0)) % 4) + 4) % 4 + 1, half: 0.5 / rate});
    }
    return out;
  };

  /* A deck's own sound file: where in it to start, how fast to play it and the loop, from the deck's phase, as `beats` takes it. The file's
   * second of beat b is offset + b * 60 / bpm (bpm is the tempo it was made at), and it plays at tempo / bpm of its own speed, as a CDJ with
   * its master tempo off does. null if the deck has no file or does not play. */
  s.filePlan = (deck, now, offset) => {
    if (!deck.phase || !deck.audio) return null;
    const [t, pos, tempo] = deck.phase, a = deck.audio;
    if (!(tempo > 0) || !(a.bpm > 0)) return null;
    let at = pos + (now + offset - t) * tempo / 60;
    const going = deck.loop && pos < deck.loop_from + deck.loop;
    if (going && at >= deck.loop_from + deck.loop) at = deck.loop_from + ((at - deck.loop_from) % deck.loop);
    const perBeat = 60 / a.bpm, plan = {from: a.offset + at * perBeat, rate: tempo / a.bpm, loop: null};
    if (going) {
      const start = a.offset + deck.loop_from * perBeat;
      plan.loop = {start, end: start + deck.loop * perBeat};
    }
    return plan;
  };

  /* is a deck heard: it plays, and with a mixer on it is on the air */
  s.audible = (deck, mixerOn) => !!deck.on && !!deck.play && !deck.unplugged && (!mixerOn || !!deck.on_air);

  /* The sources of sound in a state: the bench's decks that play. [{key, number, deck}] with deck as `beats` and `audible` take
   * it. A real player on the link is not heard: its music is its own, out of the mixer, and a beat made up for it here would
   * only stand in its way. A bench deck's sound goes through the bench's own mixer only: a real mixer on the link may say it is
   * off the air (its channel of that number is down), but its faders do not carry the bench's sound, so only the bench's
   * mixer silences it, as on the bench's sound port. */
  s.sources = (state) => {
    const prolink = state.protocols && state.protocols.prolink, out = [];
    const mixer = prolink && prolink.mixer, own = !!(mixer && mixer.on);
    for (const [n, d] of Object.entries(state.decks)) if (s.audible(d, own)) out.push({key: n, number: Number(n), deck: d});
    return out;
  };

  /* What the metronome follows: the tempo master's beats, a bench deck's (on its grid) or a real player's (its bar as it
   * reports it), as `beats` takes them. null when no master plays. */
  s.masterBeats = (state) => {
    for (const d of Object.values(state.decks || {})) {
      if (d.on && d.master && d.play && d.phase && !d.unplugged) return {phase: d.phase, loop: d.loop, loop_from: d.loop_from, bar_shift: d.bar_shift};
    }
    const prolink = state.protocols && state.protocols.prolink;
    const real = ((prolink && prolink.devices) || []).find((d) => d.online && d.status && d.status.master && (d.bar_phase || d.phase));
    return real ? {phase: real.bar_phase || real.phase, loop: 0, loop_from: 0} : null;
  };

  /* -- the voices -- */
  /* The drums are described in VOICES (voices.js), which the bench's sound port reads too (audio.py, drums.py), so that what the
   * page plays and what the port serves are one sound. A voice is a list of parts. A part sounds on the beat or half a beat after it
   * (`when`), on the beats of the bar it lists (`beats`, all by default), as a tone, noise or a kick. */
  const V = () => VOICES;

  function noise(ctx) {
    if (!s.noiseBuffer) {
      const length = Math.floor(ctx.sampleRate * 0.3), buffer = ctx.createBuffer(1, length, ctx.sampleRate), data = buffer.getChannelData(0);
      for (let i = 0; i < length; i++) data[i] = Math.random() * 2 - 1;
      s.noiseBuffer = buffer;
    }
    const source = ctx.createBufferSource();
    source.buffer = s.noiseBuffer;
    return source;
  }

  function envelope(ctx, out, at, peak, length) {
    const g = ctx.createGain(), e = V().envelope;
    g.gain.setValueAtTime(e.floor, at);
    g.gain.exponentialRampToValueAtTime(peak, at + e.attack);
    g.gain.exponentialRampToValueAtTime(e.floor, at + length);
    g.connect(out);
    return g;
  }

  function kick(ctx, out, at, p) {
    const o = ctx.createOscillator(), k = V().kick;
    o.frequency.setValueAtTime(k.from, at);
    o.frequency.exponentialRampToValueAtTime(k.to, at + k.sweep);
    o.connect(envelope(ctx, out, at, k.peak, k.length));
    o.start(at);
    o.stop(at + k.stop);
  }

  function tone(ctx, out, at, type, freq, peak, length, filter) {
    const o = ctx.createOscillator();
    o.type = type;
    o.frequency.value = freq;
    let node = o;
    if (filter) {
      const f = ctx.createBiquadFilter();
      f.type = "lowpass";
      f.frequency.value = filter;
      o.connect(f);
      node = f;
    }
    node.connect(envelope(ctx, out, at, peak, length));
    o.start(at);
    o.stop(at + length + V().tone_tail);
  }

  function hiss(ctx, out, at, p) {
    const n = noise(ctx), f = ctx.createBiquadFilter();
    f.type = p.highpass ? "highpass" : "bandpass";
    f.frequency.value = p.highpass || p.bandpass;
    n.connect(f);
    f.connect(envelope(ctx, out, at, p.peak, p.length));
    n.start(at);
    n.stop(at + p.stop);
  }

  function part(ctx, out, p, beat, at, half) {
    if (p.beats && !p.beats.includes(beat)) return;
    const when = at + (p.when === "half" ? half : 0);
    if (p.kind === "kick") kick(ctx, out, when, p);
    else if (p.kind === "noise") hiss(ctx, out, when, p);
    else tone(ctx, out, when, p.wave, p.freq[beat - 1] * (p.mul || 1), p.peak, p.length, p.lowpass);
  }

  /* A voice for each deck, so that they can be told apart (decks 5 and 6 take the voices of 1 and 2), with a note for each beat of the
   * bar so that the bar can be heard. See voices.js for what each is. */
  s.voices = VOICES.voices.map((parts) => (ctx, out, beat, at, half) => { for (const p of parts) part(ctx, out, p, beat, at, half); });

  /* the metronome's click, in the middle, higher on the first beat of the bar */
  function click(at, beat) {
    tone(s.ctx, s.master, at, "square", beat === 1 ? 1760 : 1175, beat === 1 ? 0.22 : 0.14, 0.03, 6000);
    s.clicks++;
  }

  /* A beat of a deck, in its voice, into `out` of the context `ctx`. Each deck has its own place in the stereo field. */
  function voiceOn(ctx, out, number, beat, at, half) {
    const pan = ctx.createStereoPanner ? ctx.createStereoPanner() : null, p = V().pan;
    if (pan) { pan.pan.value = Math.max(-p.limit, Math.min(p.limit, (number - p.centre) * p.spread)); pan.connect(out); }
    s.voices[(Math.max(1, number) - 1) % s.voices.length](ctx, pan || out, beat, at, half);
  }

  function play(deck, number, beat, at, half) {
    voiceOn(s.ctx, s.master, number, beat, at, half);
    s.played++;
  }

  /* The loudness of a deck's drums over one bar at `bpm`, as the waveform of the strip shows a sound file's: rendered here, offline, from the
   * same voices the page plays (the bench's sound port renders the same ones), so that whether the drums fall on the grid can be seen, with
   * no sound file and in the demo too. Two bars are rendered and the second kept, so that the tail of the bar's last beat is at its start.
   * Gives {peaks (0 to 100), rate, offset: 0, bpm, cycle: 4, shift}, or null until it is rendered. A tempo that moves is rendered once at
   * a time: the last one shows until the next is ready. */
  const WAVE_RATE = 100;
  s.drumWaves = {};
  s.drumWave = (number, bpm, shift) => {
    const Offline = typeof window !== "undefined" ? (window.OfflineAudioContext || window.webkitOfflineAudioContext) : null;
    if (!Offline || !(bpm > 0)) return null;
    const key = number + "|" + bpm.toFixed(1);
    let entry = s.drumWaves[number];
    if (!entry) entry = s.drumWaves[number] = {key: null, wave: null, pending: false};
    if (entry.key !== key && !entry.pending) {
      entry.pending = true;
      const spb = 60 / bpm, ctx = new Offline(2, Math.ceil(8 * spb * RATE), RATE), master = ctx.createGain();
      master.connect(ctx.destination);
      for (let i = 0; i < 8; i++) voiceOn(ctx, master, number, (i % 4) + 1, i * spb, spb / 2);
      const done = (buffer) => {
        const from = Math.round(4 * spb * RATE), per = RATE / WAVE_RATE, a = buffer.getChannelData(0), b = buffer.getChannelData(1), peaks = [];
        for (let i = from; i + per <= buffer.length; i += per) {
          let top = 0;
          for (let j = i; j < i + per; j++) top = Math.max(top, Math.abs(a[j]), Math.abs(b[j]));
          peaks.push(Math.min(100, top * 100));
        }
        entry.key = key;
        entry.wave = {peaks: peaks.map((p, i) => (peaks[Math.max(0, i - 1)] + 2 * p + peaks[Math.min(peaks.length - 1, i + 1)]) / 4),
                      rate: WAVE_RATE, offset: 0, bpm, cycle: 4};
        entry.pending = false;
      };
      const fail = () => { entry.key = key; entry.pending = false; };
      try {
        const run = ctx.startRendering();
        if (run && run.then) run.then(done, fail); else ctx.oncomplete = (e) => done(e.renderedBuffer);
      } catch (e) { fail(); }
    }
    return entry.wave ? Object.assign({}, entry.wave, {shift: shift || 0}) : null;
  };

  /* the WAV of a deck's file, from the bench, decoded once: null while it comes, false if it could not be got */
  function fileBuffer(number, a) {
    const id = number + "/" + a.file + "/" + a.seconds;
    if (!(id in s.buffers)) {
      s.buffers[id] = null;
      transport.fetch("api/deck/" + number + "/audio.wav")
        .then((r) => { if (!r.ok) throw new Error("no file"); return r.arrayBuffer(); })
        .then((data) => s.ctx.decodeAudioData(data))
        .then((buffer) => { s.buffers[id] = buffer; })
        .catch(() => { s.buffers[id] = false; });
    }
    return s.buffers[id];
  }

  /* seconds: a file that must jump fades out and in over FADE, so the jump is not a click, and one that is within NEAR of where
   * the deck is goes on as it is. A deck synced to a real master is put back on its beat now and then (each time it drifts
   * 20 ms), and the pitch fader changes its tempo as it moves: neither is a reason to start the sound again. */
  const FADE = 0.012, NEAR = 0.04;

  function stopFile(key) {
    const f = s.files[key];
    if (!f) return;
    delete s.files[key];
    const t = s.ctx.currentTime, {node, gain, pan} = f;
    node.onended = () => { node.disconnect(); gain.disconnect(); if (pan) pan.disconnect(); };
    try {
      gain.gain.cancelScheduledValues(t);
      gain.gain.setValueAtTime(gain.gain.value, t);
      gain.gain.linearRampToValueAtTime(0, t + FADE);
      node.stop(t + FADE + 0.005);
    } catch (e) { node.onended(); }                                   /* it had not started */
  }

  /* A deck's file: started where the deck is, and left to play from there. When its phase changes, the sound goes on if it is where
   * the deck is (a new tempo is a new speed for it), and fades over to the deck's new place if not, as it does for a new file or loop. */
  function playFile(key, number, d, now, offset) {
    const buffer = fileBuffer(number, d.audio), plan = s.filePlan(d, now, offset);
    if (!buffer || !plan) return;
    const sig = [d.phase.join(","), d.audio.bpm, d.audio.offset, d.audio.file, d.loop, d.loop_from].join("|"), cur = s.files[key];
    if (cur && cur.sig === sig) return;
    const ctx = s.ctx, t = ctx.currentTime, file = [d.audio.file, d.audio.bpm, d.audio.offset].join("|");
    if (cur && cur.file === file && !cur.loop && !plan.loop && t >= cur.at) {
      const heard = cur.from + (t - cur.at) * cur.rate;               /* where in the file the sound is now */
      if (Math.abs(heard - plan.from) < NEAR) {
        if (cur.rate !== plan.rate) cur.node.playbackRate.setValueAtTime(plan.rate, t);
        Object.assign(cur, {sig, from: heard, at: t, rate: plan.rate});
        return;
      }
    }
    stopFile(key);
    let from = plan.from, delay = 0;
    if (from < 0) { delay = -from / plan.rate; from = 0; }            /* the deck is before the file's first sound */
    if (from >= buffer.duration && !plan.loop) return;                /* after its end: silence */
    const node = ctx.createBufferSource(), gain = ctx.createGain(), pan = ctx.createStereoPanner ? ctx.createStereoPanner() : null;
    node.buffer = buffer;
    node.playbackRate.value = plan.rate;
    if (plan.loop) {
      node.loop = true;
      node.loopStart = plan.loop.start;
      node.loopEnd = Math.min(buffer.duration, plan.loop.end);
    }
    node.connect(gain);
    if (pan) { pan.pan.value = Math.max(-0.8, Math.min(0.8, (number - 2.5) * 0.4)); gain.connect(pan); pan.connect(s.master); }
    else gain.connect(s.master);
    const at = t + delay;
    gain.gain.setValueAtTime(0, at);
    gain.gain.linearRampToValueAtTime(1, at + FADE);
    node.start(at, Math.min(from, buffer.duration));
    s.files[key] = {sig, node, gain, pan, file, loop: !!plan.loop, from: Math.min(from, buffer.duration), at, rate: plan.rate};
  }

  /* The bench's own sound (its sound port, api/audio/stream): raw stereo 16-bit 44.1 kHz in a response that does not end. Each piece
   * that arrives becomes an AudioBuffer, scheduled right after the one before. JITTER seconds are kept ahead of the audio clock, so a
   * late piece does not leave a gap. The server's clock and the sound card's drift apart: each piece is played a little faster or
   * slower (at most 0.5 %) to hold the lead at JITTER, so there is no gap or drop to wait for. A stall (a lead lost, or far too large
   * after a burst) starts again from JITTER ahead. */
  const RATE = 44100, JITTER = 0.12, PIECE = 1764;       /* 40 ms of frames */
  const MAXAHEAD = 0.35, STALL = 2000, SETTLE = 1;       /* ms without data that is a stall, seconds of sound that make a stream good */

  s.source = "page";                                  /* what Listen plays: "bench" (the bench's sound) or "page" (the page's own drums) */
  s.note = "";                                        /* why it is the page's, when the bench has a sound but the page could not play it */
  s.stream = null;
  s.streamed = 0;                                     /* pieces played, for a check */
  s.gaveUp = false;                                   /* the stream failed for good in this listen: the page's drums until it is switched off and on */

  s.canStream = (state) => !!(state && state.bench && state.bench.audio_stream) &&
    !(typeof transport !== "undefined" && transport.demo) && typeof fetch === "function" && typeof AbortController === "function" &&
    !!window.ReadableStream && !!window.Response && "body" in Response.prototype;

  /* Plays the bytes of one piece (an Int16 interleaved pair per frame) at `at` on the audio clock, at `rate` (1 is as it was made).
   * Gives the seconds it takes. */
  s.playPcm = (bytes, at, rate = 1, st = null) => {
    const frames = bytes.length >> 2, view = new DataView(bytes.buffer, bytes.byteOffset, frames * 4);
    const buffer = s.ctx.createBuffer(2, frames, RATE), left = buffer.getChannelData(0), right = buffer.getChannelData(1);
    for (let i = 0; i < frames; i++) {
      left[i] = view.getInt16(i * 4, true) / 32768;
      right[i] = view.getInt16(i * 4 + 2, true) / 32768;
    }
    const node = s.ctx.createBufferSource();
    node.buffer = buffer;
    node.playbackRate.value = rate;
    node.connect(s.master);
    if (st) {
      st.nodes.add(node);
      node.onended = () => { st.nodes.delete(node); node.disconnect(); };
    }
    node.start(at);
    return frames / RATE / rate;
  };

  function endStream(st) {
    st.abort.abort();
    if (st.watch) clearInterval(st.watch);
    for (const node of st.nodes) { try { node.onended = null; node.stop(); node.disconnect(); } catch (e) { /* not started */ } }
    st.nodes.clear();
  }

  async function runStream(st) {
    st.heard = Date.now();
    const response = await transport.fetch("api/audio/stream", {signal: st.abort.signal});
    if (!response.ok || !response.body || !response.body.getReader) throw new Error("the bench's sound did not come (" + response.status + ")");
    const reader = response.body.getReader();
    let rest = new Uint8Array(0), next = 0, sounded = 0;
    for (;;) {
      const {done, value} = await reader.read();
      if (s.stream !== st) return;
      if (done) throw new Error("the bench's sound stopped");
      if (!value || !value.length) continue;
      st.heard = Date.now();
      const all = new Uint8Array(rest.length + value.length);
      all.set(rest);
      all.set(value, rest.length);
      let at = 0;
      for (; all.length - at >= PIECE * 4; at += PIECE * 4) {
        const now = s.ctx.currentTime;
        if (next < now + 0.01) next = now + JITTER;                    /* the start, or a gap: start again, with the jitter buffer full */
        if (next - now > MAXAHEAD) continue;                           /* far too far ahead (a burst): drop this piece */
        const rate = 1 + Math.max(-0.005, Math.min(0.005, (next - now - JITTER) / JITTER * 0.01));
        next += s.playPcm(all.subarray(at, at + PIECE * 4), next, rate, st);
        s.streamed++;
        sounded += PIECE / RATE;
      }
      rest = all.slice(at);
      if (sounded >= SETTLE) st.failures = 0;                          /* a stream that gives short reads and closes never settles */
    }
  }

  /* Starts the bench's sound. A stall, an error or a stream that ends is tried again a few times, then the page's drums are used,
   * and s.note says why. */
  function startStream() {
    const st = {abort: new AbortController(), failures: 0, nodes: new Set(), heard: Date.now()};
    s.stream = st;
    s.source = "bench";
    s.note = "";
    st.watch = setInterval(() => { if (Date.now() - st.heard > STALL) st.abort.abort(); }, 500);     /* a stalled connection is cut */
    (async () => {
      let delay = 500;
      while (s.stream === st) {
        try {
          if (st.abort.signal.aborted) st.abort = new AbortController();
          await runStream(st);
        } catch (e) {
          if (s.stream !== st) return;
          const why = Date.now() - st.heard > STALL ? "it stalled" : e.message;
          if (++st.failures > 3) {                                    /* gave up: the page's drums */
            endStream(st);
            s.source = "page";
            s.note = "The bench's sound is not coming (" + why + "): playing the page's own drums.";
            s.stream = null;
            s.gaveUp = true;
            s.last = {};
            return;
          }
          await new Promise((r) => setTimeout(r, delay));
          delay *= 2;
        }
      }
    })();
  }

  function tick() {
    const state = typeof S !== "undefined" ? S.state : null;
    if (!state || !s.ctx || s.ctx.state !== "running") return;
    if (!s.stream && !s.gaveUp && !s.unsupported && s.canStream(state)) startStream();    /* the state came after the click */
    if (s.stream) {                                       /* the bench's sound plays: only the metronome is the page's */
      const master = s.metronome ? s.masterBeats(state) : null;
      if (master) {
        const now = Date.now() / 1000, clock = s.ctx.currentTime - now, seen = s.last.metronome;
        const sig = master.phase.join(",");
        if (!seen || seen.sig !== sig) s.last.metronome = {sig, k: Math.floor(master.phase[1] + (now + S.offset - master.phase[0]) * master.phase[2] / 60)};
        for (const b of s.beats(master, now, now + LOOKAHEAD, S.offset)) {
          if (b.k <= s.last.metronome.k) continue;
          s.last.metronome.k = b.k;
          click(Math.max(s.ctx.currentTime, b.time + clock + JITTER), b.beat);   /* as late as the sound is */
        }
      }
      return;
    }
    const now = Date.now() / 1000, offset = S.offset;
    const clock = s.ctx.currentTime - now;      /* the page's clock to the audio clock */
    const heard = s.sources(state), keys = new Set(heard.map((x) => x.key).concat("metronome"));
    for (const key of Object.keys(s.last)) if (!keys.has(key)) delete s.last[key];
    for (const key of Object.keys(s.files)) {
      const d = (heard.find((x) => x.key === key) || {}).deck;
      if (!d || !d.audio) stopFile(key);                                /* it stopped, or went back to its drums */
    }
    /* the beats of the coming moment not yet sounded: each once, a new phase counting on from here and not the beats that were */
    const schedule = (key, d, sound) => {
      const sig = d.phase.join(","), last = s.last[key];
      const beats = s.beats(d, now, now + LOOKAHEAD, offset);
      if (!last || last.sig !== sig) s.last[key] = {sig, k: Math.floor(d.phase[1] + (now + offset - d.phase[0]) * d.phase[2] / 60)};
      const seen = s.last[key];
      for (const b of beats) {
        if (b.k <= seen.k) continue;
        seen.k = b.k;
        sound(b, Math.max(s.ctx.currentTime, b.time + clock));
      }
    };
    for (const {key, number, deck: d} of heard) {
      if (d.audio) { playFile(key, number, d, now, offset); continue; }
      schedule(key, d, (b, at) => play(d, number, b.beat, at, b.half));
    }
    const master = s.metronome ? s.masterBeats(state) : null;
    if (master) schedule("metronome", master, (b, at) => click(at, b.beat));
    else delete s.last.metronome;
  }

  s.tick = tick;

  /* 0 to 1 */
  s.setVolume = (v) => {
    s.volume = Math.max(0, Math.min(1, Number(v)));
    if (s.master) s.master.gain.value = s.volume;
  };

  /* Switches the sound on or off. It must be called from a click: a browser starts audio only then. Resolves to whether it is on. */
  s.toggle = async () => {
    if (s.on) {
      s.on = false;
      clearInterval(s.timer);
      if (s.stream) { const st = s.stream; s.stream = null; endStream(st); }
      s.last = {};
      for (const key of Object.keys(s.files)) stopFile(key);
      return false;
    }
    const Context = window.AudioContext || window.webkitAudioContext;
    if (!Context) throw new Error("this browser has no Web Audio");
    if (!s.ctx) {
      s.ctx = new Context();
      s.master = s.ctx.createGain();
      s.master.gain.value = s.volume;
      s.master.connect(s.ctx.destination);
    }
    await s.ctx.resume();
    if (s.ctx.state !== "running") throw new Error("Audio is suspended. Tap Listen again to enable browser sound.");
    s.on = true;
    s.last = {};
    const state = typeof S !== "undefined" ? S.state : null;
    s.source = "page";
    s.note = "";
    s.gaveUp = false;
    s.unsupported = typeof S !== "undefined" && S.state && S.state.bench && S.state.bench.audio_stream && !s.canStream(S.state);
    if (s.unsupported) s.note = "This browser cannot stream the bench's sound: playing the page's own drums.";
    if (s.canStream(state)) startStream();
    s.timer = setInterval(tick, 25);
    return true;
  };

  return s;
})();
