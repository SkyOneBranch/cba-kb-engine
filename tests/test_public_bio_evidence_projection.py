"""Public biographies must not expose internal evidence digests."""
from hashlib import sha256
import json

import pytest

from acceptance import test_req253_league_wide_identity_events_known_time_and_portal as qa
from cba_kb.club_sharding import load_sharded_file_map
from cba_kb.instance_refresh import refresh_instance_shards
from cba_kb.mcp_server import TieredKnowledgeMCPServer
from cba_kb.mcp_tools import KnowledgeDataset


def test_refresh_projects_bio_evidence_digests_before_public_export(tmp_path):
    source = qa._base(tmp_path / "source")
    out = tmp_path / "out"
    digests = [sha256(f"synthetic evidence {i}".encode()).hexdigest() for i in range(3)]
    bio_path = source / "person_bio_profiles.json"
    qa._json(bio_path, {"profiles": [{
        "person_uid": qa.PERSON,
        "canonical_name": qa.PERSON_NAME,
        "current_club_source": {"raw_sha256": digests[1], "kind": "registration"},
        "raw_sha256": digests[0],
        "other_sources": [{"evidence_sha256": digests[2]}],
    }]})
    original = bio_path.read_bytes()
    refresh_instance_shards(source, out, build_single_bundle=False)
    assert bio_path.read_bytes() == original
    files = load_sharded_file_map(out / "shards")
    bio, = json.loads(files[bio_path.name])["profiles"]
    assert bio["current_club_source"] == {"kind": "registration"}
    pages = list((out / "public_site").rglob("*.html"))
    assert pages
    card_paths = list((out / "cards" / "persons").rglob("*.md"))
    assert card_paths
    assert all(digest.encode() not in data for digest in digests
               for data in [files[bio_path.name], *(p.read_bytes() for p in pages + card_paths)])
    live = TieredKnowledgeMCPServer(KnowledgeDataset.from_sharded_dir(out / "shards"), acl=qa._acl())
    dossier = qa._call(live, "get_person_dossier", {"person_uid": qa.PERSON, "sections": ["bio"]})
    assert dossier["status"] == "FOUND"
    assert all(digest not in json.dumps(dossier) for digest in digests)


def test_refresh_rejects_an_evidence_digest_in_public_text(tmp_path):
    source = qa._base(tmp_path / "source")
    out = tmp_path / "out"
    refresh_instance_shards(source, out, build_single_bundle=False)
    receipt = (out / "refresh_receipt.json").read_bytes()
    digest = sha256(b"synthetic text injection").hexdigest()
    qa._json(source / "person_bio_profiles.json", {"profiles": [{
        "person_uid": qa.PERSON, "canonical_name": qa.PERSON_NAME,
        "public_note": f"Evidence: {digest}",
    }]})
    with pytest.raises(ValueError, match="PUBLIC_SITE_VISIBILITY_VIOLATION.*hex64_digest"):
        refresh_instance_shards(source, out, build_single_bundle=False)
    assert (out / "refresh_receipt.json").read_bytes() == receipt
