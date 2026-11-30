"""scripts/launchpad_backfill.py matches feed records to real creation logs (fixture); it writes nothing."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import launchpad_backfill as B  # noqa: E402
from chain import launchpads as L  # noqa: E402

FIX = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "launchpad_creations.json")))
CREATIONS = L.creations_from_logs(FIX["four_meme"] + FIX["flap"])


def test_labels_unlabelled_records_found_in_the_creation_events():
    fm = next(c for c in CREATIONS if c["launchpad"] == "four.meme")["token"]
    fl = next(c for c in CREATIONS if c["launchpad"] == "flap")["token"]
    records = [
        {"contract": fm.upper().replace("0X", "0x")}, {"contract": fl},
        {"contract": "0x" + "ab" * 20},                       # not in the scan: unmatched, not "non-launchpad"
        {"contract": fm, "launchpad": "flap"},                # existing label is never changed
    ]
    plan = B.build_plan(records, CREATIONS)
    assert plan["labels"] == {fm: "four.meme", fl: "flap"}
    assert plan["counts"] == {"labelled": 2, "already": 1, "unmatched": 1}
