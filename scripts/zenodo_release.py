"""Archive one release of the calling repo on Zenodo, as a new version of that repo's record.

Run by .github/workflows/zenodo-release.yml (a reusable workflow) in the calling repo's checkout.
It uploads `git archive` of the ref, takes its metadata from .zenodo.json, else CITATION.cff, else
the repo itself, publishes, and adds the record to the Zenodo community (accepting the request,
since the lab account is a curator). Re-running for a version that is already published does nothing.

Environment: ZENODO_BASE_URL (ends in /api), ZENODO_TOKEN, REPO (owner/name), REF (tag or commit),
VERSION, RELEASE_BODY, COMMUNITY (slug, may be empty), PUBLISH ("true" to publish).
Never prints the token; Zenodo error bodies are cut short.
"""
import json
import os
import pathlib
import subprocess
import sys

import requests

BASE = os.environ.get("ZENODO_BASE_URL", "").rstrip("/")
TOKEN = os.environ.get("ZENODO_TOKEN", "")
REPO = os.environ["REPO"]
REF = os.environ["REF"]
VERSION = os.environ.get("VERSION") or REF
BODY = os.environ.get("RELEASE_BODY", "")
COMMUNITY = os.environ.get("COMMUNITY", "").strip()
PUBLISH = os.environ.get("PUBLISH") == "true"
NAME = REPO.split("/", 1)[1]

s = requests.Session()
s.headers["Authorization"] = f"Bearer {TOKEN}"


def die(msg):
    print(f"::error::{msg}")
    sys.exit(1)


def call(method, url, ok=(200, 201, 202, 204), **kw):
    r = s.request(method, url if url.startswith("http") else BASE + url, timeout=600, **kw)
    if r.status_code not in ok:
        die(f"Zenodo {method} {url.split('?')[0].replace(BASE, '')} -> {r.status_code}: {r.text[:300]}")
    return r


def gh_repo() -> dict:
    try:
        out = subprocess.run(["gh", "api", f"repos/{REPO}"], capture_output=True, check=True).stdout
        return json.loads(out)
    except Exception:
        return {}


def from_cff() -> dict:
    p = pathlib.Path("CITATION.cff")
    if not p.exists():
        return {}
    try:
        import yaml
        c = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception as e:
        print(f"::warning::CITATION.cff not used ({type(e).__name__})")
        return {}
    m = {}
    if c.get("title"):
        m["title"] = c["title"]
    creators = []
    for a in c.get("authors") or []:
        if a.get("family-names"):
            name = a["family-names"] + (f", {a['given-names']}" if a.get("given-names") else "")
        else:
            name = a.get("name") or ""
        if not name:
            continue
        cr = {"name": name}
        if a.get("affiliation"):
            cr["affiliation"] = a["affiliation"]
        if a.get("orcid"):
            cr["orcid"] = str(a["orcid"]).rsplit("/", 1)[-1]
        creators.append(cr)
    if creators:
        m["creators"] = creators
    if c.get("abstract"):
        m["description"] = c["abstract"]
    if c.get("keywords"):
        m["keywords"] = [str(k) for k in c["keywords"]]
    if c.get("license"):
        m["license"] = str(c["license"]).lower()
    return m


def metadata(info: dict) -> dict:
    zj = pathlib.Path(".zenodo.json")
    if zj.exists():
        m = json.loads(zj.read_text(encoding="utf-8"))
        m = m.get("metadata", m)
    else:
        m = from_cff()
    m.setdefault("title", REPO)
    m.setdefault("creators", [{"name": "Vertical Cloud Lab", "affiliation": "Brigham Young University"}])
    desc = m.get("description") or info.get("description") or f"Source code of {REPO}."
    if BODY.strip():
        notes = BODY.strip().replace("&", "&amp;").replace("<", "&lt;").replace("\n", "<br>")
        desc += f"<p>Release notes ({VERSION}):<br>{notes}</p>"
    m["description"] = desc
    m["upload_type"] = "software"
    m["version"] = VERSION
    lic = (info.get("license") or {}).get("spdx_id")
    if "license" not in m and lic and lic != "NOASSERTION":
        m["license"] = lic.lower()
    rel = m.setdefault("related_identifiers", [])
    url = f"https://github.com/{REPO}/tree/{REF}"
    if not any(r.get("identifier") == url for r in rel):
        rel.append({"identifier": url, "relation": "isSupplementTo", "resource_type": "software"})
    m.pop("communities", None)  # added after publishing, through the requests API
    return m


def mine(title: str) -> list:
    r = call("GET", "/deposit/depositions", params={"q": f'title:"{title}"', "size": 100, "sort": "mostrecent",
                                                    "all_versions": "true"})
    return [d for d in r.json() if d.get("title") == title]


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


def main():
    if not BASE.endswith("/api") or not TOKEN:
        die("ZENODO_BASE_URL (ending in /api) and the Zenodo token must be set; is the org secret "
            "shared with this repo?")
    info = gh_repo()
    meta = metadata(info)
    deps = mine(meta["title"])
    done = [d for d in deps if d.get("submitted") and (d.get("metadata") or {}).get("version") == VERSION]
    if done:
        print(f"version {VERSION} is already published: {done[0].get('doi_url') or done[0]['id']}")
        return
    pub = [d for d in deps if d.get("submitted")]
    if len({d.get("conceptrecid") for d in pub}) > 1:
        die(f"several records titled {meta['title']!r}; keep one")
    drafts = [d for d in deps if not d.get("submitted")
              and (not pub or d.get("conceptrecid") == pub[0].get("conceptrecid"))]
    if drafts:
        draft = drafts[0]
        print(f"reusing the unpublished draft {draft['id']}")
    elif pub:
        nv = call("POST", f"/deposit/depositions/{max(pub, key=lambda d: d['id'])['id']}/actions/newversion").json()
        draft = call("GET", nv["links"]["latest_draft"]).json()
    else:
        draft = call("POST", "/deposit/depositions", json={}).json()
        print("creating the first version")
    for f in call("GET", f"/deposit/depositions/{draft['id']}/files").json():
        call("DELETE", f"/deposit/depositions/{draft['id']}/files/{f['id']}")

    safe = VERSION.replace("/", "-")
    zpath = pathlib.Path(os.environ.get("RUNNER_TEMP", ".")) / f"{NAME}-{safe}.zip"
    subprocess.run(["git", "archive", "--format=zip", f"--prefix={NAME}-{safe}/", "-o", str(zpath), "HEAD"],
                   check=True)
    with open(zpath, "rb") as fh:
        call("PUT", f"{draft['links']['bucket']}/{zpath.name}", data=fh)

    r = call("PUT", f"/deposit/depositions/{draft['id']}", json={"metadata": meta}, ok=(200, 400))
    if r.status_code == 400 and "license" in meta:
        print(f"::warning::Zenodo rejected license {meta['license']!r}; publishing without it")
        meta.pop("license")
        call("PUT", f"/deposit/depositions/{draft['id']}", json={"metadata": meta})
    elif r.status_code == 400:
        die(f"Zenodo rejected the metadata: {r.text[:300]}")

    if not PUBLISH:
        print(f"left an UNPUBLISHED draft: {draft['links'].get('html', '')}")
        return
    p = call("POST", f"/deposit/depositions/{draft['id']}/actions/publish").json()
    print(f"published {REPO} {VERSION}: DOI {p.get('doi')} (concept DOI {p.get('conceptdoi')})")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"Zenodo: [{p.get('doi')}](https://doi.org/{p.get('doi')}) "
                    f"(all versions: [{p.get('conceptdoi')}](https://doi.org/{p.get('conceptdoi')}))\n")
    if COMMUNITY:
        add_to_community(p.get("record_id") or p["id"])


if __name__ == "__main__":
    main()
