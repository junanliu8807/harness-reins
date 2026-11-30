"""Machines started from one image join a main machine with a join code (docs/design/link-join.md, J1-J7).

Each machine is its own REINS_HOME. Copying a template's REINS_HOME stands in for
``docker commit`` and ``docker run``; the host name each machine sees is switched with
``self.host``. The tower's work is done step by step in this process.
"""
import json
import os
from pathlib import Path
import shutil
import threading
import time
import unittest
from unittest import mock

from harness_reins.core import linkwire
from harness_reins.engine import joining, link_sync, messages
from harness_reins.store import layout, link

from test_messages import CLAUDE_SESSION, CODEX_THREAD, MessageTestCase, inside


class JoinTestCase(MessageTestCase):
    """The main machine is this test's REINS_HOME (host ``hub``), with the Codex session ``planner``."""

    def setUp(self):
        super().setUp()
        self.shared = self.root / "shared"
        self.shared.mkdir()
        self.host = "hub"
        patcher = mock.patch.object(linkwire, "host_name", lambda: self.host)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.on_hub = inside("codex", CODEX_THREAD)
        self.assertEqual(self.reins(self.on_hub, "session", "register", "planner")[0], 0)
        self.code = self.stand()

    def stand(self, *extra):
        self.host = "hub"
        code, out, err = self.reins({}, "link", "connect", "--dir", str(self.shared), "--standing", *extra)
        self.assertEqual(code, 0, err)
        return next(line for line in out.splitlines() if "--code " in line).split("--code ")[1].split()[0]

    def home(self, name):
        return self.root / name

    def queue_of(self, name):
        return self.home(name) / "queue"

    def template(self, *extra, code=True, name="tmpl"):
        self.host = name
        arguments = ["link", "connect", "--dir", str(self.shared), *(["--code", self.code] if code else []),
                     "--on-start", *extra]
        result = self.reins({"REINS_HOME": str(self.home(name))}, *arguments)
        self.assertEqual(result[0], 0, result[2])
        return result

    def start(self, name, template="tmpl", **env):
        """docker run: a copy of the template's home under the host name ``name``, and one tower round."""
        if not self.home(name).exists():
            shutil.copytree(self.home(template), self.home(name))
        return self.round(name, **env)

    def round(self, name, **env):
        self.host = name
        with mock.patch.dict(os.environ, env):
            joining.step(self.queue_of(name))
        self.host = "hub"
        joining.step(self.queue)
        return link.load_join_status(self.queue_of(name))

    def carry(self, *names, rounds=3):
        for _ in range(rounds):
            for name in names:
                for queue, host in ((self.queue, "hub"), (self.queue_of(name), name)):
                    self.host = host
                    for peer in link.peers(queue):
                        if host == "hub" and peer.get("node") != link.node_id(self.queue_of(name)):
                            continue
                        messages.report(queue, now=time.time())
                        link_sync.step(queue, str(peer["alias"]))
                        messages.import_inbound(queue)
        self.host = "hub"

    def members(self):
        return {str(peer["alias"]): peer for peer in link.peers(self.queue) if peer.get("join")}


class ImageTests(JoinTestCase):
    def test_copies_of_one_image_each_get_their_own_identity_and_name(self):
        self.template("--as", "gpu-{n}")
        self.round("tmpl")
        self.assertEqual(link.peers(self.queue_of("tmpl")), [])  # the template never joins
        self.assertEqual(link.load_join_status(self.queue_of("tmpl"))["state"], "template")
        self.start("c1")
        self.start("c2")
        members = self.members()
        self.assertEqual(sorted(members), ["gpu-1", "gpu-2"])
        nodes = {link.node_id(self.queue_of(name)) for name in ("c1", "c2")}
        self.assertEqual(nodes, {peer["node"] for peer in members.values()})
        self.assertEqual(len(nodes), 2)
        self.carry("c1", "c2")
        [hub] = link.peers(self.queue_of("c1"))
        self.assertEqual((hub["alias"], hub["known_as"]), ("hub", link.peer_by_node(
            self.queue, link.node_id(self.queue_of("c1")))["alias"]))
        self.host = "c1"
        code, out, _ = self.reins({"REINS_HOME": str(self.home("c1"))}, "link", "list")
        self.assertIn("the main machine calls this one gpu-", out)

    def test_a_copy_of_a_template_that_already_had_an_identity_makes_a_new_one(self):
        self.template()
        self.host = "tmpl"
        guard = link.lock(self.queue_of("tmpl"))
        try:
            template_node = link.node_id(self.queue_of("tmpl"))  # something on the template made one
        finally:
            link.queue_store.release_owner_lock(guard, remove=False)
        self.start("c1")
        self.assertNotEqual(link.node_id(self.queue_of("c1")), template_node)

    def test_messages_travel_both_ways_and_a_restart_or_a_volume_keeps_the_pairing(self):
        self.template("--as", "gpu-{n}")
        self.start("c1")
        self.host = "c1"
        worker = dict(inside("claude", CLAUDE_SESSION), REINS_HOME=str(self.home("c1")))
        self.assertEqual(self.reins(worker, "session", "register", "worker")[0], 0)
        self.carry("c1")
        self.host = "hub"
        item = self.send(self.on_hub, "worker@gpu-1", "-m", "train the next one")
        self.carry("c1")
        [received] = link.all_messages(self.queue_of("c1"))
        self.assertEqual(received["origin_id"], item["id"])
        self.assertEqual(link.load_sent(self.queue, item["id"])["sent"]["state"], "forwarded")
        self.host = "c1"
        answer = self.send(worker, "planner@hub", "-m", "done")
        self.carry("c1")
        self.assertTrue(any(m.get("origin_id") == answer["id"] for m in link.all_messages(self.queue)))
        node, pair = link.node_id(self.queue_of("c1")), link.load_peer(self.queue_of("c1"), "hub")["pair"]
        self.round("c1")  # a restart
        self.start("c1-recreated", template="c1")  # the same ~/.reins on a volume, a new container
        self.assertEqual(link.node_id(self.queue_of("c1-recreated")), node)
        self.assertEqual(link.load_peer(self.queue_of("c1-recreated"), "hub")["pair"], pair)
        self.assertEqual(sorted(self.members()), ["gpu-1"])

    def test_names_follow_the_rule_the_image_or_the_run_gives(self):
        self.template()
        self.start("c1")
        self.start("c2", REINS_NODE_NAME="trainer")
        self.start("c3", REINS_NODE_NAME="trainer")
        self.start("box7", REINS_NODE_NAME="{host}-{n}")
        self.assertEqual(sorted(self.members()), ["box7-1", "node-1", "trainer", "trainer-2"])
        code, _, err = self.reins({"REINS_HOME": str(self.home("t2"))}, "link", "connect", "--dir", str(self.shared),
                                  "--code", self.code, "--on-start", "--as", "GPU {x}")
        self.assertEqual(code, 2)
        self.assertIn("naming rule", err)
        status = self.start("c9", REINS_NODE_NAME="Not Valid")
        self.assertEqual(status["state"], "waiting")
        self.assertIn("not a usable machine name", status["error"])

    def test_a_new_code_keeps_members_and_turns_away_the_old_one(self):
        self.template()
        self.start("c1")
        self.carry("c1")
        self.stand()  # a new code
        self.host = "hub"
        item = self.send(self.on_hub, "planner@node-1", "-m", "still there?")
        self.carry("c1")
        self.assertEqual(link.load_sent(self.queue, item["id"])["sent"]["state"], "rejected")  # reached it: no such name
        status = self.start("c2")
        self.assertEqual(status["state"], "waiting")
        self.assertIn("new code", status["error"])
        self.assertEqual(sorted(self.members()), ["node-1"])
        self.host = "hub"
        code, out, _ = self.reins({}, "link", "remove", "--standing")
        self.assertEqual(code, 0)
        self.assertIn("no longer works", out)
        self.assertFalse(any(path.name.startswith("join-") for path in self.shared.iterdir()))

    def test_the_shared_directory_may_have_another_path_or_be_missing(self):
        elsewhere = self.root / "mnt-elsewhere"
        elsewhere.symlink_to(self.shared, target_is_directory=True)
        self.host = "tmpl"
        self.assertEqual(self.reins({"REINS_HOME": str(self.home("tmpl"))}, "link", "connect", "--dir",
                                    str(self.root / "not-mounted"), "--code", self.code, "--on-start")[0], 0)
        status = self.start("c1")
        self.assertIn("not there", status["error"])
        self.assertIn("REINS_LINK_DIR", status["error"])
        self.assertIn(("joining", status["error"]), link_sync.problems(self.queue_of("c1")))
        status = self.round("c1", REINS_LINK_DIR=str(elsewhere))
        self.assertEqual(status["state"], "joined")
        self.assertEqual(sorted(self.members()), ["node-1"])

    def test_the_code_can_come_at_start_instead_of_in_the_image(self):
        self.template(code=False)
        self.assertIsNone(link.load_join(self.queue_of("tmpl"))["code"])
        status = self.start("c1")
        self.assertIn("no join code", status["error"])
        self.assertEqual(self.round("c1", REINS_LINK_CODE=self.code)["state"], "joined")


class SafetyTests(JoinTestCase):
    def test_requests_and_offers_without_the_code_are_set_aside(self):
        root = next(path for path in self.shared.iterdir() if path.name.startswith("join-"))
        join = root.name[len("join-"):]
        pair = linkwire.new_pair_id()
        forged = linkwire.signed(linkwire.new_key(), dict(linkwire.hello("n-0123456789abcdef", "evil", pair=pair,
                                                                          join=join, rule="evil"), kind="join"))
        (root / "requests" / f"{pair}.json").write_bytes(linkwire.canonical(forged))
        joining.step(self.queue)
        self.assertEqual(link.peers(self.queue), [])
        self.assertFalse((root / "requests" / f"{pair}.json").exists())
        self.assertTrue(any("join request was set aside" in str(alert.get("reason")) for alert in link.alerts(self.queue)))
        (root / "offer.json").write_bytes(linkwire.canonical(linkwire.signed(linkwire.new_key(), linkwire.hello(
            "n-0123456789abcdef", "evil", join=join))))
        self.template()
        self.assertIn("no offer", self.start("c1")["error"])

    @unittest.skipIf(not hasattr(os, "mkfifo"), "no FIFOs here")
    def test_a_pipe_in_the_shared_directory_cannot_hold_up_the_tower(self):
        root = next(path for path in self.shared.iterdir() if path.name.startswith("join-"))
        os.mkfifo(root / "requests" / f"{linkwire.new_pair_id()}.json")
        done = threading.Event()
        worker = threading.Thread(target=lambda: (joining.step(self.queue), done.set()), daemon=True)
        worker.start()
        self.assertTrue(done.wait(10), "the tower round blocked on a FIFO")
        self.assertEqual(list((root / "requests").iterdir()), [])
        self.template()
        os.replace(root / "offer.json", root / "offer.bak")
        os.mkfifo(root / "offer.json")
        done.clear()
        worker = threading.Thread(target=lambda: (self.start("c1"), done.set()), daemon=True)
        worker.start()
        self.assertTrue(done.wait(10), "a member blocked on a FIFO offer")

    def test_a_request_made_with_a_code_since_renewed_is_not_admitted(self):
        standing = link.load_standing(self.queue)
        self.stand()
        record = {"node": "n-0123456789abcdef", "rule": "late-{n}", "protocols": list(linkwire.PROTOCOLS),
                  "features": list(linkwire.FEATURES)}
        self.assertIsNone(joining._admit(self.queue, standing, record, linkwire.new_pair_id()))
        self.assertEqual(link.peers(self.queue), [])

    def test_a_rule_must_leave_room_for_the_numbers(self):
        with self.assertRaises(Exception):
            linkwire.check_rule("{n}" + "a" * 30)
        linkwire.check_rule("{n}" + "a" * 28)

    def test_the_code_shows_nowhere_but_where_it_is_kept(self):
        key = self.code.rsplit(":", 1)[1]
        self.template()
        self.start("c1")
        self.carry("c1")
        outputs = [self.reins({}, "link", "list")[1], self.reins({}, "status")[1]]
        self.host = "c1"
        outputs.append(self.reins({"REINS_HOME": str(self.home("c1"))}, "link", "list")[1])
        for text in outputs:
            self.assertNotIn(key, text)
        for home in (self.root / "reins", self.home("c1")):
            for path in home.rglob("*"):
                if path.is_file() and path.name not in ("standing.json", "join.json"):
                    self.assertNotIn(key, path.read_text(encoding="utf-8", errors="replace"), path)
        for path in self.shared.rglob("*"):
            if path.is_file():
                self.assertNotIn(key, path.read_text(encoding="utf-8", errors="replace"), path)
        if os.name != "nt":
            self.assertEqual((layout.link_root(self.queue) / "standing.json").stat().st_mode & 0o777, 0o600)

    def test_a_template_drops_its_pairings_and_keeps_no_bridge(self):
        self.host = "tmpl"
        home = {"REINS_HOME": str(self.home("tmpl"))}
        self.reins({}, "link", "connect", "--dir", str(self.shared), "--name", "tmpl")  # an ordinary pairing first
        pairing = next(line for line in self.reins({}, "link", "connect", "--dir", str(self.shared))[1].splitlines()
                       if "--code" in line).split("--code ")[1].strip()
        self.assertEqual(self.reins(home, "link", "connect", "--dir", str(self.shared), "--code", pairing)[0], 0)
        self.assertEqual(len(link.peers(self.queue_of("tmpl"))), 1)
        _, out, _ = self.template()
        self.assertIn("Unpaired", out)
        self.assertEqual(link.peers(self.queue_of("tmpl")), [])
        link.save_bridge(self.queue_of("tmpl"), {"schema": link.BRIDGE_SCHEMA, "name": "sec", "kind": "telegram"})
        code, _, err = self.reins(home, "link", "connect", "--dir", str(self.shared), "--code", self.code, "--on-start")
        self.assertEqual(code, 2)
        self.assertIn("reins bridge remove sec", err)
        self.host = "hub"
        code, _, err = self.reins(home, "link", "connect", "--dir", str(self.shared), "--standing")
        self.assertEqual(code, 2)
        self.assertIn("joins with a join code itself", err)
