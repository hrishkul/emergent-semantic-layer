import json

import pytest

from esl.kpi import parse_kpi_registry
from esl.ontology import OntologyV2, owner, parse_ontology
from esl.schema import SchemaError, canonical_json
from tests.test_compile import ONTOLOGY, ONTOLOGY_V2, REGISTRY, REGISTRY_V2


def _bytes(doc: dict) -> bytes:
    return json.dumps(doc).encode()


def test_version_1_documents_keep_their_approved_bytes() -> None:
    for parse, doc in ((parse_ontology, ONTOLOGY), (parse_kpi_registry, REGISTRY)):
        parsed = json.loads(canonical_json(parse(_bytes(doc))))
        assert parsed == doc  # no vertical, slices, or additivity added to version 1


def test_version_2_names_an_owner_for_every_node() -> None:
    ontology = parse_ontology(_bytes(ONTOLOGY_V2))
    assert isinstance(ontology, OntologyV2)
    assert owner(ontology, "customer") == "shared"
    assert owner(ontology, "purchase_order") == "procurement"
    assert owner(parse_ontology(_bytes(ONTOLOGY)), "quote") == "sales"
    verticals = {node.vertical for node in ontology.nodes}
    assert verticals == {"shared", "sales", "finance", "inventory", "procurement", "production"}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda o: o["nodes"][0].update(vertical="finance"), "shared foundation"),
        (lambda o: o.update(slices=["finance"]), "sales stays a slice"),
        (lambda o: o.update(slices=["sales", "sales"]), "once each"),
        (lambda o: o["nodes"].__setitem__(-1, {**o["nodes"][-1], "vertical": "hr"}), "vertical"),
        (lambda o: o.update(slice="sales"), "slice"),
    ],
)
def test_version_2_ontology_rules(change, message) -> None:
    doc = json.loads(json.dumps(ONTOLOGY_V2))
    change(doc)
    with pytest.raises(SchemaError, match=message):
        parse_ontology(_bytes(doc))


def test_a_production_node_needs_production_in_the_slices() -> None:
    doc = json.loads(json.dumps(ONTOLOGY_V2))
    doc["slices"] = ["sales", "finance", "inventory", "procurement"]
    with pytest.raises(SchemaError, match="production_order is owned by production"):
        parse_ontology(_bytes(doc))


def test_version_2_kpis_carry_vertical_and_additivity() -> None:
    from esl.kpi import KpiV2, check_against_ontology

    registry = parse_kpi_registry(_bytes(REGISTRY_V2))
    check_against_ontology(registry, parse_ontology(_bytes(ONTOLOGY_V2)))
    snapshots = sorted(k.id for k in registry.kpis if k.additivity == "snapshot")
    assert snapshots == ["payables_outstanding", "receivables_outstanding", "stock_on_hand"]
    assert {k.vertical for k in registry.kpis if isinstance(k, KpiV2)} == {
        "sales",
        "finance",
        "inventory",
        "procurement",
        "production",
    }


def test_a_snapshot_must_be_a_sum() -> None:
    from esl.kpi import check_against_ontology

    doc = json.loads(json.dumps(REGISTRY_V2))
    stock = next(k for k in doc["kpis"] if k["id"] == "stock_on_hand")
    stock["aggregation"] = "count"
    with pytest.raises(SchemaError, match="only a sum of a balance"):
        check_against_ontology(parse_kpi_registry(_bytes(doc)), parse_ontology(_bytes(ONTOLOGY_V2)))


def test_the_api_stores_version_2(client) -> None:
    for kind, doc in (("ontology", ONTOLOGY_V2), ("kpi_registry", REGISTRY_V2)):
        created = client.post(
            "/artifacts",
            json={"kind": kind, "name": "erp-mtdd", "created_by": "rasika", "content_json": doc},
        )
        assert created.status_code == 201, created.text


def test_propose_picks_the_newest_approved_parent_and_summarizes() -> None:
    from esl.propose import newest_approved, summary_for

    artifacts = [
        {"id": "a", "kind": "ontology", "logical_name": "erp-mtdd", "version": 1},
        {"id": "b", "kind": "ontology", "logical_name": "erp-mtdd", "version": 3},
        {"id": "c", "kind": "kpi_registry", "logical_name": "erp-mtdd", "version": 9},
        {"id": "d", "kind": "ontology", "logical_name": "other", "version": 7},
    ]
    assert newest_approved(artifacts, "ontology", "erp-mtdd")["id"] == "b"
    assert newest_approved(artifacts, "cube_manifest", "erp-mtdd") is None
    text = summary_for("ontology", parse_ontology(_bytes(ONTOLOGY_V2)))
    assert text.startswith("Ontology schema version 2: 24 nodes, 49 edges, slices sales, finance")


def test_propose_sends_version_2_to_the_review_queue(client, monkeypatch, capsys) -> None:
    """The real command against the API, with urllib routed to the test client."""

    import io
    import urllib.request

    from esl import propose
    from esl.compile import ROOT

    def fake_urlopen(request, timeout=0):
        if isinstance(request, str):
            response = client.get(request.removeprefix("http://api"))
        else:
            response = client.request(
                request.get_method(),
                request.full_url.removeprefix("http://api"),
                content=request.data,
                headers=dict(request.header_items()),
            )
        assert response.status_code < 400, response.text
        body = io.BytesIO(response.content)
        body.__enter__ = lambda self=body: self
        body.__exit__ = lambda *a: None
        return body

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("ESL_API_URL", "http://api")
    path = ROOT / "specs" / "ontology_erp_mtdd_v2.json"
    assert propose.main(["ontology", str(path)]) == 0
    assert "ontology version 1: proposal" in capsys.readouterr().out
    pending = client.get("/proposals?status=pending").json()
    assert len(pending) == 1
    assert pending[0]["summary"].startswith("Ontology schema version 2")
