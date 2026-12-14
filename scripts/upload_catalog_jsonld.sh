#!/usr/bin/env bash
# Upload the JSON-LD catalog written by build_catalog_jsonld.py to the public bucket.
# Usage: upload_catalog_jsonld.sh [--dryrun] OUT_DIR
#   --dryrun  print what would be uploaded; skip the read-back
# Uploads OUT_DIR/catalog/*.jsonld first and OUT_DIR/catalog.jsonld last, so the entry point
# never names a file that is not there yet. All are application/ld+json with max-age 300,
# because they change with every release. Each file is then read back over HTTPS and
# compared with the local copy. Catalog files in the bucket that OUT_DIR lacks are kept.
# Env:   BUCKET (default biosampleplus), AWS_PROFILE as usual,
#        BASE_URL (default https://$BUCKET.s3.ap-northeast-1.amazonaws.com).
set -euo pipefail

DRYRUN=()
if [[ "${1:-}" == --dryrun ]]; then DRYRUN=(--dryrun); shift; fi
if [[ $# -ne 1 ]]; then
  echo "usage: $0 [--dryrun] OUT_DIR" >&2
  exit 2
fi
OUT_DIR=$1
BUCKET=${BUCKET:-biosampleplus}
BASE_URL=${BASE_URL:-https://$BUCKET.s3.ap-northeast-1.amazonaws.com}
HEADERS=(--content-type "application/ld+json" --cache-control "public, max-age=300")

die() { echo "error: $*" >&2; exit 1; }

[[ -f "$OUT_DIR/catalog.jsonld" ]] || die "$OUT_DIR/catalog.jsonld not found"
[[ -f "$OUT_DIR/catalog/terms.jsonld" ]] || die "$OUT_DIR/catalog/terms.jsonld not found"
mapfile -t FILES < <(cd "$OUT_DIR" && ls catalog/*.jsonld)
for f in "${FILES[@]}" catalog.jsonld; do
  python3 -c 'import json, sys; json.load(open(sys.argv[1], encoding="utf-8"))' "$OUT_DIR/$f" \
    || die "$OUT_DIR/$f is not valid JSON"
done

for f in "${FILES[@]}" catalog.jsonld; do
  aws s3 cp "${DRYRUN[@]}" --no-progress "${HEADERS[@]}" "$OUT_DIR/$f" "s3://$BUCKET/$f"
done
[[ ${#DRYRUN[@]} -eq 0 ]] || { echo "dry run: nothing uploaded"; exit 0; }

TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
for f in "${FILES[@]}" catalog.jsonld; do
  curl -sf -H 'Cache-Control: no-cache' -o "$TMP/got" "$BASE_URL/$f" || die "could not read back $f"
  cmp -s "$TMP/got" "$OUT_DIR/$f" || die "$f in the bucket differs from $OUT_DIR/$f"
done
echo "uploaded and verified ${#FILES[@]} catalog/ files and catalog.jsonld"
