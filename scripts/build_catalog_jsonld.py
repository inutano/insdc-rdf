#!/usr/bin/env python3
"""Build the JSON-LD catalog of the downloadable data in the biosampleplus bucket.

Usage:
    build_catalog_jsonld.py OUT_DIR [--base-url URL] [--cache DIR] [--modified YYYY-MM-DD]
                            [--no-verify]

Reads the bucket over HTTPS: index.json, and for each release its
ro-crate-metadata.json and a few provenance and config files. Writes:

    OUT_DIR/catalog.jsonld                     entry point: one short summary per release
    OUT_DIR/catalog/<release-id>.jsonld        one release in full, with its parts (one per
                                               RDF source and format, or per crate subset
                                               and folder): counts, sizes, S3 folder and,
                                               for chunked RDF, a curl URL glob
    OUT_DIR/catalog/<release-id>.files.jsonld  every file of the release, one per line:
                                               URL, size, sha256, media type and facets
    OUT_DIR/catalog/terms.jsonld               definitions of the catalog's own terms

Unless --no-verify, every file is checked against the bucket listing. A file that the
RO-Crate names but the bucket lacks, or whose size differs, is an error. A file in the
bucket that the RO-Crate does not name is listed without a sha256 and reported.
Nothing is uploaded. A file:// base URL reads a local copy of the bucket (for tests).
"""
import argparse
import csv
import datetime
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

BASE_URL = "https://biosampleplus.s3.ap-northeast-1.amazonaws.com"
BUCKET = "biosampleplus"
SCHEMA = "http://schema.org/"
TERMS_PATH = "catalog/terms.jsonld"
S3_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"

# The catalog's own terms: (term, definition, value is an IRI).
TERMS = [
    ("releaseKind", "Kind of release: insdc-rdf (NCBI BioProject, BioSample and SRA metadata "
     "as RDF), annotation-rdf (the bsllmner-mk2 annotations of a crate as RDF) or "
     "annotation-crate (a bsllmner-mk2 RO-Crate: results, inputs, ontologies, configuration "
     "and logs).", False),
    ("isLatest", "True for the newest release of its releaseKind that is not superseded.", False),
    ("supersededBy", "The release that replaces this one.", True),
    ("supersededNote", "Why this release was superseded.", False),
    ("role", "What a part or file is for: data (RDF), result, input, ontology, schema, "
     "config, log, provenance, documentation or metadata.", False),
    ("source", "Source of the RDF in a part or file: bioproject, biosample, sra (SRA "
     "accessions), sra-experiment (SRA experiment metadata) or bsllmner (annotations).", False),
    ("subset", "Input subset of an annotation crate, such as chipatlas_hg38 or rnaseq_mouse.",
     False),
    ("dataSource", "RDF sources of a release (see source).", False),
    ("organism", "Organism of a subset, as an NCBI Taxonomy IRI with its name.", False),
    ("model", "Language model that produced the annotations.", False),
    ("format", "Short format name, from the file extension: nt, ttl, jsonld, json, jsonl, "
     "owl, tsv, yaml, md, tar, ...", False),
    ("compression", "Compression on top of encodingFormat (gzip), if any.", False),
    ("fileCount", "Number of files.", False),
    ("recordCount", "Number of source records converted: BioProjects, BioSamples, SRA "
     "accessions, SRA experiments, or annotation result entries.", False),
    ("tripleCount", "N-Triples lines of the source; every format holds the same graph. A few "
     "lines repeat, so a triplestore holds slightly fewer distinct triples.", False),
    ("runCount", "Number of bsllmner-mk2 runs.", False),
    ("chunk", "Chunk number of a chunked RDF file.", False),
    ("path", "Path of the file inside its release.", False),
    ("s3Uri", "S3 URI of the file or folder. The bucket is public: use the AWS CLI with "
     "--no-sign-request.", True),
    ("urlGlob", "Every file URL of a chunked part as one curl URL glob: "
     "curl -O '<urlGlob>' downloads them all.", False),
    ("partList", "JSON-LD file describing the release in full, with its parts.", True),
    ("fileList", "JSON-LD file listing every file of the release, one per line.", True),
    ("roCrate", "RO-Crate metadata of the release (ro-crate-metadata.json).", True),
    ("readme", "README of the release.", True),
    ("checksums", "sha256sum file of the release (sha256sum -c).", True),
    ("ontologyFile", "Ontology file the terms of an annotated field were resolved against.",
     True),
]

# Extension -> (short format, media type); the RO-Crate's encodingFormat wins when present.
EXT = {
    "nt": ("nt", "application/n-triples"), "ttl": ("ttl", "text/turtle"),
    "jsonld": ("jsonld", "application/ld+json"), "json": ("json", "application/json"),
    "jsonl": ("jsonl", "application/x-ndjson"), "owl": ("owl", "application/rdf+xml"),
    "tsv": ("tsv", "text/tab-separated-values"), "yaml": ("yaml", "application/yaml"),
    "yml": ("yaml", "application/yaml"), "md": ("md", "text/markdown"),
    "svg": ("svg", "image/svg+xml"), "shex": ("shex", "text/shex"),
    "py": ("py", "text/x-python"), "log": ("log", "text/plain"), "txt": ("txt", "text/plain"),
    "sha256": ("sha256", "text/plain"), "tar": ("tar", "application/x-tar"),
}
FORMAT_NAMES = {"nt": "N-Triples", "ttl": "Turtle", "jsonld": "JSON-LD"}
CHUNK = re.compile(r"^([a-z][a-z0-9-]*)/(nt|ttl|jsonld)/chunk_([0-9]+)\.(nt|ttl|jsonld)\.gz$")
TAXA = [  # subset-name token -> organism
    (("hg38", "human"), {"@id": "http://purl.obolibrary.org/obo/NCBITaxon_9606",
                         "name": "Homo sapiens"}),
    (("mm10", "mouse"), {"@id": "http://purl.obolibrary.org/obo/NCBITaxon_10090",
                         "name": "Mus musculus"}),
]
KIND_ORDER = ["insdc-rdf", "annotation-rdf", "annotation-crate"]
CRATE_FOLDERS = {"ontology": "ontology", "config": "config", "logs": "log",
                 "provenance": "provenance"}


def warn(msg):
    print("warning: " + msg, file=sys.stderr)


class Bucket:
    """Read-only access to the bucket over HTTPS (or a local copy via file://)."""

    def __init__(self, base, cache=None):
        self.base = base.rstrip("/")
        self.cache = cache

    def url(self, path):
        return self.base + "/" + path

    def get(self, path):
        cached = None
        # Release files are immutable, so they can be cached; index.json cannot.
        if self.cache and path.startswith("releases/"):
            cached = os.path.join(self.cache, path)
            if os.path.exists(cached):
                with open(cached, "rb") as f:
                    return f.read()
        try:
            with urllib.request.urlopen(self.url(path), timeout=300) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):  # S3 answers 403 for a missing key without ListBucket
                return None
            raise
        except urllib.error.URLError:
            if self.base.startswith("file://"):
                return None
            raise
        if cached:
            os.makedirs(os.path.dirname(cached), exist_ok=True)
            with open(cached, "wb") as f:
                f.write(data)
        return data

    def json(self, path):
        data = self.get(path)
        return None if data is None else json.loads(data.decode("utf-8"))

    def text(self, path):
        data = self.get(path)
        return None if data is None else data.decode("utf-8")

    def listing(self, prefix):
        """{key: size} of every object whose key starts with prefix."""
        if self.base.startswith("file://"):
            root = urllib.parse.unquote(self.base[len("file://"):])
            out = {}
            for d, _, names in os.walk(root):
                for n in names:
                    key = os.path.relpath(os.path.join(d, n), root).replace(os.sep, "/")
                    if key.startswith(prefix):
                        out[key] = os.path.getsize(os.path.join(d, n))
            return out
        out, token = {}, None
        while True:
            q = {"list-type": "2", "prefix": prefix}
            if token:
                q["continuation-token"] = token
            with urllib.request.urlopen(self.base + "/?" + urllib.parse.urlencode(q),
                                        timeout=300) as r:
                root = ET.fromstring(r.read())
            for c in root.iter(S3_NS + "Contents"):
                out[c.find(S3_NS + "Key").text] = int(c.find(S3_NS + "Size").text)
            if root.findtext(S3_NS + "IsTruncated") != "true":
                return out
            token = root.findtext(S3_NS + "NextContinuationToken")


def context(base):
    ctx = {"@vocab": SCHEMA, "bsp": base + "/" + TERMS_PATH + "#",
           "url": {"@type": "@id"}, "contentUrl": {"@type": "@id"},
           "license": {"@type": "@id"}, "isPartOf": {"@type": "@id"}}
    for term, _, iri in TERMS:
        ctx[term] = {"@id": "bsp:" + term, "@type": "@id"} if iri else "bsp:" + term
    return ctx


def types(entity):
    t = entity.get("@type", [])
    return t if isinstance(t, list) else [t]


def is_local(i):
    return not (i.startswith("#") or "://" in i)


def format_of(path, encoding=None):
    """(short format, media type, compression) of a file."""
    name = path.rsplit("/", 1)[-1]
    comp = None
    if name.endswith(".gz"):
        comp, name = "gzip", name[:-3]
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    fmt, media = EXT.get(ext, (ext or None, None))
    if isinstance(encoding, str):
        encoding = [encoding]
    for e in encoding or []:
        if e != "application/gzip":
            media = e
            break
    return fmt, media, comp


def organism_of(subset):
    for tokens, taxon in TAXA:
        if any(t in subset for t in tokens):
            return taxon
    return None


def one_or_list(values):
    values = sorted(set(v for v in values if v))
    return values[0] if len(values) == 1 else (values or None)


def kind_of(entry):
    if entry.get("kind") == "rdf":
        derived = entry.get("derived_from") or []
        return "insdc-rdf" if derived and all("://" in d for d in derived) else "annotation-rdf"
    return "annotation-crate"


def read_tsv(text):
    return list(csv.DictReader(io.StringIO(text), delimiter="\t")) if text else []


class Release:
    def __init__(self, bucket, entry):
        self.b, self.entry = bucket, entry
        self.id = entry["release_id"]
        self.kind = kind_of(entry)
        self.prefix = entry.get("prefix") or "releases/%s/" % self.id
        self.url = bucket.url(self.prefix)
        self.part_list_url = bucket.url("catalog/%s.jsonld" % self.id)
        self.file_list_url = bucket.url("catalog/%s.files.jsonld" % self.id)
        crate = bucket.json(self.prefix + "ro-crate-metadata.json")
        if crate is None:
            raise SystemExit("error: %sro-crate-metadata.json not found" % self.url)
        self.graph = {e["@id"]: e for e in crate["@graph"]}
        self.root = self.graph.get("./", {})
        self.files = {}   # path -> catalog file entry
        self.parts = {}   # part key -> part entry
        self.facets = {}  # release-level facets (model, organism, variableMeasured)

    # ------------------------------------------------------------ files

    def collect_files(self):
        for e in self.graph.values():
            if "File" in types(e) and is_local(e["@id"]):
                size = e.get("contentSize")
                self.add_file(e["@id"], int(size) if size not in (None, "") else None,
                              e.get("sha256"), e.get("encodingFormat"))
        self.add_file("ro-crate-metadata.json", None, None, "application/ld+json")

    def add_file(self, path, size, sha256, encoding):
        url = self.b.url(self.prefix + path)
        fmt, media, comp = format_of(path, encoding)
        f = {"@id": url, "@type": "DataDownload", "name": path.rsplit("/", 1)[-1],
             "path": path, "contentUrl": url}
        if size is not None:
            f["contentSize"] = size
        if sha256:
            f["sha256"] = sha256
        if media:
            f["encodingFormat"] = media
        if fmt:
            f["format"] = fmt
        if comp:
            f["compression"] = comp
        self.files[path] = f

    def verify(self):
        """Compare the files with the bucket listing; return the number of errors."""
        listed = self.b.listing(self.prefix)
        errors = 0
        for path, f in sorted(self.files.items()):
            key = self.prefix + path
            if key not in listed:
                print("error: %s: %s is not in the bucket" % (self.id, path), file=sys.stderr)
                errors += 1
            elif "contentSize" not in f:
                f["contentSize"] = listed[key]
            elif f["contentSize"] != listed[key]:
                print("error: %s: %s is %d bytes in the bucket, %d in the RO-Crate"
                      % (self.id, path, listed[key], f["contentSize"]), file=sys.stderr)
                errors += 1
        extra = sorted(k[len(self.prefix):] for k in listed if k[len(self.prefix):] not in self.files)
        for path in extra:
            warn("%s: %s is in the bucket but not in the RO-Crate; listed without sha256"
                 % (self.id, path))
            self.add_file(path, listed[self.prefix + path], None, None)
        tarball = self.entry.get("tarball")
        if tarball:
            size = self.b.listing(tarball).get(tarball)
            if size is None:
                print("error: %s: tarball %s is not in the bucket" % (self.id, tarball),
                      file=sys.stderr)
                errors += 1
            elif self.entry.get("tarball_bytes") not in (None, size):
                print("error: %s: tarball is %d bytes, index.json says %s"
                      % (self.id, size, self.entry.get("tarball_bytes")), file=sys.stderr)
                errors += 1
        return errors

    # ------------------------------------------------------------ parts

    def part(self, key, pid, name, role, **extra):
        if key not in self.parts:
            p = {"@id": pid, "@type": "Dataset", "name": name, "role": role}
            p.update(extra)
            self.parts[key] = p
        return self.parts[key]

    def folder(self, path):
        return {"s3Uri": "s3://%s/%s%s" % (BUCKET, self.prefix, path)}

    def dataset_name(self, path, fallback):
        return self.graph.get(path, {}).get("name") or fallback

    def classify_rdf(self):
        for path, f in self.files.items():
            m = CHUNK.match(path)
            if m:
                source, fmt = m.group(1), m.group(2)
                f.update(role="data", source=source, chunk=int(m.group(3)))
                name = "%s, %s" % (self.dataset_name(source + "/", source),
                                   FORMAT_NAMES.get(fmt, fmt))
                p = self.part(("data", source, fmt), self.url + "%s/%s/" % (source, fmt), name,
                              "data", source=source, **self.folder("%s/%s/" % (source, fmt)))
            elif path.startswith("schema/") and path.count("/") >= 2:
                source = path.split("/")[1]
                f.update(role="schema", source=source)
                d = "schema/%s/" % source
                p = self.part(("schema", source), self.url + d,
                              self.dataset_name(d, "Schema files, " + source), "schema",
                              source=source, **self.folder(d))
            elif path.startswith("provenance/"):
                f["role"] = "provenance"
                p = self.part(("provenance",), self.url + "provenance/",
                              self.dataset_name("provenance/", "Provenance"), "provenance",
                              **self.folder("provenance/"))
            else:
                f["role"] = "metadata" if path == "ro-crate-metadata.json" else "documentation"
                p = None
            f["isPartOf"] = p["@id"] if p else self.url
        triples = {r["source"]: int(r["triples"]) for r in
                   read_tsv(self.b.text(self.prefix + "provenance/triples.tsv"))}
        manifests = {}
        for key, p in self.parts.items():
            if key[0] != "data":
                continue
            source = key[1]
            if source not in manifests:
                manifests[source] = self.b.json(
                    self.prefix + "provenance/%s.manifest.json" % source)
            manifest = manifests[source]
            if manifest and "total_records" in manifest:
                p["recordCount"] = manifest["total_records"]
            else:
                warn("%s: no record count for %s" % (self.id, source))
            if source in triples:
                p["tripleCount"] = triples[source]
            else:
                warn("%s: no triple count for %s" % (self.id, source))

    def classify_crate(self):
        runs = read_tsv(self.b.text(self.prefix + "provenance/run_index.tsv"))
        if not runs:
            warn("%s: provenance/run_index.tsv missing or empty" % self.id)
        subset_of = {r["result_file"]: r["dataset"] for r in runs if r.get("result_file")}
        runs_in = {}
        for r in runs:
            runs_in[r.get("dataset")] = runs_in.get(r.get("dataset"), 0) + 1
        for path, f in self.files.items():
            top = path.split("/", 1)[0]
            p = None
            if top == "results" and "/" in path:
                subset = subset_of.get(path.rsplit("/", 1)[-1])
                if subset is None:
                    warn("%s: %s is not in run_index.tsv" % (self.id, path))
                    subset = "unknown"
                f.update(role="result", subset=subset)
                name = "Results, " + self.dataset_name("inputs/%s/" % subset, subset)
                p = self.part(("result", subset), self.url + "results/#" + subset, name,
                              "result", subset=subset, runCount=runs_in.get(subset, 0))
            elif top == "inputs" and path.count("/") >= 2:
                subset = path.split("/")[1]
                f.update(role="input", subset=subset)
                d = "inputs/%s/" % subset
                p = self.part(("input", subset), self.url + d,
                              "Inputs, " + self.dataset_name(d, subset), "input",
                              subset=subset, **self.folder(d))
            elif top in CRATE_FOLDERS and "/" in path:
                role = CRATE_FOLDERS[top]
                f["role"] = role
                d = top + "/"
                p = self.part((role,), self.url + d, self.dataset_name(d, top), role,
                              **self.folder(d))
            else:
                f["role"] = "metadata" if path == "ro-crate-metadata.json" else "documentation"
            f["isPartOf"] = p["@id"] if p else self.url
            if p and p.get("subset"):
                taxon = organism_of(p["subset"])
                if taxon:
                    p["organism"] = taxon
        for p in self.parts.values():
            folder = "results/" if p["role"] == "result" else p["@id"][len(self.url):]
            desc = self.graph.get(folder, {}).get("description")
            if desc:
                p["description"] = desc
        self.facets = self.crate_facets(runs)

    def crate_facets(self, runs):
        facets = {}
        model = one_or_list(r.get("model") for r in runs)
        if model:
            facets["model"] = model
        taxa = {}
        for p in self.parts.values():
            if p.get("organism"):
                taxa[p["organism"]["@id"]] = p["organism"]
        if taxa:
            facets["organism"] = [taxa[k] for k in sorted(taxa)]
        fields = {}
        for path in sorted(self.files):
            if not re.match(r"^config/select-config-[^/]*\.json$", path):
                continue
            config = self.b.json(self.prefix + path) or {}
            for name, spec in sorted((config.get("fields") or {}).items()):
                fld = fields.setdefault(name, {"@type": "PropertyValue", "propertyID": name,
                                               "ontologyFile": []})
                if spec.get("prompt_description") and "description" not in fld:
                    fld["description"] = spec["prompt_description"]
                onto = spec.get("ontology_file")
                if onto and self.b.url(self.prefix + onto) not in fld["ontologyFile"]:
                    fld["ontologyFile"].append(self.b.url(self.prefix + onto))
        if fields:
            facets["variableMeasured"] = [fields[k] for k in sorted(fields)]
        return facets

    def summarize_parts(self):
        members = {}
        for f in self.files.values():
            members.setdefault(f["isPartOf"], []).append(f)
        for p in self.parts.values():
            fs = members.get(p["@id"], [])
            p["fileCount"] = len(fs)
            p["contentSize"] = sum(f.get("contentSize", 0) for f in fs)
            for k in ("format", "encodingFormat", "compression"):
                v = one_or_list(f.get(k) for f in fs)
                if v and (k != "compression" or all(f.get(k) for f in fs)):
                    p[k] = v
            chunks = sorted(f["chunk"] for f in fs if "chunk" in f)
            if chunks and chunks == list(range(len(fs))):
                first = fs[0]["path"]
                m = CHUNK.match(first)
                width = len(m.group(3))
                glob = "chunk_[%s-%s]" % ("0" * width, str(len(fs) - 1).zfill(width))
                p["urlGlob"] = self.url + re.sub(r"chunk_[0-9]+", glob, first)
            elif chunks:
                warn("%s: chunks of %s are not numbered 0..n-1; no urlGlob"
                     % (self.id, p["@id"]))

    # ------------------------------------------------------------ output

    def creators(self):
        out = []
        for a in self.root.get("author") or []:
            person = self.graph.get(a.get("@id"), {})
            if not person.get("name"):
                continue
            c = {"@type": "Person", "name": person["name"]}
            if "://" in a["@id"]:
                c["@id"] = a["@id"]
            out.append(c)
        if not out:
            out = [{"@type": "Person", "name": n} for n in self.entry.get("authors") or []]
        return out

    def based_on(self, crate_ids):
        out = []
        for ref in self.root.get("isBasedOn") or []:
            e = self.graph.get(ref.get("@id"), {"@id": ref.get("@id")})
            b = {"@id": e["@id"]}
            for k in ("name", "contentSize", "dateModified"):
                if e.get(k):
                    b[k] = int(e[k]) if k == "contentSize" else e[k]
            out.append(b)
        if not out:
            for d in self.entry.get("derived_from") or []:
                out.append({"@id": self.b.url("releases/%s/" % d) if d in crate_ids else d})
        for b in out:
            for rid in crate_ids:
                if b["@id"] == self.b.url("releases/%s/" % rid):
                    b["identifier"] = rid
        return out

    def dataset(self, is_latest, crate_ids, superseded_url):
        e = self.entry
        d = {"@id": self.url, "@type": "Dataset", "identifier": self.id,
             "name": e.get("name") or self.root.get("name"),
             "description": e.get("description") or self.root.get("description"),
             "releaseKind": self.kind, "isLatest": is_latest,
             "creativeWorkStatus": "Superseded" if e.get("superseded_by") else "Published",
             "datePublished": e.get("date_published") or self.root.get("datePublished"),
             "license": e.get("license") or (self.root.get("license") or {}).get("@id"),
             "creator": self.creators()}
        if e.get("superseded_by"):
            d["supersededBy"] = superseded_url
            if e.get("superseded_note"):
                d["supersededNote"] = e["superseded_note"]
        based = self.based_on(crate_ids)
        if based:
            d["isBasedOn"] = based
        d.update(self.facets)
        d["url"] = self.url
        d["s3Uri"] = "s3://%s/%s" % (BUCKET, self.prefix)
        d["partList"] = self.part_list_url
        d["fileList"] = self.file_list_url
        d["roCrate"] = self.b.url(self.prefix + "ro-crate-metadata.json")
        if "README.md" in self.files:
            d["readme"] = self.b.url(self.prefix + "README.md")
        if "provenance/checksums.sha256" in self.files:
            d["checksums"] = self.b.url(self.prefix + "provenance/checksums.sha256")
        d["fileCount"] = len(self.files)
        d["contentSize"] = sum(f.get("contentSize", 0) for f in self.files.values())
        if e.get("triple_count") is not None:
            d["tripleCount"] = e["triple_count"]
        if e.get("run_count") is not None:
            d["runCount"] = e["run_count"]
        if self.kind != "annotation-crate":
            fmts = sorted(set(p["encodingFormat"] for p in self.parts.values()
                              if p["role"] == "data" and isinstance(p.get("encodingFormat"), str)))
            if fmts:
                d["encodingFormat"] = fmts
        if e.get("tarball"):
            url = self.b.url(e["tarball"])
            d["distribution"] = [{"@id": url, "@type": "DataDownload",
                                  "name": e["tarball"].rsplit("/", 1)[-1],
                                  "description": "The whole release as one archive.",
                                  "contentUrl": url, "contentSize": e.get("tarball_bytes"),
                                  "encodingFormat": "application/x-tar", "format": "tar",
                                  "compression": "gzip",
                                  "s3Uri": "s3://%s/%s" % (BUCKET, e["tarball"])}]
        d["hasPart"] = self.sorted_parts()
        return d

    def sorted_parts(self):
        order = {"data": 0, "result": 1, "input": 2, "ontology": 3, "schema": 4, "config": 5,
                 "provenance": 6, "log": 7}
        fmt_order = {"nt": 0, "ttl": 1, "jsonld": 2}
        return sorted(self.parts.values(), key=lambda p: (
            order.get(p["role"], 9), p.get("source") or p.get("subset") or "",
            fmt_order.get(p.get("format") if isinstance(p.get("format"), str) else "", 9),
            p["@id"]))

    def part_list(self, ctx, dataset):
        doc = {"@context": ctx}
        doc.update(dataset)
        doc["includedInDataCatalog"] = {"@id": self.b.url("catalog.jsonld")}
        return json.dumps(doc, indent=1, ensure_ascii=False) + "\n"

    def summary(self, dataset):
        """The short form of a release for the entry point."""
        keep = ["@id", "@type", "identifier", "name", "description", "releaseKind", "isLatest",
                "creativeWorkStatus", "supersededBy", "supersededNote", "datePublished",
                "license", "model", "organism"]
        d = {k: dataset[k] for k in keep if k in dataset}
        if dataset.get("isBasedOn"):
            d["isBasedOn"] = [{k: v for k, v in b.items() if k in ("@id", "identifier",
                                                                  "dateModified")}
                              for b in dataset["isBasedOn"]]
        if dataset.get("variableMeasured"):
            d["variableMeasured"] = [v["propertyID"] for v in dataset["variableMeasured"]]
        parts = dataset["hasPart"]
        sources = sorted(set(p["source"] for p in parts if p["role"] == "data"))
        subsets = sorted(set(p["subset"] for p in parts if p.get("subset")))
        if sources:
            d["dataSource"] = sources
        if subsets:
            d["subset"] = subsets
        for k in ("encodingFormat", "fileCount", "contentSize", "tripleCount", "runCount",
                  "url", "s3Uri", "partList", "fileList", "readme", "distribution"):
            if k in dataset:
                d[k] = dataset[k]
        return d

    def file_list(self, ctx, dataset):
        head = {"@context": ctx, "@id": self.url, "@type": "Dataset", "identifier": self.id,
                "name": dataset["name"], "releaseKind": self.kind,
                "description": "Every file of release %s, one per line, with its URL, size, "
                               "sha256 and facets. isPartOf names the part, described in %s."
                               % (self.id, self.part_list_url),
                "url": self.url, "partList": self.part_list_url, "fileCount": len(self.files)}
        files = sorted(self.files.values(), key=lambda f: (
            f["isPartOf"] != self.url, f["isPartOf"], f.get("chunk", -1), f["path"]))
        return dump_lines(head, "distribution", files)


def dump_lines(head, key, items):
    """JSON with head pretty-printed and items one per line (easy to grep)."""
    text = json.dumps(head, indent=1, ensure_ascii=False)
    body = ",\n".join("  " + json.dumps(i, ensure_ascii=False, separators=(",", ":"))
                      for i in items)
    return text[:-2] + ',\n "%s": [\n%s\n ]\n}\n' % (key, body)


def terms_doc(base):
    ns = base + "/" + TERMS_PATH + "#"
    graph = [{"@id": base + "/" + TERMS_PATH, "@type": "schema:DefinedTermSet",
              "schema:name": "BioSample Plus catalog terms",
              "schema:description": "Terms that catalog.jsonld and catalog/<release-id>.jsonld "
                                    "use besides schema.org."}]
    for term, definition, iri in TERMS:
        graph.append({"@id": ns + term, "@type": "rdf:Property", "rdfs:label": term,
                      "rdfs:comment": definition,
                      "schema:inDefinedTermSet": {"@id": base + "/" + TERMS_PATH}})
    return {"@context": {"rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
                         "rdfs": "http://www.w3.org/2000/01/rdf-schema#", "schema": SCHEMA},
            "@graph": graph}


def build(bucket, out_dir, modified, verify=True):
    index = bucket.json("index.json")
    if index is None:
        raise SystemExit("error: %s not found" % bucket.url("index.json"))
    releases = [Release(bucket, e) for e in index.get("releases", [])]
    errors = 0
    for r in releases:
        r.collect_files()
        if verify:
            errors += r.verify()
        if r.entry.get("file_count") not in (None, len(r.files)):
            warn("%s: %d files, index.json says %d" % (r.id, len(r.files), r.entry["file_count"]))
    if errors:
        raise SystemExit("error: %d file(s) do not match the bucket; nothing written" % errors)
    crates = {r.id: r for r in releases if r.kind == "annotation-crate"}
    for r in releases:
        if r.kind == "annotation-crate":
            r.classify_crate()
        else:
            r.classify_rdf()
        r.summarize_parts()
    for r in releases:  # annotation RDF inherits the facets of its crate
        if r.kind == "annotation-rdf":
            for d in r.entry.get("derived_from") or []:
                if d in crates:
                    r.facets = dict(crates[d].facets)
    latest = {}
    for r in releases:
        if not r.entry.get("superseded_by"):
            key = (r.entry.get("date_published") or "", r.id)
            if r.kind not in latest or key > latest[r.kind][0]:
                latest[r.kind] = (key, r.id)
    ctx = context(bucket.base)
    datasets = []
    os.makedirs(os.path.join(out_dir, "catalog"), exist_ok=True)
    for r in releases:
        sup = r.entry.get("superseded_by")
        d = r.dataset(latest.get(r.kind, (None, None))[1] == r.id, crates,
                      bucket.url("releases/%s/" % sup) if sup else None)
        datasets.append(r.summary(d))
        with open(os.path.join(out_dir, "catalog", r.id + ".jsonld"), "w",
                  encoding="utf-8") as f:
            f.write(r.part_list(ctx, d))
        with open(os.path.join(out_dir, "catalog", r.id + ".files.jsonld"), "w",
                  encoding="utf-8") as f:
            f.write(r.file_list(ctx, d))
    datasets.sort(key=lambda d: (d["datePublished"] or "", d["identifier"]), reverse=True)
    datasets.sort(key=lambda d: KIND_ORDER.index(d["releaseKind"]))
    catalog = {
        "@context": ctx, "@id": bucket.url("catalog.jsonld"), "@type": "DataCatalog",
        "name": (index.get("name") or "BioSample Plus") + " data catalog",
        "description": (
            "Every downloadable dataset in this bucket, for people and software agents. "
            "Each dataset is an immutable release. releaseKind says what it holds "
            "(insdc-rdf, annotation-rdf or annotation-crate) and isLatest marks the newest "
            "release of each kind. Sizes are in bytes. partList points to the release in full: "
            "its parts, one per RDF source and format or per crate subset and folder, with "
            "file counts, sizes, record and triple counts, the S3 folder and, for chunked RDF, "
            "a curl URL glob. fileList points to every file of the release, one per line, with "
            "its URL, size and sha256. No credentials are needed: download over HTTPS, or with "
            "the AWS CLI and --no-sign-request. Terms outside schema.org are defined in "
            + bucket.url(TERMS_PATH) + "."),
        "url": bucket.url("index.html"),
        "license": index.get("license_url") or "https://creativecommons.org/licenses/by/4.0/",
        "publisher": {"@type": "Organization",
                      "name": "Database Center for Life Science (DBCLS)",
                      "url": "https://dbcls.rois.ac.jp/"},
        "dateModified": modified,
        "isBasedOn": {"@id": bucket.url("index.json")},
        "dataset": datasets,
    }
    with open(os.path.join(out_dir, "catalog.jsonld"), "w", encoding="utf-8") as f:
        json.dump(catalog, f, indent=1, ensure_ascii=False)
        f.write("\n")
    with open(os.path.join(out_dir, TERMS_PATH), "w", encoding="utf-8") as f:
        json.dump(terms_doc(bucket.base), f, indent=1, ensure_ascii=False)
        f.write("\n")
    for d in datasets:
        print("%-40s %-16s %5d files %16s bytes%s" % (
            d["identifier"], d["releaseKind"], d["fileCount"], format(d["contentSize"], ","),
            "  latest" if d["isLatest"] else ""), file=sys.stderr)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out_dir")
    ap.add_argument("--base-url", default=BASE_URL)
    ap.add_argument("--cache", help="directory to cache release files in (they are immutable)")
    ap.add_argument("--modified", help="dateModified, YYYY-MM-DD (default: today, UTC)")
    ap.add_argument("--no-verify", action="store_true",
                    help="skip the comparison with the bucket listing")
    args = ap.parse_args(argv)
    modified = args.modified or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    return build(Bucket(args.base_url, args.cache), args.out_dir, modified, not args.no_verify)


if __name__ == "__main__":
    sys.exit(main())
