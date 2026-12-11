"""Upload files to a OneDrive folder through its "Request files" link, in headless Chromium.

A Request-files link is upload-only: whoever holds it can add files, but can't see, change or delete
anything in the folder. OneDrive renames each upload to <First>_<Last>_<file>, so FIRST and LAST name
the source (by default "ORC" and the repo name). Tested from Actions on 2026-12-05.

Usage: python onedrive_request_upload.py FILE [FILE ...]
Environment: ONEDRIVE_REQUEST_LINK (the link; never printed), FIRST, LAST, LOCATIONS (optional CSV from
zenodo_dataset.py; a "onedrive" column is added with each file's name in the folder).
Exit code 1 if any upload did not finish. Prints no page text, since the page names the folder's owner.
"""
import csv
import os
import re
import sys
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

DONE = r"() => /uploaded|success|all done|files were sent|thank/i.test(document.body.innerText)"


def link():
    raw = os.environ.get("ONEDRIVE_REQUEST_LINK", "")
    m = re.search(r"https://\S+", raw.replace("﻿", ""))  # secrets set from Windows can carry a BOM
    return m.group(0) if m else ""


def upload_one(browser, url, path: Path, first, last) -> bool:
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    page = ctx.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=90000)
        page.wait_for_timeout(6000)
        inputs = page.locator("input[type=file]")
        if inputs.count() == 0:
            with page.expect_file_chooser(timeout=20000) as fc:
                page.get_by_role("button", name=re.compile("select files|choose files|upload", re.I)).first.click()
            fc.value.set_files(str(path))
        else:
            inputs.first.set_input_files(str(path))
        page.wait_for_timeout(3000)
        for label, value in (("first name", first), ("last name", last)):
            box = page.get_by_placeholder(re.compile(label, re.I))
            if box.count() == 0:
                box = page.get_by_label(re.compile(label, re.I))
            if box.count():
                box.first.fill(value)
        btn = page.get_by_role("button", name=re.compile(r"^\s*upload\s*$", re.I))
        if btn.count():
            btn.first.click()
        # Allow at least 2 minutes, plus time for the file at 2 MB/s.
        timeout = int(max(120, 60 + path.stat().st_size / 2e6) * 1000)
        page.wait_for_function(DONE, timeout=timeout)
        return True
    except PWTimeout:
        return False
    finally:
        ctx.close()


def main():
    url = link()
    if not url:
        print("::warning::ONEDRIVE_REQUEST_LINK is not set; skipping the OneDrive copy")
        return
    files = [Path(a) for a in sys.argv[1:] if Path(a).is_file()]
    first = os.environ.get("FIRST") or "ORC"
    last = re.sub(r"[^A-Za-z0-9-]", "-", os.environ.get("LAST") or "data")
    done = {}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for f in files:
            ok = upload_one(browser, url, f, first, last)
            if not ok:  # one retry
                ok = upload_one(browser, url, f, first, last)
            done[f.name] = f"{first}_{last}_{f.name}" if ok else ""
            print(f"OneDrive: {f.name} {'uploaded as ' + done[f.name] if ok else 'FAILED'} "
                  f"({f.stat().st_size / 1e6:.1f} MB)")
        browser.close()
    loc = os.environ.get("LOCATIONS")
    if loc and Path(loc).exists():
        rows = list(csv.reader(Path(loc).read_text(encoding="utf-8").splitlines()))
        if rows:
            rows[0].append("onedrive")
            for r in rows[1:]:
                r.append(done.get(r[0], ""))
            with open(loc, "w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerows(rows)
    if not all(done.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
