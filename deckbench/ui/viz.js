/* A strip for each deck that scrolls past a fixed playhead: a tick for every beat, a heavier line for every bar, the beat of the track
 * written on it, and a loop tinted and marked where it goes back. A grid, on one time scale for all the decks, so that decks that are
 * synced line up and one that is not drifts. A deck with a sound file of its own has its waveform behind the grid, laid out beat by beat
 * (`options.wave`), so that the beats can be seen to fall where they should in it. A bench deck's loop is known exactly. For a device on the link the page remembers
 * the beats it was told of (the bench hears one at each beat) and draws what came, the jumps back of a loop included, and goes on from the
 * last one at its tempo. */
"use strict";

const Strip = (() => {
  const BEHIND = 2.0, AHEAD = 6.0;              /* seconds before and after the playhead: it stands a quarter of the way in */
  const v = {BEHIND, AHEAD, history: {}, deviceLoops: {}};

  v.beatOf = (deck, now, offset) => {
    const phase = deck.bar_phase || deck.phase;
    if (!phase) return 0;
    const [t, pos, bpm] = phase;
    let at = pos + (now + offset - t) * bpm / 60;
    if (!deck.bar_phase && deck.loop && at >= deck.loop_from + deck.loop) {
      at = deck.loop_from + (at - deck.loop_from) % deck.loop;
    }
    const shift = deck.bar_phase ? 0 : deck.bar_shift || 0;          /* a bench deck on a real track's grid */
    return (((Math.floor(at) + shift) % 4) + 4) % 4 + 1;
  };

  v.master = (state) => {
    for (const [number, deck] of Object.entries(state.decks || {})) {
      if (deck.on && deck.master && deck.phase) return {...deck, number};
    }
    const link = state.protocols && state.protocols.prolink;
    return ((link && link.devices) || []).find((d) => d.online && d.status && d.status.master && d.phase) || null;
  };

  /* The ticks of a deck to draw, as {dt (seconds from now), at (the beat of the track), beat (1 to 4), inLoop, wrap}, and what is known
   * of it: {ticks, stopped, loop (its length in beats, or 0), looping (a device says it loops)}. `deck` is a bench deck of the state,
   * or {phase, status...} of a device with its `observed` beats. now and offset are as Sound.beats takes them. */
  v.layout = (deck, now, offset) => {
    const lo = now - BEHIND - 1, hi = now + AHEAD + 1;
    if (deck.phase) {
      const end = deck.loop_from + deck.loop, going = !!deck.loop && deck.phase[1] < end;      /* moved past its loop: it is behind, as a mark */
      const ticks = Sound.beats(deck, lo, hi, offset).map((b) => ({
        dt: b.time - now, at: b.at, beat: b.beat,
        inLoop: !!deck.loop && b.k >= deck.loop_from && (going || b.k < end),
        wrap: going && b.k >= end && (b.k - deck.loop_from) % deck.loop === 0}));
      const [t, pos, bpm] = deck.phase, here = pos + (now + offset - t) * bpm / 60;
      return {ticks, stopped: false, loop: deck.loop || 0, loopAhead: deck.loop && deck.loop_from > here ? deck.loop_from - here : 0};
    }
    const at = deck.at, rate = (deck.bpm || 120) / 60;
    if (at == null) return {ticks: [], stopped: true, loop: 0};
    const ticks = [], loop = deck.loop || 0, from = deck.loop_from || 0;       /* a loop that is set is seen when stopped too, and ahead of the playhead */
    const going = !!loop && at < from + loop;                                  /* a deck that is past its loop has left it behind */
    for (let k = Math.ceil(at - (BEHIND + 1) * rate); k <= Math.floor(at + (AHEAD + 1) * rate); k++) {
      const shown = going && k >= from + loop ? from + ((k - from) % loop) : k;
      ticks.push({dt: (k - at) / rate, at: shown, beat: (((shown + (deck.bar_shift || 0)) % 4) + 4) % 4 + 1, inLoop: !!loop && k >= from && (going || k < from + loop),
                  wrap: going && k >= from + loop && (k - from) % loop === 0});
    }
    return {ticks, stopped: true, loop, loopAhead: loop && from > at ? from - at : 0};
  };

  /* A loop a player gives in its status while it plays one (a CDJ-3000: `loop_ms`, its start and end in the track, and
   * `loop_beats`), as {from, length} in beats of the track on its grid (`wave`), or null. A loop under a beat has none. */
  v.deviceLoop = (status, wave) => {
    if (!status || !status.loop || !status.loop_ms || !wave) return null;
    const from = Math.round(wave.beatOf(status.loop_ms[0] / 1000));
    const length = status.loop_beats || Math.round(wave.beatOf(status.loop_ms[1] / 1000)) - from;
    return length > 0 ? {from, length} : null;
  };

  /* remember the beats a device is told of: each change of its phase is a beat, [bench time, place, tempo] */
  v.observe = (key, phase, offset, barPhase = null) => {
    const list = v.history[key] = v.history[key] || [];
    if (!phase) return;
    const last = list[list.length - 1];
    if (last && last.sig === phase.join(",")) return;
    if (last && last.stamp === phase[0]) {
      // A later status can correct the track count of the same beat.
      list.pop();
      if (v.deviceLoops[key]) v.deviceLoops[key].checked = list.length ? list[list.length - 1].t : -Infinity;
    }
    list.push({t: phase[0] - offset, stamp: phase[0], pos: phase[1], bpm: phase[2], sig: phase.join(","),
               bar: barPhase ? barPhase[1] + 1 : ((Math.round(phase[1]) % 4) + 4) % 4 + 1});
    while (list.length > 60) list.shift();
  };

  /* A device's ticks: the beats it was told of, then its beats at its tempo from the last. A jump back in the place is a loop. If it
   * loops, and has gone back before, the future goes back the same way. `bars` is for one that gives no beat of the track: it is
   * labelled with its beat of the bar. */
  v.layoutDevice = (key, device, now) => {
    const history = v.history[key] || [], status = device.status;
    const list = history.filter((e) => e.t > now - BEHIND - 1.5 && e.t <= now + 0.5);
    const looping = !!(status && status.loop && device.online !== false);
    const track = status ? [status.source, status.slot, status.rbid].join(":") : "";
    let bounds = v.deviceLoops[key];
    if (!bounds || bounds.looping !== looping || bounds.track !== track) {
      // A new loop or track must not inherit the previous loop's bounds.
      const since = bounds && history.length ? history[history.length - 1].t : -Infinity;
      bounds = v.deviceLoops[key] = {looping, track, since, checked: -Infinity, from: null, length: 0};
    }
    if (looping) {
      for (let i = 1; i < history.length; i++) {
        const e = history[i], prev = history[i - 1];
        if (e.t <= bounds.checked || prev.t <= bounds.since) continue;
        // Repeated positions are not wraps. Missing samples can span beats.
        if (e.pos < prev.pos - 0.5) {
          const elapsed = Math.max(1, Math.round((e.t - prev.t) * prev.bpm / 60));
          bounds.from = e.pos;
          bounds.length = Math.round(prev.pos + elapsed - e.pos);
        }
      }
      if (history.length) bounds.checked = history[history.length - 1].t;
    }
    if (!list.length) return {ticks: [], stopped: true, loop: 0, looping};
    /* a loop is drawn once its length is known, at its first jump back: until then the player is drawn as it plays */
    const {from, length} = bounds;
    const known = looping && from != null && length > 0;
    /* not in a known loop, only its beats since it last started: beats from before a pause or a jump (CUE, a seek) are
       not the past of where it plays now */
    if (!known) {
      let i = list.length - 1;
      while (i > 0 && list[i].pos === list[i - 1].pos + 1 && list[i].t - list[i - 1].t < 1.5 * 60 / list[i - 1].bpm) i--;
      list.splice(0, i);
    }
    const ticks = [];
    /* before the first beat it was told of, as since PLAY: the track's beats before it, at its tempo, so the strip's past
       is not empty for its first seconds */
    const first = list[0];
    if (status && status.track_beat != null) {
      const r = first.bpm / 60;
      for (let n = Math.ceil((first.t - (now - BEHIND - 1)) * r); n >= 1; n--)
        ticks.push({dt: first.t - n / r - now, at: first.pos - n, beat: ((first.bar - 1 - n) % 4 + 4) % 4 + 1, inLoop: false, wrap: false});
    }
    const loopPlace = (pos) => known && pos >= from + length ? from + ((pos - from) % length) : pos;
    const inLoopAt = (at) => known && at >= from && at < from + length;
    /* a beat's place in the bar, from another beat's: by its own place in the track, so a beat ahead of a loop's jump back
       is the bar's beat it is when it comes, not the count straight on */
    const barOf = (at, ref) => ((ref.bar - 1 + Math.round(at - ref.pos)) % 4 + 4) % 4 + 1;
    list.forEach((e, i) => {
      const prev = i ? list[i - 1] : history[history.indexOf(e) - 1];
      /* a beat whose packet did not come (players skip one now and then): where it was, between the two that came */
      if (prev && i) {
        const r = prev.bpm / 60, missed = Math.round((e.t - prev.t) * r) - 1;
        for (let j = 1; j <= missed && missed <= 3; j++) {
          const at = loopPlace(prev.pos + j);
          ticks.push({dt: prev.t + j / r - now, at, beat: barOf(at, prev), inLoop: inLoopAt(at),
                      wrap: known && at === from && j > 0 && loopPlace(prev.pos + j - 1) > at});
        }
      }
      const at = loopPlace(e.pos), before = ticks.length ? ticks[ticks.length - 1].at : prev ? loopPlace(prev.pos) : null;
      ticks.push({dt: e.t - now, at, beat: e.bar, inLoop: inLoopAt(at), wrap: inLoopAt(at) && before != null && at === from && at < before - 0.5});
    });
    const last = list[list.length - 1], rate = last.bpm / 60;
    for (let n = 1; last.t + n / rate < now + AHEAD + 1; n++) {
      let at = last.pos + n, wrap = false;
      if (known && at >= from + length) {
        const wrapped = from + ((at - from) % length);
        wrap = (at - from) % length === 0;
        at = wrapped;
      }
      ticks.push({dt: last.t + n / rate - now, at, beat: barOf(at, last), inLoop: known, wrap});
    }
    return {ticks, stopped: false, loop: looping ? length : 0, looping};
  };

  /* -- drawing -- */
  const color = (name, fallback) => (getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback);

  /* The peaks a little smoothed ([1, 2, 1] / 4 with the neighbours), so that what a column of the strip shows does not jump as the strip
   * scrolls and the column falls on other values. */
  v.smooth = (peaks) => peaks.map((p, i) => (peaks[Math.max(0, i - 1)] + 2 * p + peaks[Math.min(peaks.length - 1, i + 1)]) / 4);

  /* The waveform: for each run of beats that follow each other in the file, the file's loudness over them (the file's second of beat b
   * is offset + b * 60 / bpm, bpm being the tempo it was made at) spread over their width on the strip, so that a loop's jump back
   * shows in it. wave is {peaks (0 to 100, see smooth), rate (a second of them), offset, bpm}, and for drums also cycle and shift (one bar of
   * cycle beats that goes round). It is one shape, mirrored round the
   * middle, with the loudness between two values taken in proportion, so that it moves smoothly as the strip does. */
  v.waveform = (g, wave, ticks, x, gap, w, h, colour) => {
    const {peaks, rate, offset, bpm} = wave;
    if (!peaks || !peaks.length || !(wave.beatTime || bpm > 0)) return;
    /* the file's second of a beat of the track: a real player's from its beat grid (beatTime), whose beats need not be
       evenly spaced, a bench deck's from the tempo the file was made at */
    /* drums are one bar that goes round (`cycle` beats, `shift` beats into the bar at the track's first beat) */
    const time = wave.beatTime || (wave.cycle
      ? (b) => offset + ((((b + (wave.shift || 0)) % wave.cycle) + wave.cycle) % wave.cycle) * 60 / bpm
      : (b) => offset + b * 60 / bpm);
    const mid = h / 2, scale = h * 0.42 / 100, last = peaks.length - 1;
    const level = (i) => {                                          /* at a place of the file, in values: 0 outside it */
      if (i < 0 || i > last) return 0;
      const k = Math.floor(i);
      return peaks[k] + (peaks[Math.min(k + 1, last)] - peaks[k]) * (i - k);
    };
    g.fillStyle = colour;
    g.globalAlpha = 0.28;
    for (let from = 0; from < ticks.length;) {
      let to = from;
      while (to + 1 < ticks.length && ticks[to + 1].at === ticks[to].at + 1) to++;           /* a loop's jump back ends the run */
      const x0 = x(ticks[from].dt), x1 = x(ticks[to].dt) + gap;
      if (x1 >= 0 && x0 <= w && x1 > x0) {
        /* each beat between its tick and the next one's: the ticks of a real player are where its beats came */
        const tops = [];
        let k = from;
        for (let px = Math.max(0, Math.floor(x0)); px <= Math.min(w, Math.ceil(x1)); px++) {
          while (k < to && x(ticks[k + 1].dt) <= px) k++;
          const xa = x(ticks[k].dt), xb = k < to ? x(ticks[k + 1].dt) : xa + gap;
          const b = ticks[k].at + Math.max(0, Math.min(1, (px - xa) / Math.max(1e-6, xb - xa)));
          tops.push([px, Math.max(0.4, level(time(b) * rate) * scale)]);
        }
        g.beginPath();
        g.moveTo(tops[0][0], mid - tops[0][1]);
        for (const [px, a] of tops) g.lineTo(px, mid - a);
        for (let i = tops.length - 1; i >= 0; i--) g.lineTo(tops[i][0], mid + tops[i][1]);
        g.closePath();
        g.fill();
      }
      from = to + 1;
    }
    g.globalAlpha = 1;
  };

  /* The offset of the bench's clock from the page's, followed over the states that come. A state says the bench's time when it was
   * made and the page reads its own clock when it arrives, so each sample is late by the delay of that message, which is not the same
   * from one to the next (a few milliseconds, more through WSL's forwarding of localhost): used as it came, it moved every strip a few
   * pixels at each state. The least delay is the truest. A sample that says the bench is further ahead (a message that came quicker)
   * is followed, but by 5 ms at most for each state: the answer to a click comes by another road than the stream and can be 100 ms quicker,
   * and followed at once it moved the strip, and the sound, forward by that much, as if the deck caught up. One that says less (a slow
   * one) counts for little, and a clock that drifts is still followed. A change of over half a second is another clock (the bench
   * started again): taken as it is. */
  v.followClock = (previous, sample) => {
    if (previous == null || Math.abs(sample - previous) > 0.5) return sample;
    return previous + (sample > previous ? Math.min((sample - previous) * 0.5, 0.005) : (sample - previous) * 0.02);
  };

  function cueMarker(g, x, h, cue) {
    const label = cue.temporary ? "C" : cue.slot ? String(cue.slot) : "M";
    const ink = cue.temporary ? color("--strip-fg", "#e6e8ec") :
      cue.loop ? color("--loop", "#b98af0") :
      cue.slot ? color("--master", "#f0a03c") : color("--strip-muted", "#8f95a1");
    const left = cue.slot ? x : Math.max(0, x - 12);
    const top = cue.slot ? 0 : Math.max(0, h - 11);
    g.fillStyle = ink;
    g.fillRect(Math.floor(x), 0, 1, h);
    g.fillRect(left, top, 12, 11);
    g.font = "bold 9px ui-monospace, Menlo, Consolas, monospace";
    g.textBaseline = "top";
    g.fillStyle = color("--lcd-bg", "#0a0c0e");
    g.fillText(label, left + 3, top + 1);
  }

  v.cueOffsets = (ticks, beat) => {
    const offsets = [];
    for (let i = 0; i < ticks.length; i++) {
      const a = ticks[i], b = ticks[i + 1];
      if (a.at === beat) offsets.push(a.dt);
      else if (b && b.at - a.at <= 1.001 && a.at < beat && beat < b.at) {
        offsets.push(a.dt + (b.dt - a.dt) * (beat - a.at) / (b.at - a.at));
      }
    }
    return offsets;
  };

  v.draw = (canvas, plan, options = {}) => {
    const ratio = window.devicePixelRatio || 1, w = canvas.clientWidth, h = canvas.clientHeight;
    if (!w || !h) return;
    if (canvas.width !== Math.round(w * ratio) || canvas.height !== Math.round(h * ratio)) {
      canvas.width = Math.round(w * ratio);
      canvas.height = Math.round(h * ratio);
    }
    const g = canvas.getContext("2d");
    g.setTransform(ratio, 0, 0, ratio, 0, 0);
    g.clearRect(0, 0, w, h);
    const head = w * BEHIND / (BEHIND + AHEAD), pps = w / (BEHIND + AHEAD);
    const first = color("--first", "#ef4444"), muted = color("--strip-muted", "#8f95a1"), loopColor = color("--loop", "#b98af0"), text = color("--strip-fg", "#e6e8ec");
    const x = (dt) => head + dt * pps;
    const ticks = plan.ticks;
    /* a beat's width: the middle of the spacings, since a real player's beats are timed as they arrived and two of them can be
       close together, which hid every number now and then */
    const spacings = ticks.slice(1).map((t, i) => Math.abs(t.dt - ticks[i].dt) * pps).sort((a, b) => a - b);
    const gap = spacings.length ? spacings[spacings.length >> 1] : 30;

    g.fillStyle = "rgba(128,128,128,0.07)";                         /* every other bar a little lighter */
    ticks.forEach((t, i) => {
      if (t.beat !== 1 || Math.floor(t.at / 4) % 2) return;
      g.fillRect(x(t.dt), 0, gap * 4, h);
    });

    /* the loop: a light tint, so the beats, the waveform and the markers of its jumps back stand out on it */
    g.fillStyle = loopColor;
    g.globalAlpha = 0.1;
    ticks.forEach((t, i) => {
      if (!t.inLoop) return;
      const next = ticks[i + 1], width = next ? Math.max(0, x(next.dt) - x(t.dt)) : gap;
      g.fillRect(x(t.dt), 0, width, h);
    });
    g.globalAlpha = 1;

    if (options.wave && options.cues) {
      for (const cue of options.cues) {
        const beat = options.wave.beatOf(cue.ms / 1000);
        for (const offset of v.cueOffsets(ticks, beat)) {
          const px = x(offset);
          if (0 <= px && px < w) cueMarker(g, px, h, cue);
        }
      }
    }

    if (options.wave) v.waveform(g, options.wave, ticks, x, gap, w, h, text);

    g.font = "10px ui-monospace, Menlo, Consolas, monospace";
    g.textBaseline = "top";
    ticks.forEach((t) => {
      const px = x(t.dt), past = t.dt < 0;
      if (px < -2 || px > w + 2) return;
      g.globalAlpha = past ? 0.45 : 1;
      g.strokeStyle = t.beat === 1 ? first : muted;
      g.lineWidth = t.beat === 1 ? 2 : 1;
      g.beginPath();
      g.moveTo(px + 0.5, t.beat === 1 ? 3 : h * 0.5);
      g.lineTo(px + 0.5, h - 3);
      g.stroke();
      if (gap >= 15) {
        g.fillStyle = t.beat === 1 ? text : muted;
        g.fillText(String(options.bars ? t.beat : Math.round(t.at) + 1), px + 3, t.beat === 1 ? 4 : h * 0.5 - 10);
      }
      if (t.wrap) {                     /* the loop goes back here: one marker, the same wherever it is, its past dimmer */
        g.globalAlpha = past ? 0.6 : 1;
        g.strokeStyle = loopColor;
        g.lineWidth = 2;
        g.beginPath();
        g.moveTo(px - 0.5, 0);
        g.lineTo(px - 0.5, h);
        g.stroke();
        g.fillStyle = loopColor;
        g.beginPath();                                              /* a flag at the top, pointing into the new pass */
        g.moveTo(px - 1, 0);
        g.lineTo(px + 6, 0);
        g.lineTo(px - 1, 7);
        g.fill();
        g.fillText("↻", px + 3, h - 12);
      }
    });
    g.globalAlpha = 1;

    g.fillStyle = text;                                             /* the playhead */
    g.fillRect(head - 1, 0, 2, h);
    g.beginPath();
    g.moveTo(head - 5, 0);
    g.lineTo(head + 5, 0);
    g.lineTo(head, 6);
    g.fill();

    const coming = plan.loop && plan.loopAhead > 0.05 ? "LOOP " + plan.loop + " in " + (Math.round(plan.loopAhead * 10) / 10) + " beats" : "";
    const label = options.label || coming || (plan.stopped ? (plan.loop ? "stopped, LOOP " + plan.loop : "stopped") : plan.loop ? "LOOP " + plan.loop : plan.looping ? "LOOP" : "");
    if (label) {                                                    /* on a chip, so that it does not run into the numbers */
      g.font = "bold 10px ui-monospace, Menlo, Consolas, monospace";
      const width = g.measureText(label).width + 10;
      g.fillStyle = color("--lcd-bg", "#0a0c0e");
      g.globalAlpha = 0.92;
      g.fillRect(w - width - 4, h - 17, width, 14);
      g.globalAlpha = 1;
      g.fillStyle = plan.loop || plan.looping ? loopColor : muted;
      g.fillText(label, w - width + 1, h - 15);
    }
  };

  /* A real player's track, from the bench's api/player/IP/waveform: its detail as peaks (0 to 100, RATE a second), its overview
   * as heights, and its beat grid, which maps a beat of the track (counted from 0, as a player's ticks are) to its second, the
   * beats' own times between them and the last interval past the ends. The players' colours are not sent: the strip is drawn
   * as a bench deck's is. */
  v.realWave = (data) => {
    /* the bench sends heights only, 0 to 100, a byte each, whatever the player's style (RGB or the older blue) */
    const bytes = (text) => Array.from(atob(text), (c) => c.charCodeAt(0));
    const peaks = bytes(data.detail), overview = bytes(data.overview);
    const times = data.grid.map((beat) => beat[0] / 1000), bars = data.grid.map((beat) => beat[1]), n = times.length;
    const step = (i) => n > 1 ? times[Math.min(Math.max(i, 0), n - 2) + 1] - times[Math.min(Math.max(i, 0), n - 2)] : 0.5;
    const beatTime = (b) => {
      if (b <= 0 || n < 2) return times[0] + b * step(0);
      if (b >= n - 1) return times[n - 1] + (b - n + 1) * step(n - 2);
      const i = Math.floor(b);
      return times[i] + (b - i) * (times[i + 1] - times[i]);
    };
    const beatOf = (seconds) => {                                   /* the inverse: the beat at a second of the track */
      if (n < 2 || seconds <= times[0]) return (seconds - times[0]) / step(0);
      if (seconds >= times[n - 1]) return n - 1 + (seconds - times[n - 1]) / step(n - 2);
      let lo = 0, hi = n - 1;
      while (hi - lo > 1) { const mid = (lo + hi) >> 1; if (times[mid] <= seconds) lo = mid; else hi = mid; }
      return lo + (seconds - times[lo]) / (times[hi] - times[lo]);
    };
    return {key: data.key, peaks: v.smooth(peaks), rate: data.rate || 150, overview, beatTime, beatOf, bars,
            duration: peaks.length / (data.rate || 150)};
  };

  /* A real player that moves through its track: playing, or held on CUE (cue playing), when its play flag is off */
  v.moving = (st) => !!st && (st.play || ["playing", "looping", "cue playing", "cue scratching"].includes(st.state));
  /* One that runs on at its tempo: playing, or held on CUE. Not one scratched, whose place goes where the jog takes it */
  v.advancing = (st) => !!st && (st.play || st.state === "cue playing");

  /* Where a real player is in its track, in seconds, and how it is known: its precise position (the CDJ-3000's, many a second),
   * else its last beat and its tempo since, which is an estimate between beats and only the beat while it is paused. now and the
   * device's times are the bench's. Null when nothing says. */
  v.trackPlace = (device, wave, now) => {
    const st = device.status, precise = device.precise;
    if (!st || !wave) return null;
    if (precise && precise.at != null && now - precise.at < 1.5) {
      const rate = 1 + (precise.pitch || 0) / 100;
      return {seconds: precise.position_ms / 1000 + (v.advancing(st) ? (now - precise.at) * rate : 0), estimated: false};
    }
    if (v.moving(st) && device.phase && st.track_beat != null) {
      const [t, pos, bpm] = device.phase;
      return {seconds: wave.beatTime(pos + Math.max(0, now - t) * bpm / 60), estimated: true};
    }
    /* stopped: where the bench followed it to (held), else where the bench says it stands at its cue (on the track's
       first beat, the reported beat itself), else the beat after the reported one. A cue sits on a beat, a hair before
       it, so the player reports the beat before the one it waits on */
    if (device.held != null) return {seconds: wave.beatTime(device.held), estimated: false};
    if (st.stands != null) return {seconds: wave.beatTime(st.stands), estimated: true};
    if (st.track_beat != null) return {seconds: wave.beatTime(st.track_beat), estimated: true};
    return null;
  };

  /* The whole track, small: its loudness, the part played dimmer, and the playhead. */
  v.drawOverview = (canvas, wave, place, cues = []) => {
    const ratio = window.devicePixelRatio || 1, w = canvas.clientWidth, h = canvas.clientHeight;
    if (!w || !h) return;
    if (canvas.width !== Math.round(w * ratio) || canvas.height !== Math.round(h * ratio)) {
      canvas.width = Math.round(w * ratio);
      canvas.height = Math.round(h * ratio);
    }
    const g = canvas.getContext("2d"), text = color("--strip-fg", "#e6e8ec"), muted = color("--strip-muted", "#8f95a1");
    g.setTransform(ratio, 0, 0, ratio, 0, 0);
    g.clearRect(0, 0, w, h);
    const cols = wave.overview, at = place ? Math.max(0, Math.min(1, place.seconds / wave.duration)) * w : -1, mid = h / 2;
    for (let px = 0; px < w; px++) {
      const from = Math.floor(px * cols.length / w), to = Math.max(from + 1, Math.floor((px + 1) * cols.length / w));
      let top = 0;
      for (let i = from; i < to && i < cols.length; i++) top = Math.max(top, cols[i]);
      const a = Math.max(0.5, top * h * 0.46 / 100);
      g.fillStyle = px < at ? muted : text;
      g.globalAlpha = px < at ? 0.35 : 0.5;
      g.fillRect(px, mid - a, 1, 2 * a);
    }
    g.globalAlpha = 1;
    for (const cue of cues) {
      const position = cue.ms / 1000;
      if (0 <= position && position < wave.duration) cueMarker(g, position / wave.duration * w, h, cue);
    }
    if (at >= 0) {
      g.fillStyle = text;
      g.fillRect(Math.round(at) - 1, 0, 2, h);
    }
  };

  return v;
})();
