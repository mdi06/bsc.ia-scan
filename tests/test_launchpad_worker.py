"""worker.stamp_launchpad / label_history_from_creations and the API/compact handling of the `launchpad` field."""
import json
import os

import compact
import worker
from chain import launchpads as L

FIX = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "launchpad_creations.json")))


def test_stamp_uses_the_index_and_never_overwrites(monkeypatch):
    idx = L.LaunchpadIndex()
    idx.add_logs(FIX["four_meme"] + FIX["flap"])
    monkeypatch.setattr(worker, "LAUNCHPAD_INDEX", idx)
    tok = L.decode_creation(FIX["flap"][0])["token"]
    e = {"contract": tok.upper().replace("0X", "0x")}
    worker.stamp_launchpad(e)
    assert e["launchpad"] == "flap"
    e2 = {"contract": tok, "launchpad": "four.meme"}
    worker.stamp_launchpad(e2)
    assert e2["launchpad"] == "four.meme"
    e3 = {"contract": "0x" + "cd" * 20}
    worker.stamp_launchpad(e3)
    assert "launchpad" not in e3


def test_label_history_from_creations(monkeypatch):
    fm = L.decode_creation(FIX["four_meme"][0])
    hist = [{"contract": fm["token"]}, {"contract": "0x" + "ee" * 20}, {"contract": fm["token"], "launchpad": "flap"}]
    saved = []
    monkeypatch.setattr(worker, "get_shared_history", lambda force_refresh=False: hist)
    monkeypatch.setattr(worker.monitor, "save_history", lambda h, delta=None: saved.append(delta))
    assert worker.label_history_from_creations([fm]) == 1
    assert hist[0]["launchpad"] == "four.meme" and "launchpad" not in hist[1] and hist[2]["launchpad"] == "flap"
    assert len(saved) == 1


def test_launchpad_stays_a_hot_field_in_compact_records():
    assert "launchpad" not in compact.COLD_FIELDS
    rec = compact.compact_record({"contract": "0x1", "launchpad": "flap", "signals": ["x"]})
    assert rec.hot()["launchpad"] == "flap" and rec.full()["launchpad"] == "flap"
