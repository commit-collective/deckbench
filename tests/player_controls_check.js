// Exercise the actual discovered-player controls without sending packets.
"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const calls = [];
const context = vm.createContext({
  h: (tag, attrs, ...children) => ({tag, attrs, children: children.flat().filter(Boolean)}),
  devId: d => d.ip, beatIndicators: () => null,
  act: url => calls.push(url),
  api: url => { calls.push(url); return Promise.resolve({}); }, toast: () => {},
  buildPlayerLoad: () => null,
  window: {confirm: () => assert.fail("Player buttons must send their commands without a confirmation")},
});
const script = fs.readFileSync(path.join(__dirname, "..", "deckbench", "ui", "app.js"), "utf8");
const buttons = script.slice(script.indexOf("const LOOPS"), script.indexOf("/* The moves"));
vm.runInContext(buttons, context);
vm.runInContext("function identity() {" + script.split("function identity() {")[1].split("/* A card's state")[0], context);
vm.runInContext("function playerCommand(" + script.split("function playerCommand(")[1].split("function buildPlayerLoad")[0], context);
vm.runInContext("function buildDevice(d) {" + script.split("function buildDevice(d) {")[1].split("function renderDevices()")[0], context);
const card = context.buildDevice({ip: "127.0.0.9", kind: "player", model: "CDJ-2000NXS2"});
const find = (node, predicate) => predicate(node) ? node : (node.children || []).map(child => find(child, predicate)).find(Boolean);
const control = find(card, node => node.attrs && node.attrs.class === "player-control");
assert.strictEqual(control.attrs.hidden, true, "Controls stay hidden until the backend reports eligibility");
const identity = find(card, node => node.tag === "details" && node.attrs.class === "deck-id");
assert(identity, "Player identity can expand with native touch and keyboard controls");
assert(find(identity, node => node.tag === "summary" && node.attrs.title), "Identity has a full-value tooltip");
assert(!find(control, node => node.tag === "input" && node.attrs.type === "checkbox"), "Player control is a setting, not a box on each card");
assert.strictEqual(calls.length, 0, "Building controls must never send a command");
// the switches, as a bench deck's: SYNC asks for the opposite of what it shows
const switches = find(card, node => node.attrs && node.attrs.class === "switches player-switches");
assert.strictEqual(switches.attrs.hidden, true, "Switches stay hidden until the backend reports eligibility");
for (const [label, command, pressed] of [["PLAY", "play-pause", "false"], ["START", "start", "false"],
  ["STOP", "stop", "false"], ["SYNC", "sync-on", "false"],
  ["SYNC", "sync-off", "true"], ["MASTER", "master", "false"]]) {
  const button = find(switches, node => node.tag === "button" && node.children[0] === label);
  button.attrs.onclick({currentTarget: {dataset: {number: "2"}, getAttribute: () => pressed}});
  assert.strictEqual(calls.pop(), "api/player/127.0.0.9/command/" + command + "?number=2");
}
const extra = find(card, node => node.attrs && node.attrs.class === "player-loop-cues");
assert.strictEqual(extra.attrs.hidden, true, "Loop and cue controls wait for model capabilities");
for (const command of ["loop-in", "loop-out", "four-beat-loop", "reloop-exit", "hot-cue-1",
  "beat-jump-back", "beat-jump-forward", "beat-jump-back-16", "beat-jump-forward-8",
  "hot-cue-8", "hot-cue-delete-8", "beat-loop-0.25", "beat-loop-32", "quantize", "slip",
  "loop-half", "loop-double", "beat-jump-back-32", "beat-jump-forward-64"]) {
  const button = find(extra, node => node.attrs && node.attrs["data-command"] === command);
  assert.strictEqual(button.attrs.disabled, true, "A new control waits for player state");
  button.attrs.onclick({currentTarget: {dataset: {number: "2"}}});
  assert.strictEqual(calls.pop(), "api/player/127.0.0.9/command/" + command + "?number=2");
}
const cue = find(switches, node => node.tag === "button" && node.children[0] === "CUE");
const pad = {dataset: {}};
assert.strictEqual(context.cuePad(pad, "hot-cue-8", [{slot: 8, ms: 64000, loop: true}], "Hot Cue 8"),
  "Hot Cue 8 · 1:04 · saved loop");
assert.strictEqual(pad.dataset.cue, "loop");
assert.strictEqual(context.cuePad(pad, "hot-cue-8", [{slot: 0, ms: 64000}], "Hot Cue 8"), "Hot Cue 8 · empty");
assert.strictEqual(pad.dataset.cue, undefined);
assert(cue.attrs.onpointerdown && cue.attrs.onpointerup && cue.attrs.onkeyup, "CUE follows the finger");
const mixer = context.buildDevice({ip: "127.0.0.33", kind: "mixer"});
assert.strictEqual(find(mixer, node => node.attrs && node.attrs.class === "player-control"), undefined);
console.log("ok");
