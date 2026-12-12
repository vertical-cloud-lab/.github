"""Put one campaign's data bundles in a Zenodo dataset record: a draft, then (MODE=publish) public.

Run by .github/workflows/zenodo-dataset.yml (a reusable workflow). MODE=draft never publishes. MODE=publish
is run only after the workflow's redaction gate passed (scripts/redaction_gate.py; Sterling's rule,
2026-12-12: ORC data goes public without his check once it passes that gate).

MODE=draft (default):
  1. Checks every file in DATA_DIR against the campaign manifest (sha256), and fails on a mismatch.
  2. Finds the campaign's record by its title (keep the title stable). It reuses an unpublished
     draft, opens a new version of a published record, or creates the record with a reserved DOI.
  3. Uploads files that are new or changed (same name, different md5). It never deletes a file from
     the draft, so a campaign can arrive in several batches.
  4. Sets the metadata (dataset, CC-BY-4.0 by default, creators from .zenodo.json in DATA_DIR, else the
     calling repo's CITATION.cff), then writes LOCATIONS (CSV) and the step outputs doi, draft_url and
     record_id.
MODE=publish: publishes the draft that MODE=draft just filled, then adds it to COMMUNITY. Every file in the
  draft must be one this run checked (same md5) or one already public in the previous version, unchanged.
MODE=community: adds the latest published version of the record to COMMUNITY. If data came along (for
Hugging Face), every file must be in that published record, unchanged, or the run fails.

Environment: ZENODO_BASE_URL (ends in /api), ZENODO_TOKEN, REPO, REF, TITLE, DESCRIPTION, VERSION,
KEYWORDS (comma separated), LICENSE, DATA_DIR, MANIFEST (file name inside DATA_DIR), MODE, COMMUNITY,
LOCATIONS (output CSV path). Never prints the token; Zenodo error bodies are cut short.
"""
import csv
import datetime
import hashlib
import json
import os
import pathlib
import sys

import requests

BASE = os.environ.get("ZENODO_BASE_URL", "").rstrip("/")
TOKEN = os.environ.get("ZENODO_TOKEN", "")
REPO = os.environ.get("REPO", "")
REF = os.environ.get("REF", "")
TITLE = os.environ.get("TITLE", "").strip()
DESCRIPTION = os.environ.get("DESCRIPTION", "").strip()
VERSION = os.environ.get("VERSION", "").strip() or datetime.date.today().isoformat()
KEYWORDS = [k.strip() for k in os.environ.get("KEYWORDS", "").split(",") if k.strip()]
LICENSE = os.environ.get("LICENSE", "").strip() or "cc-by-4.0"
DATA_DIR = pathlib.Path(os.environ.get("DATA_DIR", "vcl-data"))
MANIFEST = os.environ.get("MANIFEST", "").strip() or "MANIFEST.csv"
MODE = os.environ.get("MODE", "").strip() or "draft"
COMMUNITY = os.environ.get("COMMUNITY", "").strip()
LOCATIONS = pathlib.Path(os.environ.get("LOCATIONS", "locations.csv"))
MAX_FILES = 100  # Zenodo's per-record file limit
MAX_BYTES = 50 * 10**9  # Zenodo's per-record size limit
SKIP = {".zenodo.json", "REVIEW.json"}  # inputs to this workflow, not data

s = requests.Session()
s.headers["Authorization"] = f"Bearer {TOKEN}"


def die(msg):
    print(f"::error::{msg}")
    sys.exit(1)


def call(method, url, ok=(200, 201, 202, 204), **kw):
    r = s.request(method, url if url.startswith("http") else BASE + url, timeout=3600, **kw)
    if r.status_code not in ok:
        die(f"Zenodo {method} {url.split('?')[0].replace(BASE, '')} -> {r.status_code}: {r.text[:300]}")
    return r


def output(**kv):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


def summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def hashes(p: pathlib.Path):
    sha, md5 = hashlib.sha256(), hashlib.md5()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 22), b""):
            sha.update(chunk)
            md5.update(chunk)
    return sha.hexdigest(), md5.hexdigest()


def read_manifest(p: pathlib.Path) -> dict:
    """{base name: sha256} from the manifest. The file column may be called path, file, filename or name."""
    rows = list(csv.DictReader(p.read_text(encoding="utf-8-sig").splitlines()))
    if not rows:
        return {}
    cols = {c.lower().strip(): c for c in rows[0] if c}
    fcol = next((cols[c] for c in ("path", "file", "filename", "name") if c in cols), None)
    scol = next((cols[c] for c in ("sha256", "sha-256", "sha256sum") if c in cols), None)
    if not fcol or not scol:
        die(f"{p.name} needs a file column (path, file, filename or name) and a sha256 column; "
            f"it has {list(rows[0])}")
    out = {}
    for r in rows:
        name = pathlib.PurePosixPath((r.get(fcol) or "").replace("\\", "/")).name
        if name and (r.get(scol) or "").strip():
            out.setdefault(name, set()).add(r[scol].strip().lower())
    return out


def creators() -> list:
    zj = DATA_DIR / ".zenodo.json"
    if zj.exists():
        m = json.loads(zj.read_text(encoding="utf-8"))
        m = m.get("metadata", m)
        if m.get("creators"):
            return m["creators"]
    p = pathlib.Path("CITATION.cff")
    if p.exists():
        try:
            import yaml
            c = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            out = []
            for a in c.get("authors") or []:
                name = (a["family-names"] + (f", {a['given-names']}" if a.get("given-names") else "")
                        if a.get("family-names") else a.get("name") or "")
                if name:
                    cr = {"name": name}
                    if a.get("affiliation"):
                        cr["affiliation"] = a["affiliation"]
                    if a.get("orcid"):
                        cr["orcid"] = str(a["orcid"]).rsplit("/", 1)[-1]
                    out.append(cr)
            if out:
                return out
        except Exception as e:
            print(f"::warning::CITATION.cff not used ({type(e).__name__})")
    return [{"name": "Vertical Cloud Lab", "affiliation": "Brigham Young University"}]


def mine() -> list:
    r = call("GET", "/deposit/depositions", params={"q": f'title:"{TITLE}"', "size": 100, "sort": "mostrecent",
                                                    "all_versions": "true"})
    return [d for d in r.json() if d.get("title") == TITLE]


def add_to_community(record_id) -> None:
    r = call("POST", f"/records/{record_id}/communities", json={"communities": [{"id": COMMUNITY}]},
             ok=(200, 201, 400, 403, 404, 409, 422))
    if r.status_code not in (200, 201):
        print(f"community {COMMUNITY}: not requested (HTTP {r.status_code}: {r.text[:160]})")
        return
    out = r.json() or {}
    if out.get("errors"):
        print(f"community {COMMUNITY}: not requested ({str(out['errors'])[:160]})")
        return
    for p in out.get("processed") or []:
        req = p.get("request") or {}
        rid = p.get("request_id") or req.get("id")
        if not rid or req.get("status", "submitted") != "submitted":
            print(f"community {COMMUNITY}: requested ({req.get('status') or 'no request id'})")
            continue
        a = call("POST", f"/requests/{rid}/actions/accept", json={}, ok=(200, 201, 400, 403, 404, 409))
        print(f"community {COMMUNITY}: " + ("requested and accepted" if a.status_code in (200, 201) else
                                            f"requested; waiting for an owner (accept: HTTP {a.status_code})"))


def community_mode():
    if not COMMUNITY:
        die("MODE=community needs a community slug")
    pub = [d for d in mine() if d.get("submitted")]
    if not pub:
        die(f"no published record titled {TITLE!r} yet; publish the draft on Zenodo first")
    latest = max(pub, key=lambda d: d["id"])
    print(f"latest published version: {latest.get('doi_url') or latest['id']}")
    add_to_community(latest.get("record_id") or latest["id"])
    if DATA_DIR.is_dir():
        # The data is about to go to Hugging Face: allow only files the published record holds, unchanged.
        local = check_data()
        have = {f["filename"]: f for f in call("GET", f"/deposit/depositions/{latest['id']}/files").json()}
        bad = [n for n, v in local.items()
               if (have.get(n, {}).get("checksum") or "").removeprefix("md5:") != v[2]]
        if bad:
            die(f"not in the published record, or changed since: {bad[:5]}; nothing goes to Hugging Face")
        print(f"all {len(local)} files match the published record")
        output(published_doi=latest.get("doi") or "")


def check_data() -> dict:
    """{name: (path, sha256, md5, bytes)} for DATA_DIR, after checking it against the manifest."""
    if not DATA_DIR.is_dir():
        die(f"{DATA_DIR} is missing; did the artifact download?")
    files = sorted(p for p in DATA_DIR.rglob("*") if p.is_file() and p.name not in SKIP)
    names = [p.name for p in files]
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        die(f"Zenodo records are flat; these names occur twice: {sorted(dup)[:5]}")
    man = next((p for p in files if p.name == MANIFEST), None)
    if not man:
        die(f"no {MANIFEST} in the data; every campaign needs one (file + sha256 columns)")
    listed = read_manifest(man)
    local = {}
    for p in files:
        sha, md5 = hashes(p)
        local[p.name] = (p, sha, md5, p.stat().st_size)
        if p.name == MANIFEST:
            continue
        if p.name not in listed:
            print(f"::warning::{p.name} is not in {MANIFEST}")
        elif sha not in listed[p.name]:
            die(f"{p.name}: sha256 {sha[:12]}... does not match {MANIFEST}; not uploading anything")
    print(f"{len(files)} files, {sum(v[3] for v in local.values()) / 1e9:.2f} GB, all listed hashes match")
    return local


def draft_mode():
    local = check_data()
    deps = mine()
    pub = [d for d in deps if d.get("submitted")]
    if len({d.get("conceptrecid") for d in pub}) > 1:
        die(f"several records titled {TITLE!r}; keep one")
    drafts = [d for d in deps if not d.get("submitted")
              and (not pub or d.get("conceptrecid") == pub[0].get("conceptrecid"))]
    if drafts:
        draft = call("GET", f"/deposit/depositions/{drafts[0]['id']}").json()
        print(f"reusing the unpublished draft {draft['id']}")
    elif pub:
        nv = call("POST", f"/deposit/depositions/{max(pub, key=lambda d: d['id'])['id']}/actions/newversion").json()
        draft = call("GET", nv["links"]["latest_draft"]).json()
        print(f"opened a new version ({draft['id']}) of the published record; its files carry over")
    else:
        draft = call("POST", "/deposit/depositions", json={"metadata": {"prereserve_doi": True}}).json()
        print(f"created the record as draft {draft['id']}")

    have = {f["filename"]: f for f in call("GET", f"/deposit/depositions/{draft['id']}/files").json()}
    new = [n for n in local if n not in have]
    if len(have) + len(new) > MAX_FILES:
        die(f"{len(have) + len(new)} files would exceed Zenodo's {MAX_FILES} per record; pack more per bundle, "
            "or use a Hugging Face dataset")
    total = sum(int(f.get("filesize") or 0) for n, f in have.items() if n not in local)
    total += sum(v[3] for v in local.values())
    if total > MAX_BYTES:
        die(f"{total / 1e9:.1f} GB would exceed Zenodo's 50 GB per record; split the campaign or use Hugging Face")
    up = skip = 0
    for name, (p, sha, md5, size) in local.items():
        old = have.get(name)
        if old and (old.get("checksum") or "").removeprefix("md5:") == md5:
            skip += 1
            continue
        if old:
            print(f"replacing {name} (content changed)")
            call("DELETE", f"/deposit/depositions/{draft['id']}/files/{old['id']}")
        with open(p, "rb") as fh:
            call("PUT", f"{draft['links']['bucket']}/{name}", data=fh)
        up += 1
        print(f"uploaded {name} ({size / 1e6:.1f} MB)")
    print(f"{up} uploaded, {skip} already in the draft")

    old_meta = draft.get("metadata") or {}
    desc = DESCRIPTION or old_meta.get("description") or f"Data for {TITLE}."
    note = f"<p>Files and their sha256 checksums are listed in {MANIFEST}.</p>"
    if note not in desc:
        desc += note
    meta = {
        "title": TITLE, "upload_type": "dataset", "description": desc, "creators": creators(),
        "license": LICENSE, "version": VERSION, "prereserve_doi": True,
        "related_identifiers": [r for r in old_meta.get("related_identifiers") or []],
    }
    if KEYWORDS or old_meta.get("keywords"):
        meta["keywords"] = KEYWORDS or old_meta["keywords"]
    if REPO and REF:
        url = f"https://github.com/{REPO}/tree/{REF}"
        if not any(r.get("identifier") == url for r in meta["related_identifiers"]):
            meta["related_identifiers"].append({"identifier": url, "relation": "isSupplementTo",
                                                "resource_type": "software"})
    r = call("PUT", f"/deposit/depositions/{draft['id']}", json={"metadata": meta}, ok=(200, 400))
    if r.status_code == 400:
        die(f"Zenodo rejected the metadata: {r.text[:300]}")
    d = r.json()
    doi = ((d.get("metadata") or {}).get("prereserve_doi") or {}).get("doi") or d.get("doi") or ""
    html = (d.get("links") or {}).get("html", "")
    print(f"UNPUBLISHED draft {d['id']} ({'sandbox' if 'sandbox' in BASE else 'production'}): {html}")
    print(f"reserved DOI {doi}: it resolves only after someone publishes the draft on Zenodo")
    output(doi=doi, draft_url=html, record_id=d["id"])
    with open(LOCATIONS, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["file", "bytes", "sha256", "zenodo_draft", "zenodo_doi_after_publish"])
        for name, (p, sha, md5, size) in sorted(local.items()):
            w.writerow([name, size, sha, html, doi])
    summary(f"Zenodo: unpublished draft [{d['id']}]({html}), reserved DOI `{doi}` "
            f"({up} uploaded, {skip} unchanged). Publishing is a person's click on Zenodo.")


def publish_mode():
    local = check_data()
    deps = mine()
    drafts = [d for d in deps if not d.get("submitted")]
    if not drafts:
        die(f"no unpublished draft titled {TITLE!r}; the draft step should have made one")
    draft = call("GET", f"/deposit/depositions/{drafts[0]['id']}").json()
    files = {f["filename"]: (f.get("checksum") or "").removeprefix("md5:")
             for f in call("GET", f"/deposit/depositions/{draft['id']}/files").json()}
    pub = [d for d in deps if d.get("submitted")]
    prev = {}
    if pub:
        prev = {f["filename"]: (f.get("checksum") or "").removeprefix("md5:")
                for f in call("GET", f"/deposit/depositions/{max(pub, key=lambda d: d['id'])['id']}/files").json()}
    # Publish only files the gate just checked, or files already public and unchanged.
    unchecked = [n for n, md5 in files.items()
                 if not (n in local and local[n][2] == md5) and prev.get(n) != md5]
    if unchecked:
        die(f"the draft holds files this run didn't check: {unchecked[:5]}; send them in this artifact")
    missing = [n for n in local if files.get(n) != local[n][2]]
    if missing:
        die(f"not in the draft as checked: {missing[:5]}")
    d = call("POST", f"/deposit/depositions/{draft['id']}/actions/publish").json()
    doi = d.get("doi") or ""
    html = (d.get("links") or {}).get("html") or (d.get("links") or {}).get("record_html", "")
    print(f"PUBLISHED {doi} ({'sandbox' if 'sandbox' in BASE else 'production'}): {html}")
    if COMMUNITY:
        add_to_community(d.get("record_id") or d["id"])
    output(doi=doi, published_doi=doi, draft_url=html, record_id=d["id"])
    summary(f"Zenodo: published [{doi}]({html}) after the redaction gate passed "
            f"({len(local)} files checked in this run, {len(files) - len(local)} carried over).")


def main():
    if not BASE.endswith("/api") or not TOKEN:
        die("ZENODO_BASE_URL (ending in /api) and the Zenodo token must be set; is the org secret "
            "shared with this repo?")
    if not TITLE:
        die("TITLE is empty")
    if MODE == "community":
        community_mode()
    elif MODE == "draft":
        draft_mode()
    elif MODE == "publish":
        publish_mode()
    else:
        die(f"MODE must be draft, publish or community, not {MODE!r}")


if __name__ == "__main__":
    main()
