import hashlib
import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "build_catalog_jsonld.py"
NCBI = "https://ftp.ncbi.nlm.nih.gov/biosample/biosample_set.xml.gz"
# schema.org properties the catalog uses through @vocab
SCHEMA_KEYS = {"identifier", "name", "description", "creativeWorkStatus", "datePublished",
               "license", "creator", "isBasedOn", "variableMeasured", "url", "contentUrl",
               "contentSize", "encodingFormat", "sha256", "distribution", "hasPart", "isPartOf",
               "dataset", "publisher", "dateModified", "includedInDataCatalog", "propertyID"}


def run(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT)] + [str(a) for a in args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
    )


def put(root, path, data):
    p = root / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return p


def crate(root, rid, files, extra_graph=(), root_extra=None, skip=()):
    """Write the files of one release and an RO-Crate naming them (except those in skip)."""
    graph = [{"@id": "ro-crate-metadata.json", "@type": "CreativeWork",
              "about": {"@id": "./"}}]
    top = {"@id": "./", "@type": "Dataset", "name": rid, "description": "release " + rid,
           "author": [{"@id": "#alice"}]}
    top.update(root_extra or {})
    graph.append(top)
    graph.append({"@id": "#alice", "@type": "Person", "name": "Alice"})
    for path, data in files.items():
        p = put(root, "releases/%s/%s" % (rid, path), data)
        if path in skip:
            continue
        raw = p.read_bytes()
        graph.append({"@id": path, "@type": "File", "name": path.rsplit("/", 1)[-1],
                      "contentSize": str(len(raw)),
                      "sha256": hashlib.sha256(raw).hexdigest()})
    graph.extend(extra_graph)
    put(root, "releases/%s/ro-crate-metadata.json" % rid,
        json.dumps({"@context": "https://w3id.org/ro/crate/1.1/context", "@graph": graph}))


def bucket(tmp_path, insdc_skip=()):
    root = tmp_path / "bucket"
    config = {"fields": {
        "cell_line": {"ontology_file": "ontology/cello.owl", "prompt_description": "A cell line."},
        "tissue": {"ontology_file": "ontology/uberon.owl", "prompt_description": "A tissue."}}}
    runs = ("run_name\tdataset\tmodel\tresult_file\n"
            "r1\tchip_human\tllm:1b\tselect_r1.json\n"
            "r2\tchip_human\tllm:1b\tselect_r2.json\n"
            "r3\trnaseq_mouse\tllm:1b\tselect_r3.json\n")
    crate_files = {
        "README.md": "# crate\n",
        "results/select_r1.json": "{}", "results/select_r2.json": "{}",
        "results/select_r3.json": "{}",
        "inputs/chip_human/a.jsonl": "{}\n", "inputs/rnaseq_mouse/b.jsonl": "{}\n",
        "ontology/cello.owl": "<rdf/>", "ontology/uberon.owl": "<rdf/>",
        "config/select-config-hg38.json": json.dumps(config),
        "logs/r1/worker.log": "ok\n",
        "provenance/run_index.tsv": runs, "provenance/checksums.sha256": "x\n",
    }
    folders = [{"@id": "inputs/chip_human/", "@type": "Dataset", "name": "ChIP (human)"},
               {"@id": "results/", "@type": "Dataset", "name": "results",
                "description": "One result file per run."}]
    crate(root, "2026-01_m", crate_files, folders)
    crate(root, "2026-02_m", crate_files, folders)
    rdf = {"README.md": "# rdf\n", "provenance/bsllmner.manifest.json": '{"total_records": 7}',
           "provenance/triples.tsv": "source\ttriples\nbsllmner\t40\n"}
    for fmt in ("nt", "ttl", "jsonld"):
        rdf["bsllmner/%s/chunk_0000.%s.gz" % (fmt, fmt)] = b"\x1f\x8b" + fmt.encode()
    crate(root, "2026-02_m_rdf", rdf, root_extra={
        "isBasedOn": [{"@id": "file://placeholder"}]})
    insdc = {"README.md": "# insdc\n",
             "schema/biosample/shape.shex": "shape",
             "provenance/biosample.manifest.json": '{"total_records": 5}',
             "provenance/triples.tsv": "source\ttriples\nbiosample\t30\n",
             "provenance/checksums.sha256": "y\n"}
    for fmt in ("nt", "ttl", "jsonld"):
        for i in range(3):
            insdc["biosample/%s/chunk_%04d.%s.gz" % (fmt, i, fmt)] = b"\x1f\x8b" + bytes([i])
    crate(root, "2026-03_insdc-rdf", insdc,
          extra_graph=[{"@id": NCBI, "@type": "File", "name": "biosample_set.xml.gz",
                        "contentSize": "123", "dateModified": "2026-03-01T00:00:00Z"}],
          root_extra={"isBasedOn": [{"@id": NCBI}]}, skip=insdc_skip)
    put(root, "releases/2026-02_m.tar.gz", b"tarball")
    index = {"name": "Test", "license_url": "https://creativecommons.org/licenses/by/4.0/",
             "releases": [
                 {"release_id": "2026-01_m", "prefix": "releases/2026-01_m/", "tarball": None,
                  "date_published": "2026-01-10", "run_count": 3,
                  "superseded_by": "2026-02_m", "superseded_note": "duplicates"},
                 {"release_id": "2026-02_m", "prefix": "releases/2026-02_m/",
                  "tarball": "releases/2026-02_m.tar.gz", "tarball_bytes": 7,
                  "date_published": "2026-02-10", "run_count": 3},
                 {"release_id": "2026-02_m_rdf", "kind": "rdf",
                  "prefix": "releases/2026-02_m_rdf/", "tarball": None,
                  "date_published": "2026-02-20", "triple_count": 40,
                  "derived_from": ["2026-02_m"]},
                 {"release_id": "2026-03_insdc-rdf", "kind": "rdf",
                  "prefix": "releases/2026-03_insdc-rdf/", "tarball": None,
                  "date_published": "2026-03-05", "triple_count": 30, "derived_from": [NCBI]},
             ]}
    put(root, "index.json", json.dumps(index))
    return root


def build(tmp_path, root):
    out = tmp_path / "out"
    r = run(out, "--base-url", root.as_uri(), "--modified", "2026-04-01")
    return r, out


def load(out, name):
    return json.loads((out / name).read_text(encoding="utf-8"))


def keys(o, acc):
    if isinstance(o, dict):
        for k, v in o.items():
            if k != "@context":
                acc.add(k)
                keys(v, acc)
    elif isinstance(o, list):
        for v in o:
            keys(v, acc)
    return acc


def test_entry_point_summarizes_every_release(tmp_path):
    r, out = build(tmp_path, bucket(tmp_path))
    assert r.returncode == 0, r.stderr
    cat = load(out, "catalog.jsonld")
    assert cat["@type"] == "DataCatalog" and cat["dateModified"] == "2026-04-01"
    by = {d["identifier"]: d for d in cat["dataset"]}
    assert [d["identifier"] for d in cat["dataset"]] == [
        "2026-03_insdc-rdf", "2026-02_m_rdf", "2026-02_m", "2026-01_m"]
    assert by["2026-03_insdc-rdf"]["releaseKind"] == "insdc-rdf"
    assert by["2026-02_m_rdf"]["releaseKind"] == "annotation-rdf"
    assert by["2026-02_m"]["releaseKind"] == "annotation-crate"
    assert {k for k, d in by.items() if d["isLatest"]} == {
        "2026-03_insdc-rdf", "2026-02_m_rdf", "2026-02_m"}
    old = by["2026-01_m"]
    assert old["creativeWorkStatus"] == "Superseded"
    assert old["supersededBy"].endswith("/releases/2026-02_m/")
    assert old["supersededNote"] == "duplicates"
    assert by["2026-03_insdc-rdf"]["dataSource"] == ["biosample"]
    assert by["2026-03_insdc-rdf"]["isBasedOn"] == [
        {"@id": NCBI, "dateModified": "2026-03-01T00:00:00Z"}]
    assert by["2026-02_m"]["subset"] == ["chip_human", "rnaseq_mouse"]
    assert by["2026-02_m"]["variableMeasured"] == ["cell_line", "tissue"]
    assert by["2026-02_m"]["distribution"][0]["contentSize"] == 7
    assert by["2026-02_m"]["partList"].endswith("/catalog/2026-02_m.jsonld")
    assert by["2026-02_m"]["fileList"].endswith("/catalog/2026-02_m.files.jsonld")
    assert "hasPart" not in by["2026-02_m"]


def test_rdf_parts_have_counts_and_url_glob(tmp_path):
    r, out = build(tmp_path, bucket(tmp_path))
    assert r.returncode == 0, r.stderr
    rel = load(out, "catalog/2026-03_insdc-rdf.jsonld")
    data = {p["format"]: p for p in rel["hasPart"] if p["role"] == "data"}
    schema = [p for p in rel["hasPart"] if p["role"] == "schema"]
    nt = data["nt"]
    assert nt["name"] == "biosample, N-Triples"
    assert (nt["fileCount"], nt["recordCount"], nt["tripleCount"]) == (3, 5, 30)
    assert nt["encodingFormat"] == "application/n-triples" and nt["compression"] == "gzip"
    assert nt["urlGlob"].endswith("/releases/2026-03_insdc-rdf/biosample/nt/chunk_[0000-0002].nt.gz")
    assert nt["s3Uri"] == "s3://biosampleplus/releases/2026-03_insdc-rdf/biosample/nt/"
    assert len(schema) == 1 and schema[0]["source"] == "biosample"
    assert sorted(data) == ["jsonld", "nt", "ttl"]
    assert [p["role"] for p in rel["hasPart"]][:3] == ["data", "data", "data"]
    assert rel["includedInDataCatalog"]["@id"].endswith("/catalog.jsonld")


def test_crate_parts_have_subsets_organisms_and_fields(tmp_path):
    r, out = build(tmp_path, bucket(tmp_path))
    assert r.returncode == 0, r.stderr
    rel = load(out, "catalog/2026-02_m.jsonld")
    parts = {(p["role"], p.get("subset")): p for p in rel["hasPart"]}
    res = parts[("result", "chip_human")]
    assert (res["fileCount"], res["runCount"]) == (2, 2)
    assert res["organism"]["name"] == "Homo sapiens"
    assert res["description"] == "One result file per run."
    assert parts[("result", "rnaseq_mouse")]["organism"]["name"] == "Mus musculus"
    assert parts[("input", "chip_human")]["name"] == "Inputs, ChIP (human)"
    assert rel["model"] == "llm:1b"
    cell = rel["variableMeasured"][0]
    assert cell["propertyID"] == "cell_line" and cell["description"] == "A cell line."
    assert cell["ontologyFile"] == [rel["url"] + "ontology/cello.owl"]
    annot = load(out, "catalog/2026-02_m_rdf.jsonld")
    assert annot["model"] == "llm:1b" and annot["variableMeasured"] == rel["variableMeasured"]


def test_file_list_has_one_file_per_line_with_checksums(tmp_path):
    r, out = build(tmp_path, bucket(tmp_path))
    assert r.returncode == 0, r.stderr
    text = (out / "catalog/2026-03_insdc-rdf.files.jsonld").read_text(encoding="utf-8")
    doc = json.loads(text)
    files = doc["distribution"]
    assert len(files) == doc["fileCount"] == 15  # 9 chunks, 5 others, ro-crate-metadata.json
    lines = [l for l in text.splitlines() if l.startswith('  {"@id"')]
    assert len(lines) == len(files)
    part_ids = {p["@id"] for p in load(out, "catalog/2026-03_insdc-rdf.jsonld")["hasPart"]}
    for f in files:
        assert f["contentUrl"] == f["@id"] and isinstance(f["contentSize"], int)
        assert f["isPartOf"] in part_ids or f["isPartOf"] == doc["url"]
        if f["path"] != "ro-crate-metadata.json":
            assert len(f["sha256"]) == 64
    chunk = [f for f in files if f["path"] == "biosample/ttl/chunk_0001.ttl.gz"][0]
    assert (chunk["role"], chunk["source"], chunk["chunk"], chunk["format"]) == (
        "data", "biosample", 1, "ttl")


def test_every_key_is_schema_org_or_a_defined_term(tmp_path):
    r, out = build(tmp_path, bucket(tmp_path))
    assert r.returncode == 0, r.stderr
    defined = {t["rdfs:label"] for t in load(out, "catalog/terms.jsonld")["@graph"][1:]}
    for f in [out / "catalog.jsonld"] + sorted((out / "catalog").glob("2026-*.jsonld")):
        doc = json.loads(f.read_text(encoding="utf-8"))
        ctx = doc["@context"]
        assert ctx["@vocab"] == "http://schema.org/"
        unknown = {k for k in keys(doc, set()) if not k.startswith("@")} - SCHEMA_KEYS - set(ctx)
        assert not unknown, (f.name, unknown)
        assert {k for k in ctx if not k.startswith("@")} - {"bsp", "url", "contentUrl",
                                                              "license", "isPartOf"} <= defined


def test_size_mismatch_fails_and_writes_nothing(tmp_path):
    root = bucket(tmp_path)
    put(root, "releases/2026-03_insdc-rdf/README.md", "# changed after packaging\n")
    r, out = build(tmp_path, root)
    assert r.returncode == 1
    assert "README.md is" in r.stderr and "nothing written" in r.stderr
    assert not (out / "catalog.jsonld").exists()


def test_file_missing_from_bucket_fails(tmp_path):
    root = bucket(tmp_path)
    (root / "releases/2026-02_m/results/select_r3.json").unlink()
    r, _ = build(tmp_path, root)
    assert r.returncode == 1 and "select_r3.json is not in the bucket" in r.stderr


def test_file_not_in_crate_is_listed_without_sha256(tmp_path):
    root = bucket(tmp_path, insdc_skip=("provenance/checksums.sha256",))
    r, out = build(tmp_path, root)
    assert r.returncode == 0, r.stderr
    assert "provenance/checksums.sha256 is in the bucket but not in the RO-Crate" in r.stderr
    files = load(out, "catalog/2026-03_insdc-rdf.files.jsonld")["distribution"]
    f = [f for f in files if f["path"] == "provenance/checksums.sha256"][0]
    assert "sha256" not in f and f["contentSize"] == 2 and f["role"] == "provenance"
