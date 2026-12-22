"""Talkgroup and radio ID lists: CSV formats, storage, record rules and annotations.
Run from server/:  python3 -m unittest test_talkgroups"""
import os
import shutil
import tempfile
import unittest

import talkgroups

DSD_FME = """DEC,Mode(A- Allow; B - Block; DE - Digital Enc),Name of Group,Tag (do not delete this line or won't import properly)
100,B,Example Name,Tag
1449,A,Fire Dispatch,Fire
22033,DE,Law Dispatch,Law
"""
TRUNK_RECORDER = """Decimal,Mode,Description,Alpha Tag,Hex,Category,Tag,Priority
101,D,Police Dispatch North,PD North,65,Police,Law Dispatch,1
102,De,Police Tac,PD Tac,66,Police,Law Tac,-1
103,T,,EMS,67,EMS,EMS Dispatch,
"""
RADIOREFERENCE = """Decimal,Hex,Alpha Tag,Mode,Description,Tag,Category
2001,7d1,FD Disp,D,Fire Department Dispatch,Fire Dispatch,Fire
"""
UNIT_TAGS = "2501234,Engine 5\n77,Dispatcher\n"


class CsvTests(unittest.TestCase):
    def test_dsd_fme_group_csv(self):
        items = {i["id"]: i for i in talkgroups.parse_csv("talkgroups", DSD_FME)}
        self.assertEqual(set(items), {100, 1449, 22033})
        self.assertFalse(items[100]["record"])                  # B = block
        self.assertTrue(items[1449]["record"] and items[22033]["record"])
        self.assertEqual((items[1449]["name"], items[1449]["tag"], items[22033]["mode"]), ("Fire Dispatch", "Fire", "DE"))

    def test_trunk_recorder_and_radioreference(self):
        tr = {i["id"]: i for i in talkgroups.parse_csv("talkgroups", TRUNK_RECORDER)}
        self.assertEqual((tr[101]["name"], tr[101]["description"], tr[101]["category"], tr[101]["priority"]),
                         ("PD North", "Police Dispatch North", "Police", 1))
        self.assertFalse(tr[102]["record"])                     # priority -1 = never record
        self.assertEqual((tr[103]["name"], tr[103]["priority"]), ("EMS", None))
        rr = talkgroups.parse_csv("talkgroups", "\ufeff" + RADIOREFERENCE)[0]
        self.assertEqual((rr["id"], rr["name"], rr["tag"], rr["category"]), (2001, "FD Disp", "Fire Dispatch", "Fire"))

    def test_unit_tags_without_header(self):
        items = talkgroups.parse_csv("radio_ids", UNIT_TAGS)
        self.assertEqual([(i["id"], i["name"]) for i in items], [(2501234, "Engine 5"), (77, "Dispatcher")])

    def test_errors_and_empty(self):
        self.assertEqual(talkgroups.parse_csv("talkgroups", "\n\n"), [])
        with self.assertRaises(talkgroups.ListError):
            talkgroups.parse_csv("talkgroups", "Name,Tag\nFire,F\n")

    def test_export_round_trip(self):
        items = talkgroups.parse_csv("talkgroups", TRUNK_RECORDER)
        text = talkgroups.to_csv("talkgroups", items)
        self.assertTrue(text.startswith("Decimal,Mode,Description,Alpha Tag,Hex,Category,Tag,Priority\n"))
        self.assertIn("102,De,Police Tac,PD Tac,66,Police,Law Tac,-1", text)
        again = {i["id"]: i for i in talkgroups.parse_csv("talkgroups", text)}
        self.assertFalse(again[102]["record"])
        self.assertEqual(again[101]["name"], "PD North")
        self.assertEqual(talkgroups.to_csv("radio_ids", talkgroups.parse_csv("radio_ids", UNIT_TAGS)), UNIT_TAGS)


class ListsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "talkgroups.json")

    def test_change_persists_and_other_instances_see_it(self):
        a, b = talkgroups.Lists(self.path), talkgroups.Lists(self.path)
        self.assertEqual(a.items("talkgroups"), [])
        a.change("talkgroups", upsert=talkgroups.parse_csv("talkgroups", DSD_FME))
        self.assertEqual(len(b.items("talkgroups")), 3)
        a.change("talkgroups", upsert=[{"id": "1449", "name": "Fire 1", "record": False}], delete=["100"])
        self.assertEqual({i["id"] for i in b.items("talkgroups")}, {1449, 22033})
        self.assertEqual(b.get("talkgroups", 1449)["name"], "Fire 1")
        self.assertEqual(a.change("talkgroups", upsert=[{"id": 5}], replace=True), 1)
        with self.assertRaises(talkgroups.ListError):
            a.change("talkgroups", upsert=[{"id": " "}])

    def test_saves_in_one_mtime_tick_are_seen(self):
        # Coarse filesystem clocks (seen on a Raspberry Pi) give two quick saves the same mtime.
        a, b = talkgroups.Lists(self.path), talkgroups.Lists(self.path)
        a.change("talkgroups", upsert=[{"id": 100, "name": "A"}])
        os.utime(self.path, ns=(1_000_000_000, 1_000_000_000))
        self.assertEqual(b.get("talkgroups", 100)["name"], "A")
        a.change("talkgroups", upsert=[{"id": 100, "name": "B"}])           # same size, same mtime after utime
        os.utime(self.path, ns=(1_000_000_000, 1_000_000_000))
        self.assertEqual(b.get("talkgroups", 100)["name"], "B")

    def test_record_rules(self):
        l = talkgroups.Lists(self.path)
        l.change("talkgroups", upsert=talkgroups.parse_csv("talkgroups", DSD_FME))
        self.assertFalse(l.records(100))
        self.assertTrue(l.records(1449))
        self.assertTrue(l.records(999))
        self.assertFalse(l.records(999, record_unknown=False))
        self.assertTrue(l.records(None))

    def test_annotate(self):
        l = talkgroups.Lists(self.path)
        l.change("talkgroups", upsert=talkgroups.parse_csv("talkgroups", DSD_FME))
        l.change("radio_ids", upsert=talkgroups.parse_csv("radio_ids", UNIT_TAGS))
        c = l.annotate({"talkgroup": 1449, "source": 2501234})
        self.assertEqual((c["talkgroup_alias"], c["talkgroup_tag"], c["source_alias"]), ("Fire Dispatch", "Fire", "Engine 5"))
        self.assertNotIn("talkgroup_alias", l.annotate({"talkgroup": 1, "source": 2}))
        self.assertIsNone(l.annotate(None))

    def test_damaged_file_keeps_last_copy(self):
        l = talkgroups.Lists(self.path)
        l.change("radio_ids", upsert=[{"id": 1, "name": "x"}])
        with open(self.path, "w") as f:
            f.write("{broken")
        os.utime(self.path, (1, 1))
        self.assertEqual(len(l.items("radio_ids")), 1)


if __name__ == "__main__":
    unittest.main()
