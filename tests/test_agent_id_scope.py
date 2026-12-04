from filters import is_agent_id_scope


def test_agent_id_and_whitelist_gates_in_scope():
    assert is_agent_id_scope({"mint_terms": {"gate": "agent_id"}})
    assert is_agent_id_scope({"mint_terms": {"gate": "whitelist"}})


def test_launchpad_label_in_scope_even_without_gate():
    assert is_agent_id_scope({"launchpad": "four.meme"})


def test_open_unknown_and_missing_out_of_scope():
    assert not is_agent_id_scope({"mint_terms": {"gate": "open"}})
    assert not is_agent_id_scope({"mint_terms": {"gate": "unknown"}})
    assert not is_agent_id_scope({"mint_terms": {"gate": None}})
    assert not is_agent_id_scope({})
    assert not is_agent_id_scope(None)
