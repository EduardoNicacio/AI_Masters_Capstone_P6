"""Working memory and case-file tests (no model calls)."""
from __future__ import annotations

from agent.memory import WorkingMemory, compress_observation


def make_payload(i: int) -> str:
    return f'{{"records": [{{"log_id": "L-{i}", "message": "line {i} " + "x" * 300}}]}}'


def test_last_n_observations_kept_full_and_older_compressed():
    mem = WorkingMemory(last_n=3)
    compressed_total = []
    for i in range(1, 8):
        compressed_total += mem.add(f"OBS-{i}", "search_logs", make_payload(i), f"rendered {i} " + "y" * 200, step=i)
    assert mem.full_count() == 3
    assert [o.obs_id for o in mem.observations if not o.compressed] == ["OBS-5", "OBS-6", "OBS-7"]
    assert [o.obs_id for o in mem.observations if o.compressed] == ["OBS-1", "OBS-2", "OBS-3", "OBS-4"]
    # every observation is compressed exactly once
    assert sorted(c.obs_id for c in compressed_total) == ["OBS-1", "OBS-2", "OBS-3", "OBS-4"]
    assert len(mem.evictions) == 4
    for ev in mem.evictions:
        assert ev["chars_after"] < ev["chars_before"]
        assert ev["obs_id"] in mem.known_ids()


def test_compressed_text_is_shorter_and_keeps_id_and_head_tail():
    original = make_payload(1) * 6
    comp = compress_observation(original)
    assert len(comp) < len(original)
    assert "chars omitted by memory compression" in comp
    assert comp.startswith(" ".join(original.split())[:50])
    mem = WorkingMemory(last_n=1)
    mem.add("OBS-1", "search_logs", original, "R" * 5000, step=1)
    mem.add("OBS-2", "search_logs", original, "R" * 5000, step=2)
    shown = mem.by_id["OBS-1"].rendered_compressed
    assert shown.startswith("[older observation compressed by memory] OBS-1 (search_logs):")
    assert "chars omitted by memory compression" in shown


def test_short_observation_is_not_distorted():
    assert compress_observation("tiny payload") == "tiny payload"


def test_case_file_tracks_hypotheses_and_decisions():
    mem = WorkingMemory(last_n=2)
    mem.case_file.set_hypotheses([{"id": "H1", "text": "deploy"}, {"id": "H2", "text": "pool"}])
    assert mem.case_file.hypothesis_ids() == ["H1", "H2"]
    mem.case_file.record_decision(3, "proposal_approved", "rollback_deploy(d-1043)", ["OBS-1", "OBS-2"])
    mem.case_file.record_decision(4, "proposal_approved", "again", ["OBS-2", "OBS-3"])
    assert mem.case_file.evidence_cited == ["OBS-1", "OBS-2", "OBS-3"]
    assert len(mem.case_file.decisions) == 2
    d = mem.case_file.to_dict()
    assert d["evidence_cited"] == ["OBS-1", "OBS-2", "OBS-3"]


def test_no_long_term_memory_between_instances():
    a = WorkingMemory(last_n=2)
    a.add("OBS-1", "get_alert", "{}", "rendered", step=1)
    b = WorkingMemory(last_n=2)
    assert b.observations == [] and b.known_ids() == set()
