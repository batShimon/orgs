"""Fill repeating sections of an application (courses, jobs, ...) from a CSV.

Usage:
    python fill_courses.py inspect                      # list the fields on the current page
    python fill_courses.py fill --portal tufts          # add every course in courses.csv
    python fill_courses.py fill --portal tufts --start 5      # resume at entry 5
Every save needs you to type y.
    python fill_courses.py fill --portal uchicago_jobs  # jobs: the portal section names jobs.csv
    python fill_courses.py session                      # one browser for inspect + fill (type h for help)

A real Chromium window opens with a saved profile (logins persist between runs).
You log in and navigate to the course form yourself, then press Enter in the terminal.
The script never clicks the application's final Submit button.
"""
import argparse
import csv
import json
import re
import shlex
import sys
import traceback
import builtins
from datetime import datetime
from pathlib import Path

import yaml
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout, Error as PWError

HERE = Path(__file__).parent
PROFILE_DIR = Path.home() / ".phd_apps_browser"
SUBMIT_WORDS = re.compile(
    r"submit|pay|sign|certify|send|finali[sz]e|complete|recommend|referee|reference|invite|request|delete|remove"
    r"|continue|next|proceed|review|log ?out",
    re.I,
)


def open_browser(p, url):
    ctx = p.chromium.launch_persistent_context(str(PROFILE_DIR), headless=False, viewport=None)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    if url:
        page.goto(url)
    input("\nLog in and go to your application, then press Enter here... ")
    return ctx, ctx.pages[-1]  # use the most recently opened tab


def visible_fields(scope):
    """Return [{label, tag, type, name, options}] for visible inputs in scope."""
    return scope.evaluate(
        """root => {
        const out = [];
        for (const el of root.querySelectorAll('input, select, textarea')) {
            if (el.type === 'hidden' || el.offsetParent === null) continue;
            let label = '';
            if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) label = l.innerText; }
            if (!label && el.closest('label')) label = el.closest('label').innerText;
            if (!label) label = el.getAttribute('aria-label') || el.placeholder || '';
            const q = el.closest('.form_question, fieldset, [role=group]');
            const qlab = q ? (q.querySelector('.form_label, legend, [role=heading]') || {}).innerText || '' : '';
            out.push({label: label.trim(), question: qlab.trim(), tag: el.tagName.toLowerCase(), type: el.type || '',
                      name: el.name || el.id || '',
                      maxlength: el.maxLength > 0 ? el.maxLength : undefined,
                      options: el.tagName === 'SELECT' ? [...el.options].map(o => o.text.trim()).slice(0, 400) : undefined});
        }
        return out;
    }"""
    )


DIALOG = "[role=dialog]:visible, .modal:visible, dialog[open]"
FILLED_FILE = HERE / "filled.json"  # what the script has saved, per portal - so re-runs skip it


def ask(prompt, choices):
    """Ask until one of `choices` is typed (Enter alone is never an answer)."""
    while True:
        answer = input(prompt).strip().lower()
        if answer in choices:
            return answer


def norm(text):
    """Lower-case, straight quotes, single spaces - so 'MIT SLOAN  School' matches 'MIT Sloan School'."""
    text = text.lower().replace("\u2019", "'").replace("\u2018", "'").replace("\u2013", "-").replace("\u2014", "-")
    return re.sub(r"\s+", " ", text)


def load_filled():
    try:
        return json.loads(FILLED_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def mark_filled(portal, entry_id):
    data = load_filled()
    ids = data.setdefault(portal, [])
    if entry_id not in ids:
        ids.append(entry_id)
    FILLED_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def form_errors(scope):
    texts = scope.locator(".error:visible, .form_error:visible, [role=alert]:visible, .invalid:visible, "
                          ".warning:visible, .form_response:visible").all_inner_texts()
    return "; ".join(t.strip() for t in texts if t.strip())[:400]


def active_scope(page, section=None):
    """The open dialog/modal if there is one; otherwise the page section whose heading
    matches `section` (for pages with several forms side by side); otherwise the whole page."""
    dialog = page.locator(DIALOG).last
    try:
        dialog.wait_for(state="visible", timeout=1500)
        return dialog
    except PWTimeout:
        pass
    if section:
        heading = page.locator("h1, h2, h3, h4, legend, .form_label, .header").filter(has_text=re.compile(section, re.I))
        boxes = page.locator("section, fieldset, form, .form_section, .form_question, div").filter(has=heading)
        if boxes.count():
            return boxes.last  # innermost/last container with that heading
        raise RuntimeError(f"No section with a heading matching /{section}/ on this page - nothing was filled.")
    return page.locator("body")


def check_form(scope, cfg, portal):
    """Make sure the open form is the one these settings are for, before typing anything."""
    if cfg.get("form_check"):
        if scope.get_by_label(re.compile(cfg["form_check"], re.I)).count() == 0 and \
                scope.get_by_text(re.compile(cfg["form_check"], re.I)).count() == 0:
            raise RuntimeError(f"The open form has no '{cfg['form_check']}' - it doesn't look like the "
                               f"'{portal}' form. Nothing was filled. Open the right form and try again.")
    missing = []
    for key, spec in cfg["fields"].items():
        opts = spec if isinstance(spec, dict) else {}
        if opts.get("optional"):
            continue
        box = scope
        if opts.get("within"):
            box = scope.locator(".form_question, fieldset, [role=group]").filter(has_text=re.compile(opts["within"], re.I))
        if box.get_by_label(re.compile(opts.get("label", key), re.I)).count() == 0:
            missing.append(key)
    if missing:  # every expected field must be there, or it's a different form
        raise RuntimeError(f"The open form is missing {len(missing)} of the {len(cfg['fields'])} fields expected for "
                           f"'{portal}' ({', '.join(missing[:6])}). It's probably a different form - "
                           f"nothing was filled. Open the right form, or run `i` and tell Claude.")


def fill_field(scope, label_re, value, within=None, nth=None):
    """Fill the field whose label matches label_re.
    within: regex for the surrounding question (e.g. "start" vs "end" date); nth: pick the n-th match."""
    if within:  # the last matching question box that actually contains this label
        boxes = scope.locator(".form_question, fieldset, [role=group]").filter(has_text=re.compile(within, re.I))
        hits = [b for b in (boxes.nth(k) for k in range(boxes.count() - 1, -1, -1))
                if b.get_by_label(re.compile(label_re, re.I)).count()]
        if not hits:
            return False
        scope = hits[0]
    loc = scope.get_by_label(re.compile(label_re, re.I))
    if loc.count() == 0:
        return False
    is_bool = value.strip().lower() in ("yes", "no", "true", "false", "1", "0", "x")
    if nth is not None:
        el = loc.nth(nth)
    else:  # newest matching field, but never put text into a checkbox (e.g. "...this position")
        cands = [loc.nth(k) for k in range(loc.count() - 1, -1, -1)]
        el = next((c for c in cands if is_bool or
                   c.evaluate("e => !['checkbox','radio'].includes((e.type||'').toLowerCase())")), None)
        if el is None:
            return False
    tag, typ = el.evaluate("e => [e.tagName.toLowerCase(), (e.type || '').toLowerCase()]")
    if typ in ("checkbox", "radio"):
        if value.strip().lower() in ("yes", "true", "1", "x"):
            el.check()
        return True
    if tag == "select":
        options = [o.strip() for o in el.locator("option").all_inner_texts()]
        match = next((o for o in options if o.lower() == value.lower()), None) or \
                next((o for o in options if value.lower() in o.lower()), None)
        if not match:
            print(f"    ! no option matching '{value}' (options: {options[:10]})")
            return False
        el.select_option(label=match)
    else:
        limit = el.evaluate("e => e.maxLength")
        if limit and 0 < limit < len(value):
            print(f"    ! text is {len(value)} chars but the box allows {limit} - cut off; shorten it in the CSV")
            value = value[:limit]
        el.fill(value)
    return True


def click_button(scope, pattern, wait_ms=15000):
    name_re = re.compile(pattern, re.I)
    btn = scope.get_by_role("button", name=name_re).or_(scope.get_by_role("link", name=name_re))
    try:  # the page may still be reloading after a save
        btn.first.wait_for(state="visible", timeout=wait_ms)
    except PWTimeout:
        hint = " A form is still open on the page - close it (Cancel) first." if \
            getattr(scope, "page", scope).locator(DIALOG).count() else ""
        raise RuntimeError(f"No button matching /{pattern}/ found after {wait_ms // 1000}s.{hint}")
    btn = btn.last
    name = btn.inner_text().strip()
    if SUBMIT_WORDS.search(name):
        raise RuntimeError(f"Refusing to click '{name}' - looks like a final submit button.")
    btn.click()


def inspect_page(page):
    report = {
        "url": page.url,
        "title": page.title(),
        "dialog_open": page.locator("[role=dialog]:visible, .modal:visible, dialog[open]").count() > 0,
        "fields": visible_fields(active_scope(page)),
        "buttons": [b.strip() for b in page.locator(
            "button:visible, a:visible, input[type=button]:visible, input[type=submit]:visible"
        ).all_inner_texts() if b.strip()][:80],
        "headings": [h.strip() for h in page.locator("h1:visible, h2:visible, h3:visible, legend:visible").all_inner_texts()][:30],
        "page_text": page.locator("body").inner_text()[:8000],  # how existing entries are listed
    }
    out = HERE / "inspect_output.json"
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(json.dumps(report["fields"], indent=2, ensure_ascii=False))
    print(f"\n{len(report['fields'])} fields. Full report saved to {out} - tell Claude it's ready.")


def load_entries(args, cfg):
    csv_path = args.csv or str(HERE / cfg.get("csv", "courses.csv"))
    id_col = cfg.get("id_column", "course_code")
    title_col = cfg.get("title_column", "title")
    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    conditions = cfg.get("only_if") or []
    for cond in [conditions] if isinstance(conditions, str) else conditions:
        # "column" = skip rows where it's blank; "column=a|b" = keep only those values; a list = all must match
        col, _, allowed = cond.partition("=")
        col = col.strip()
        keep = {a.strip().lower() for a in allowed.split("|")} if allowed else None
        rows = [r for r in rows if (r.get(col) or "").strip()
                and (keep is None or r[col].strip().lower() in keep)]

    rows = [r for r in rows if (r.get("exclude") or "").strip().lower() not in ("yes", "y", "x", "1", "true")]
    if cfg.get("only_ids"):  # exactly these entries, in this order
        by_id = {r.get(id_col, "").strip().upper(): r for r in rows}
        wanted = [str(x).strip().upper() for x in cfg["only_ids"]]
        missing = [w for w in wanted if w not in by_id]
        if missing:
            raise ValueError(f"only_ids not found in {Path(csv_path).name} (or excluded): {', '.join(missing)}")
        rows = [by_id[w] for w in wanted]
    if cfg.get("skip_ids"):  # entries this portal can't take, e.g. a start year it doesn't offer
        never = {str(x).strip().upper() for x in cfg["skip_ids"]}
        rows = [r for r in rows if r.get(id_col, "").strip().upper() not in never]

    def id_set(text):
        ids = {c.strip().upper() for c in text.split(",") if c.strip()}
        missing = ids - {r.get(id_col, "").strip().upper() for r in rows}
        if missing:
            raise ValueError(f"Not found in {Path(csv_path).name}: {', '.join(sorted(missing))}")
        return ids

    if args.codes:  # only these rows (matches the id column)
        wanted = id_set(args.codes)
        rows = [r for r in rows if r.get(id_col, "").strip().upper() in wanted]
    if args.skip:   # leave these rows out
        unwanted = id_set(args.skip)
        rows = [r for r in rows if r.get(id_col, "").strip().upper() not in unwanted]
    rows = rows[args.start:]
    if args.pick:   # decide entry by entry, before anything is filled
        print("Choose what to add (Enter = add, s = skip):")
        rows = [r for r in rows if input(f"  {r.get(id_col, '')} - {r.get(title_col, '')} ? ").strip().lower() != "s"]
    print(f"{len(rows)} entries from {Path(csv_path).name} to add using '{args.portal}' settings.")
    return rows, id_col, title_col


def fill_page(ctx, args):
    portals = yaml.safe_load((HERE / "portals.yaml").read_text())  # re-read: picks up Claude's edits
    if args.portal not in portals:
        raise ValueError(f"No portal called '{args.portal}' in portals.yaml. Available: {', '.join(portals)}")
    cfg = portals[args.portal]
    entries, id_col, title_col = load_entries(args, cfg)
    if not entries:
        return
    manual = cfg.get("open_form") == "manual"
    value_map = cfg.get("values", {})
    msg = "Open the form yourself (click the right 'Add New') so a blank form is showing, then" if manual \
        else "Go to the right page (close any open form), then"
    input(f"{msg} press Enter... ")
    page = ctx.pages[-1]
    if not args.redo:  # skip what an earlier run already saved
        done = set(load_filled().get(args.portal, []))
        skipped = [e.get(id_col, "") for e in entries if e.get(id_col, "") in done]
        if skipped:
            print(f"Skipping {len(skipped)} already saved in an earlier run: {', '.join(skipped)}  (use --redo to include them)")
        entries = [e for e in entries if e.get(id_col, "") not in done]
    if not entries:
        print("Nothing left to add.")
        return
    record = ask("Record each entry once it's saved, so later runs skip it? Type y or n: ", ("y", "n")) == "y"
    for n, entry in enumerate(entries):
        i = n + args.start
        is_last = n == len(entries) - 1
        print(f"\n[{i}] {entry.get(id_col, '')} {entry.get(title_col, '')}")
        check_cols = cfg.get("exists_check") or []
        if check_cols and not manual and not args.redo:  # already listed on the page (e.g. added by hand)?
            page_text = norm(page.locator("body").inner_text())
            if cfg.get("exists_between"):  # only look at one part of the page, e.g. the Work Experience list
                start_re, end_re = (norm(x) for x in cfg["exists_between"])
                m = re.search(start_re, page_text)
                page_text = page_text[m.end():] if m else ""
                m = re.search(end_re, page_text)
                page_text = page_text[:m.start()] if m else page_text
            values = [(entry.get(c) or "").strip() for c in check_cols]
            found = [bool(v) and norm(v) in page_text for v in values]
            if all(found):
                print(f"    already on the page ({' / '.join(values)}) - skipping")
                if record:
                    mark_filled(args.portal, entry.get(id_col, ""))
                continue
            if any(found):
                print(f"    (partly on the page - not found: {', '.join(v for v, f in zip(values, found) if not f)})")
        if not manual:
            click_button(page, cfg["add_button"])
        page.wait_for_timeout(1000)
        scope = active_scope(page, cfg.get("section"))
        check_form(scope, cfg, args.portal)
        for label_re, spec in cfg["fields"].items():
            # spec is a column name, or {column, map, label, within, nth} / {value: fixed text}
            if isinstance(spec, dict) and "value" in spec:
                column, value = "(fixed)", str(spec["value"])
            else:
                column = spec["column"] if isinstance(spec, dict) else spec
                mapping = spec.get("map", {}) if isinstance(spec, dict) else value_map.get(column, {})
                value = (entry.get(column) or "").strip()
                value = str(mapping.get(value, value))
            opts = spec if isinstance(spec, dict) else {}
            if value and not fill_field(scope, opts.get("label", label_re), value,
                                        opts.get("within"), opts.get("nth")):
                print(f"    - skipped {column} (no field matching /{label_re}/)")
        use_next = manual and not is_last
        action = "save it and open the next form" if use_next else "save it"
        # saving always needs an explicit "y" - a stray Enter never saves
        ans = ask(f"    Check the form in the browser. Type y to {action}, or q to stop without saving: ", ("y", "q"))
        if ans == "q":
            print(f"    Stopped, nothing saved for this entry. Resume later with --start {i}  (click Cancel on the open form)")
            return
        click_button(scope, cfg["next_button"] if use_next else cfg["save_button"])
        if use_next:  # the same form comes back empty for the next entry
            page.wait_for_timeout(2500)
        else:
            try:  # a successful save closes the form; a rejected one stays open with an error
                page.locator(DIALOG).first.wait_for(state="hidden", timeout=15000)
            except PWTimeout:
                errors = form_errors(scope)
                print("    ! The form didn't close after Save, so the site probably didn't accept it"
                      + (f": {errors}" if errors else " (look for a red message on the form)."))
                print("      Fix it in the browser and click Save yourself (or click Cancel to leave it out).")
                while True:
                    ans = ask("      Then type d = it's saved now, s = I left it out, q = stop: ", ("d", "s", "q"))
                    if ans == "q":
                        print("    Stopped.")
                        return
                    if page.locator(DIALOG).count():
                        print("      The form is still open - Save or Cancel it in the browser first.")
                        continue
                    break
                if ans == "s":
                    print("    left out (not recorded).")
                    continue
            page.wait_for_timeout(1500)
        if record:
            mark_filled(args.portal, entry.get(id_col, ""))
            print("    saved and recorded.")
        else:
            print("    saved (not recorded).")
    print("\nDone. Review everything in the browser.")


def cmd_inspect(args):
    with sync_playwright() as p:
        ctx, page = open_browser(p, args.url)
        inspect_page(page)
        ctx.close()


def cmd_fill(args):
    with sync_playwright() as p:
        ctx, _ = open_browser(p, args.url)
        fill_page(ctx, args)
        input("Press Enter to close the browser... ")
        ctx.close()


SESSION_HELP = """
Commands (the browser stays open between them):
  i                                   inspect the form that's open now
  f <portal> [--skip ...] [--pick] [--codes ...] [--start N] [--redo]
                                      fill, e.g.  f uchicago_jobs --pick
  done <portal> <id> [<id> ...]       mark entries as saved (e.g. after you fixed and saved one by hand)
                                      e.g.  done stanford_research ucsd_gender
  q                                   quit and close the browser
"""


def cmd_session(args):
    with sync_playwright() as p:
        ctx, _ = open_browser(p, args.url)
        print(SESSION_HELP)
        while True:
            line = input("\n> ").strip()
            if not line:
                continue
            if line in ("q", "quit", "exit"):
                break
            if line in ("h", "help", "?"):
                print(SESSION_HELP)
                continue
            try:
                if line == "i":
                    inspect_page(ctx.pages[-1])
                elif line.split()[0] == "done":
                    parts = shlex.split(line)
                    if len(parts) < 3:
                        print("Usage: done <portal> <id> [<id> ...]")
                        continue
                    for entry_id in parts[2:]:
                        mark_filled(parts[1], entry_id.strip(","))
                    print(f"Marked as saved for {parts[1]}: {', '.join(p.strip(',') for p in parts[2:])}")
                elif line.split()[0] == "f":
                    fill_args = FILL_PARSER.parse_args(["--portal", *shlex.split(line)[1:2], *shlex.split(line)[2:]])
                    fill_page(ctx, fill_args)
                else:
                    print("Unknown command." + SESSION_HELP)
            except SystemExit:
                print("Couldn't read that command." + SESSION_HELP)
            except (ValueError, RuntimeError, PWTimeout) as e:
                print(f"Stopped: {e}")  # nothing more is clicked; the browser stays open
            except Exception:  # anything unexpected: record it, keep the browser open
                traceback.print_exc()
                print("Stopped because of an unexpected error (saved in last_run.log). "
                      "The browser is still open - tell Claude to check the log.")
        ctx.close()


def build_fill_parser(f):
    f.add_argument("--portal", default="slate", help="section name in portals.yaml")
    f.add_argument("--csv", help="override the CSV (default: the portal's csv:, else courses.csv)")
    f.add_argument("--start", type=int, default=0, help="skip the first N entries (resume)")
    f.add_argument("--codes", help='only add these ids, comma-separated: "POLI 11D, MATH 196" or "mit_predoc, umich"')
    f.add_argument("--skip", help='leave out these ids, comma-separated: "guardian, refugee_center"')
    f.add_argument("--pick", action="store_true", help="ask yes/no for each entry before filling")
    f.add_argument("--redo", action="store_true", help="don't skip entries saved in earlier runs")
    return f


FILL_PARSER = build_fill_parser(argparse.ArgumentParser(prog="f", add_help=False, exit_on_error=False))

class _Tee:
    """Copy everything printed (and typed) into last_run.log so Claude can read what happened."""
    def __init__(self, stream, log):
        self.stream, self.log = stream, log

    def write(self, text):
        self.stream.write(text)
        self.log.write(text)
        self.log.flush()

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


def start_log():
    log = open(HERE / "last_run.log", "w", encoding="utf-8")
    log.write(f"# {datetime.now():%Y-%m-%d %H:%M}  {' '.join(sys.argv)}\n")
    sys.stdout, sys.stderr = _Tee(sys.stdout, log), _Tee(sys.stderr, log)
    real_input = builtins.input

    def logged_input(prompt=""):
        answer = real_input(prompt)
        log.write(f"[typed: {answer!r}]\n")
        log.flush()
        return answer
    builtins.input = logged_input


if __name__ == "__main__":
    start_log()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("inspect", "fill", "session"):
        s = sub.add_parser(name)
        s.add_argument("--url", help="page to open first (optional)")
    build_fill_parser(sub.choices["fill"])
    args = ap.parse_args()
    try:
        {"inspect": cmd_inspect, "fill": cmd_fill, "session": cmd_session}[args.cmd](args)
    except KeyboardInterrupt:
        print("\nStopped (Ctrl+C).")
    except Exception:
        traceback.print_exc()
        print("Crashed - the details are in last_run.log. Tell Claude to check it.")
        raise SystemExit(1)
