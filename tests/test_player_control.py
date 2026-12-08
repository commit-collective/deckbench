# SPDX-License-Identifier: MIT OR Apache-2.0
"""Explicit hardware transport commands, independent of mixer simulation."""
import json
import socket
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from _ports import fresh
from deckbench.core import Deck, World
from deckbench.protocols import transport
from deckbench.protocols.prolink import Prolink
from deckbench.scenario import Scenario
from deckbench.web import serve


class PlayerControl(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.world.decks[3] = Deck(self.world, 3, 128, "bench")
        self.net = Prolink(self.world, ports=fresh())
        self.net.control_on = self.net.auto_info = self.net.auto_waves = False    # these tests arm each player
        other = World()
        other.decks[2] = Deck(other, 2, 124, "external")
        self.player = Prolink(other, profile="cdj-2000nxs2").decks[2]
        self.ip = "127.0.0.9"
        self.feed()

    def feed(self):
        self.net.monitor.recent.clear()
        self.net.monitor.feed(self.player.status(), self.ip, self.net.ports.update)

    def call(self, action, value, number="2"):
        return self.net.player_api(["player", self.ip, action, value], {"number": [number]})

    def test_a_player_with_no_track_has_no_tempo(self):
        status = bytearray(self.player.status())
        status[0x92:0x94] = bytes((0xFF, 0xFF))      # what an idle player sends: not 655.35 BPM
        self.net.monitor.recent.clear()
        self.net.monitor.feed(bytes(status), self.ip, self.net.ports.update)
        st = self.net.info()["devices"][0]["status"]
        self.assertEqual((st["bpm"], st["track_bpm"]), (None, None))
        self.assertIsNone(self.net.external_master_bpm())

    def test_a_cue_on_the_first_beat_keeps_its_place(self):
        """Before the first beat a player with a track reports beat 0: the track is there, not gone."""
        status = bytearray(self.player.status())
        status[0xA0:0xA4] = bytes(4)
        for rbid, beat in ((102, 0), (0, None)):
            status[0x2C:0x30] = rbid.to_bytes(4, "big")
            self.net.monitor.recent.clear()
            self.net.monitor.feed(bytes(status), self.ip, self.net.ports.update)
            self.assertEqual(self.net.info()["devices"][0]["status"]["track_beat"], beat, rbid)

    def test_default_denies_commands_and_arm_sends_nothing(self):
        with patch.object(self.net.decks[3], "send") as send:
            self.assertEqual(self.call("command", "stop")[0], 403)
            self.assertEqual(self.call("arm", "1")[0], 200)
            send.assert_not_called()
        self.assertTrue(self.net.info()["devices"][0]["transport_armed"])
        self.assertFalse(self.net.mixer.on)

    def test_metadata_is_read_only_and_tracks_the_loaded_identity(self):
        self.world.decks[3].enabled = True
        with patch("deckbench.metadata.read_track_metadata", return_value={"title": "Synthetic track"}) as read:
            self.assertEqual(self.call("metadata", "refresh")[0], 200)
        self.assertEqual(read.call_args.args[:5], (self.ip, "127.0.0.3", 3, 3, 102))
        self.assertFalse(self.net.info()["devices"][0]["transport_armed"])
        self.assertEqual(self.net.info()["devices"][0]["metadata"]["title"], "Synthetic track")
        self.player.rbid = 103
        self.feed()
        self.assertIsNone(self.net.info()["devices"][0]["metadata"])

    def test_metadata_without_a_sender_comes_from_the_drive(self):
        """No bench player 1 to 4 to ask the database as: the title is read from the media's export.pdb instead, from
        the bench's address. A CD track has no export.pdb: that one needs a player to ask as."""
        def state():
            return self.net.info()["devices"][0]
        self.assertTrue(state()["metadata_available"])
        with patch("deckbench.metadata.read_track_metadata") as read, \
                patch.object(Prolink, "drive_metadata", return_value={"title": "From the drive"}) as drive:
            self.assertEqual(self.call("metadata", "refresh")[0], 200)
        read.assert_not_called()
        self.assertEqual(drive.call_args.args[1:3], (3, 102))
        self.assertEqual(state()["metadata"]["title"], "From the drive")
        self.assertEqual(state()["waveform"]["state"], "none")          # a waveform still needs a player to ask as
        self.assertIn("enable", state()["waveform"]["reason"])
        device = state()
        cd = dict(device, status=dict(device["status"], slot=1))
        self.assertIn("enable", self.net.metadata_context(cd)[2])

    def test_a_refused_database_falls_back_to_the_drive(self):
        self.world.decks[3].enabled = True
        with patch("deckbench.metadata.read_track_metadata", side_effect=ValueError("source rejected")), \
                patch.object(Prolink, "drive_metadata", return_value={"title": "From the drive"}) as drive:
            self.assertEqual(self.call("metadata", "refresh")[0], 200)
        self.assertEqual(drive.call_args.args[3], "127.0.0.3")             # from the asking deck's address
        with patch("deckbench.metadata.read_track_metadata", side_effect=ValueError("source rejected")), \
                patch.object(Prolink, "drive_metadata", side_effect=OSError("no answer")):
            code, body = self.call("metadata", "refresh")
        self.assertEqual(code, 400)
        self.assertIn("source rejected", body["error"])
        self.assertIn("no answer", body["error"])

    def test_the_title_is_read_from_a_players_share(self):
        """End to end against a small NFS server answering as the players do (tests/test_nfs.py)."""
        from test_nfs import FakePlayer
        from deckbench.protocols.pdb import build_pdb
        share = FakePlayer({"/C/PIONEER/rekordbox/export.pdb": build_pdb({101: "Other", 102: "Caf\u00e9 on the drive"})},
                           address=self.ip)
        self.addCleanup(share.stop)
        self.net.nfs_portmap = share.port
        self.assertEqual(self.call("metadata", "refresh")[0], 200)
        self.assertEqual(self.net.info()["devices"][0]["metadata"]["title"], "Caf\u00e9 on the drive")
        self.assertEqual(self.call("metadata", "refresh")[0], 200)      # read again only if the file changed
        self.assertEqual(share.names.count("export.pdb"), 2)            # looked up each time, for its size and date

    def test_metadata_requires_analyzed_track_and_unambiguous_source(self):
        self.world.decks[3].enabled = True
        device = self.net.info()["devices"][0]
        for changes, word in (({"track_type": 2}, "analyzed"), ({"source": 4}, "source")):
            candidate = dict(device, status=dict(device["status"], **changes))
            self.assertIn(word, self.net.metadata_context(candidate)[2])
        self.world.decks[3].unplugged = True
        self.assertIsNone(self.net.metadata_context(device)[0])         # no one to ask as: the drive is read

    def test_unicast_targets_only_the_chosen_player(self):
        self.call("arm", "1")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind((self.ip, self.net.ports.beat))
            receiver.settimeout(1)
            for command, value in (("start", 0), ("stop", 1)):
                self.assertEqual(self.call("command", command)[0], 200)
                packet, source = receiver.recvfrom(1024)
                self.assertEqual(source[0], "127.0.0.3")
                self.assertEqual(packet[0x0A], 2)
                self.assertEqual(packet[0x21], 3)
                self.assertEqual(packet[0x24:0x28], bytes((2, value, 2, 2)))
        self.assertFalse(self.net.mixer.on)
        # Sending is not an acknowledgement and must not invent player state.
        self.assertFalse(self.net.info()["devices"][0]["status"]["play"])
        self.assertEqual(len([e for e in self.world.events.since(0) if e["kind"] == "player_transport"]), 2)

    def test_disarm_and_invalid_commands_send_nothing(self):
        self.call("arm", "1")
        self.call("arm", "0")
        with patch.object(self.net.decks[3], "send") as send:
            self.assertEqual(self.call("command", "start")[0], 403)
            self.assertEqual(self.call("command", "pause")[0], 400)
            self.assertEqual(self.call("arm", "yes")[0], 400)
            self.assertEqual(self.call("arm", "1", "1")[0], 409)
            send.assert_not_called()

    def test_expiry_disarms_player(self):
        self.call("arm", "1")
        with patch("deckbench.protocols.monitor.time.time", return_value=time.time() + 9):
            self.assertEqual(self.call("command", "stop")[0], 400)
        self.feed()
        self.assertEqual(self.call("command", "stop")[0], 403)

    def test_identity_change_disarms_player(self):
        self.call("arm", "1")
        next(iter(self.net.monitor.devices.values()))["mac"] = "02:00:00:00:00:99"
        self.assertEqual(self.call("command", "stop")[0], 403)

    def test_conflicting_number_disarms_player(self):
        self.call("arm", "1")
        self.player.name = b"XDJ-1000MK2"
        self.net.monitor.feed(self.player.status(), "127.0.0.8", self.net.ports.update)
        self.assertEqual(self.call("command", "stop")[0], 400)

    def test_an_all_in_one_shows_each_deck_and_controls_none(self):
        """Two decks on one address, as an XDJ-XZ has: each is its own device, and neither is controlled."""
        other = World()
        other.decks[1] = Deck(other, 1, 124, "external")
        deck1 = Prolink(other, profile="cdj-2000nxs2").decks[1]
        deck1.name = self.player.name = b"XDJ-XZ"
        self.net.monitor.devices.clear()
        self.feed()
        self.net.monitor.feed(deck1.status(), self.ip, self.net.ports.update)
        devices = self.net.info()["devices"]
        self.assertEqual(sorted(d["number"] for d in devices), [1, 2])
        self.assertTrue(all(d["shared_address"] and not d["transport_available"] for d in devices))
        self.assertEqual(self.net.at_address(devices, self.ip, 1)["number"], 1)
        self.assertEqual(self.net.at_address(devices, self.ip, "2")["number"], 2)
        self.assertIsNone(self.net.at_address(devices, self.ip, 3))
        self.assertEqual(self.call("command", "stop", number="1")[0], 400)
        for sibling in self.net.monitor.devices.values():
            if sibling["number"] == 1:
                sibling["seen"] -= 10
        devices = self.net.control_devices()
        self.assertEqual(sum(d["online"] for d in devices), 1)
        self.assertTrue(all(d["shared_address"] and not d["transport_available"] for d in devices))

    def test_unsupported_model_and_numbers_are_rejected(self):
        self.net.monitor.devices.clear()
        self.player.name = b"CDJ-3000"
        self.feed()
        self.assertEqual(self.call("arm", "1")[0], 200)
        self.assertEqual(self.call("command", "start")[0], 400)
        self.net.monitor.devices.clear()
        self.player.name = b"CDJ-2000NXS2"
        self.player.deck.number = 5
        self.feed()
        self.assertEqual(self.call("arm", "1", "5")[0], 400)

    def test_nxs2_steps_send_the_validated_button_sequence(self):
        self.call("arm", "1")
        for button, key in (("hot-cue-1", 0x46), ("beat-jump-back", 0x5a),
                            ("beat-jump-forward", 0x5b), ("loop-in", 0x1e),
                            ("loop-out", 0x1f), ("reloop-exit", 0x20), ("four-beat-loop", 0x24)):
            with self.subTest(button=button), patch.object(self.net.decks[3], "send") as send:
                step = {"do": "player", "player": 2, "press": button}
                self.assertTrue(all(ok for ok, _ in self.net.check_steps([step])))
                self.assertTrue(self.net.player_do(step)[0])
                packets = [call.args[1] for call in send.call_args_list]
                self.assertEqual([p[36:40] for p in packets],
                                 [bytes((n, 0, 2, 0)) for n in (1, 0, 0, 2)])
                self.assertEqual(packets[1][42:], bytes((key, 0, 0, 1, 0, 0)))
                self.assertEqual(packets[2][42:], bytes((key, 0, 0, 0, 0, 0)))

    def test_extra_buttons_require_opt_in_a_track_and_a_supported_player(self):
        step = {"do": "player", "player": 2, "press": "hot-cue-1"}
        with patch.object(self.net.decks[3], "send") as send:
            self.assertEqual(self.call("command", "hot-cue-1")[0], 403)
            self.call("arm", "1")
            self.player.rbid = 0
            self.feed()
            self.assertEqual(self.call("command", "hot-cue-1")[0], 409)
            self.net.monitor.devices.clear()
            self.player.name = b"CDJ-3000X"
            self.feed()
            self.call("arm", "1")
            self.assertEqual(self.call("command", "hot-cue-1")[0], 400)
            self.assertFalse(self.net.control_devices()[0]["extra_buttons"])
            self.assertTrue(any(not ok and "hot-cue-1" in msg for ok, msg in self.net.check_steps([step])))
            send.assert_not_called()

    def test_cdj3000_pad_commands_keep_the_big_endian_format(self):
        self.net.monitor.devices.clear()
        self.player.name = b"CDJ-3000"
        self.feed()
        self.call("arm", "1")
        self.assertIn("beat-jump-forward-64", self.net.control_devices()[0]["extra_buttons"])
        for button, key in (("hot-cue-8", 0x4d), ("hot-cue-delete-1", 0x50), ("hot-cue-delete-8", 0x57),
                            ("beat-loop-0.25", 0x3c), ("beat-jump-back-32", 0x64),
                            ("beat-jump-forward-64", 0x67), ("loop-half", 0x23), ("loop-double", 0x22)):
            with self.subTest(button=button), patch.object(self.net.decks[3], "send") as send:
                step = {"do": "player", "player": 2, "press": button}
                self.assertTrue(all(ok for ok, _ in self.net.check_steps([step])))
                self.assertTrue(self.net.player_do(step)[0])
                packets = [call.args[1] for call in send.call_args_list]
                self.assertEqual([p[36:40] for p in packets], [bytes((0, n, 0, 0)) for n in (1, 0, 0, 2)])
                self.assertEqual(packets[1][40:], bytes((0, 1, 0, key, 0, 1, 0, 0)))
                self.assertEqual(packets[2][40:], bytes((0, 1, 0, key, 0, 0, 0, 0)))

    def test_sync_commands_use_the_documented_packet_and_stay_opt_in(self):
        self.assertEqual(self.call("command", "master")[0], 403)
        self.call("arm", "1")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind((self.ip, self.net.ports.beat))
            receiver.settimeout(1)
            for command, value in (("sync-on", 0x10), ("sync-off", 0x20), ("master", 1)):
                self.assertEqual(self.call("command", command)[0], 200)
                packet, source = receiver.recvfrom(1024)
                self.assertEqual((packet[0x0A], packet[0x21], packet[0x2B]), (0x2A, 3, value))
                self.assertEqual(source[0], "127.0.0.3")
        self.assertFalse(self.net.info()["devices"][0]["status"]["master"])

    def test_missing_target_never_sends(self):
        self.ip = "127.0.0.99"
        self.assertEqual(self.call("arm", "1")[0], 400)

    def test_no_available_sender_never_sends(self):
        self.call("arm", "1")
        self.world.decks[3].unplugged = True
        self.assertEqual(self.call("command", "stop")[0], 400)

    def test_sender_number_must_be_unused(self):
        self.call("arm", "1")
        packet = bytearray(self.player.status())
        packet[0x21] = 3
        self.net.monitor.feed(packet, "127.0.0.8", self.net.ports.update)
        self.assertEqual(self.call("command", "stop")[0], 400)

    def test_record_mix_captures_xdj_commands_from_the_http_route(self):
        self.net.monitor.devices.clear()
        self.player.name = b"XDJ-1000MK2"
        deck = self.player.deck
        self.feed()
        self.assertEqual(self.net.control_devices()[0]["extra_buttons"], list(transport.NXS2_EXTRA_BUTTONS))
        self.assertEqual(self.call("command", "hot-cue-8")[0], 403)
        self.call("arm", "1")
        self.assertTrue(all(ok for ok, _ in self.net.check_steps([
            {"do": "player", "player": 2, "press": "beat-jump-forward-16"},
        ])))
        deck.playing = True
        self.feed()
        server = serve(self.world, "127.0.0.1", 0)
        base = "http://127.0.0.1:%d/api/" % server.server_address[1]

        def post(path):
            request = urllib.request.Request(base + path, method="POST")
            with urllib.request.urlopen(request, timeout=3) as response:
                return json.load(response)

        presses = (("hot-cue-8", 0), ("beat-jump-forward-16", 0), ("beat-loop-0.25", 0.25),
                   ("loop-in", 0.125), ("loop-out", 0.25), ("reloop-exit", 0))

        def deliver(sock, packet, destination):
            if len(packet) == 48 and packet[45]:
                command = next(button for button, key in transport.NXS2_EXTRA_BUTTONS.items() if key == packet[42])
                if command == "hot-cue-8":
                    status = bytearray(self.player.status())
                    status[0xA0:0xA4] = (49).to_bytes(4, "big")
                    self.net.monitor.recent.clear()
                    self.net.monitor.feed(status, self.ip, self.net.ports.update)
                else:
                    beats = dict(presses)[command]
                    deck.loop = (0, beats) if beats else None
                    self.feed()

        try:
            post("mix/start")
            self.feed()
            with patch.object(self.net.decks[3], "send", side_effect=deliver):
                for press, _ in presses:
                    post("player/%s/command/%s?number=2" % (self.ip, press))
                got = post("mix/stop")["scenario"]
                problems = got.get("problems", [])          # it plays when it begins, H before its cues were read
                self.assertEqual([x for x in problems if "was playing when the recording began" not in x
                                  and "before Deckbench had read the track's hot cues" not in x], [])
                scenario = Scenario({"steps": got["steps"], "record_mix": got.get("record_mix")})
                commands = [step for step in scenario.steps if step.get("press") in transport.NXS2_EXTRA_BUTTONS]
                self.assertEqual([step["press"] for step in commands], [press for press, _ in presses])
                self.assertFalse([step["text"] for step in scenario.steps
                                  if step["do"] == "log" and "by hand" in step["text"]], scenario.steps)
                for command in commands:
                    i = scenario.steps.index(command)
                    guard = next(step for step in reversed(scenario.steps[:i])
                                 if step["do"] == "expect_player" and step.get("required")
                                 and step["at"] == command["at"])
                    self.assertEqual(guard["match"]["rbid"], self.player.rbid)
                    self.assertEqual(guard["match"]["model"], "XDJ-1000MK2")
                    self.assertTrue(scenario.do(self.world, guard, 0)[0])
                    if command.get("guard"):                # a recall: the pad must hold a cue, never set here
                        self.assertNotIn("empty", command["guard"])
                        with patch.object(self.net, "read_pad", return_value=[]):
                            self.assertFalse(scenario.do(self.world, command, 0)[0])
                        cue = [{"slot": command["guard"]["pad"], "ms": 1000, "loop": False}]
                        with patch.object(self.net, "read_pad", return_value=cue):
                            self.assertTrue(scenario.do(self.world, command, 0)[0])
                        continue
                    self.assertTrue(scenario.do(self.world, command, 0)[0])
                    if command["press"] in ("beat-loop-0.25", "reloop-exit"):
                        result = next(step for step in scenario.steps[i + 1:]
                                      if step["do"] == "expect_player" and not step.get("required"))
                        self.assertTrue(scenario.do(self.world, result, 0)[0])
        finally:
            server.shutdown()
            server.server_close()

    def test_http_route_requires_arming(self):
        server = serve(self.world, "127.0.0.1", 0)
        base = "http://127.0.0.1:%d/api/player/%s/" % (server.server_address[1], self.ip)
        try:
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(base + "command/stop?number=2", method="POST"), timeout=2)
            self.assertEqual(error.exception.code, 403)
            error.exception.close()
            with urllib.request.urlopen(urllib.request.Request(base + "arm/1?number=2", method="POST"), timeout=2) as response:
                state = json.load(response)
            self.assertTrue(state["protocols"]["prolink"]["devices"][0]["transport_armed"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
