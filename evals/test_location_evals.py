"""Real posting pages through the review step and into the report, with no Chrome and no model CLI.

evals/examples/location_pages.json holds public ad text, read in Chrome on the date in read_on. The expected
section was set from the page before the kit ran on it. The reviewer here answers what the daily reviewer
answered for most of these jobs: software QA, place unclear. The page must settle the place on its own.
A page with an "answer" holds what the reviewer really said, for answers that a later check once undid.
"""
import atexit
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_root = tempfile.TemporaryDirectory(prefix="jobkit-location-evals-")
atexit.register(_root.cleanup)
_me, _skill = Path(_root.name) / "me", Path(_root.name) / "job-classify"
_me.mkdir()
(_skill / "scripts").mkdir(parents=True)
sys.path.insert(0, str(ROOT / "scan/tests"))
import scan_fixture

LATIN_AMERICA = {"AR": "argentina|buenos aires", "CO": "colombia|bogot[aá]", "CR": "costa rica",
                 "MX": "m[eé]xico|guadalajara", "PE": "per[uú]", "UY": "uruguay|montevideo"}
_values = {**scan_fixture.EXTRA, **scan_fixture.SEARCH, "ROLE_NOUN": "software QA", "TARGET_LABEL": "senior",
           "HOME_LABEL": "Brazil", "REMOTE_COUNTRIES": LATIN_AMERICA, "CLASSIFY_SKILL": str(_skill)}
(_me / "search.py").write_text("".join(f"{k} = {v!r}\n" for k, v in _values.items()), encoding="utf-8")
# A stand-in for the private reviewer skill, so these evals run on every machine.
FIELDS = ["bucket", "access_status", "location_eligible", "software_qa", "arrangement", "legal_restriction",
          "reason", "evidence_ids"]
(_skill / "SKILL.md").write_text("Stand-in reviewer for the evals.\n")
(_skill / "schema.json").write_text(json.dumps({"required": FIELDS}))
(_skill / "scripts/classify.py").write_text('''
def evidence_registry(job):
    return {f"e{n}": {"field": field, "text": str(job[field])[:300]}
            for n, field in enumerate(("title", "loc", "country", "body"), 1) if job.get(field)}


def resolve_evidence(decision, source):
    return [evidence_registry(source["job"])[key]["text"] for key in decision["evidence_ids"]]


def validate(decision, source):
    bucket = decision["bucket"]
    assert resolve_evidence(decision, source) or decision["access_status"] != "live"
    assert len(decision["reason"].split()) <= 40, "Reason exceeds 40 words"
    if bucket in ("clean", "level"):
        assert (decision["location_eligible"], decision["software_qa"], decision["arrangement"]) == ("yes", "yes", "remote")
    assert (bucket == "country") == (decision["location_eligible"] == "no")
''')
scan_fixture.bind(_me)
sys.path.insert(0, str(ROOT / "scan"))

import bodies
import browser_reader
import marks
import places
import report
import review_decisions
import rule_reports
import runlog
import scan_agent as agent
import scan_review
import scan_agent_state as state
import verify

PAGES = json.loads((ROOT / "evals/examples/location_pages.json").read_text())
SECTIONS = {"wrong place": "country", "valid": "valid", "other market": "other_market", "unclear": "unclear"}


class LocationEvals(unittest.TestCase):
    def setUp(self):
        scan_fixture.bind(_me)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.board, google = root / "board.json", root / "google.json"
        self.board.write_text("{}")
        google.write_text("[]")
        for obj, name, value in (
                (report, "BOARD", self.board), (report, "GOOGLE", google), (bodies, "F", root / "bodies.gz"),
                (marks, "F", root / "marks.json"), (review_decisions, "F", root / "reviews.json"),
                (rule_reports, "F", root / "reports.json"), (state, "F", root / "pending.json"),
                (runlog, "F", root / "runs.json"), (runlog, "LOCK", root / ".runs.lock"),
                (report, "main", lambda *_: None), (browser_reader, "ask_ahead", lambda *_: None),
                (browser_reader, "ask_shot", lambda *_: None), (verify, "closure_evidence", lambda *_a, **_k: None),
                (agent, "SKILL", _skill), (agent, "LAUNCHER", _skill / "scripts/classify.py")):
            patch = mock.patch.object(obj, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.before = root / "run" / "before.json"
        self.shared = agent.shared_classifier()

    def found(self, *cases, loc=""):
        """The scan lists the jobs. It saved no place, as happened to most jobs under "Location unclear"."""
        agent.snapshot(self.before)
        board, cache = {}, bodies.load()
        for case in cases:
            board[case["url"]] = dict(company=case["id"], title=case["title"], loc=loc, blocked=[], check=[],
                                      date="2026-12-31", closed="")
            bodies.put(cache, case["url"], dict(url=case["url"], title=case["title"], loc=loc, country="", body=case["page"]))
        self.board.write_text(json.dumps(board))
        bodies.save(cache)

    def undecided(self, source, *_):
        """The reviewer's answer under its rule that a place label alone excludes nothing."""
        recorded = next((case["answer"] for case in PAGES if case.get("answer") and case["url"] == source["job"]["url"]), None)
        if recorded:
            # The real reviewer's answer to this page. The checks after it decide what it may exclude.
            keys = list(self.shared.evidence_registry(source["job"]))[:1]
            return agent.guard_exclusion(source["job"], dict(
                recorded, access_status="live", legal_restriction=False, evidence_ids=keys, category="",
                evidence=[source["job"]["title"]], model=agent.MODEL, effort="high", seconds=1.0, usage={}))
        remote = "remote" in source["job"]["body"][:900].casefold()
        decision = dict(bucket="check", access_status="live", location_eligible="unclear", software_qa="yes",
                        arrangement="remote" if remote else "unclear", legal_restriction=False,
                        reason="Software QA role. No explicit hiring restriction, so the place is unclear.",
                        evidence_ids=list(self.shared.evidence_registry(source["job"]))[:1])
        return dict(decision, category="Worth a glance", evidence=self.shared.resolve_evidence(decision, source),
                    model=agent.MODEL, effort="high", seconds=1.0, usage={})

    def review(self, cases, read=None, classify=None):
        """The review step with Chrome. read(url, times read before) gives the page text or raises."""
        pages, times = {case["url"]: case for case in cases}, {}

        def source(row, *_args, **_kwargs):
            url, case = row["url"], pages[row["url"]]
            times[url] = times.get(url, 0) + 1
            text = read(url, times[url]) if read else case["page"]
            return dict(input_type="evidence", access_status="live", reader="Connected Chrome",
                        read_at="2026-12-31T21:00:00+0000",
                        job=dict(url=url, company=case["id"], title=case["title"], loc="", body=text))
        with mock.patch.object(agent, "browser_source", side_effect=source), \
                mock.patch.object(agent, "classify", side_effect=classify or self.undecided), \
                mock.patch.dict(os.environ, {"JOBKIT_REVIEW_MODE": "agent"}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.result = agent.run(self.before, use_browser=True)
        return times

    def sections(self):
        """{url: the place a person finds the job in the report}."""
        reviews, found = review_decisions.load(), {}
        for row in report.load(dashboard=True, salary=False):
            saved = reviews.get(review_decisions.identity(row["url"])) or {}
            found[row["url"]] = ("awaiting" if row.get("agent_pending") else
                                 saved.get("bucket") if row["bucket"] == "luna_filtered" else
                                 "valid" if row["bucket"] in ("clean", "check", "level")
                                 and saved.get("location_eligible") == "yes" else row["bucket"])
        return found

    def test_each_real_page_lands_in_the_section_its_text_gives(self):
        self.found(*PAGES)
        times = self.review(PAGES)
        found = self.sections()
        for case in PAGES:
            with self.subTest(page=case["id"], why=case["why"]):
                self.assertEqual(found[case["url"]], SECTIONS[case["expected"]])
                self.assertEqual(times[case["url"]], 1)

    def test_a_job_the_board_data_rules_out_still_has_its_page_read(self):
        case = next(case for case in PAGES if case["id"] == "ubiquiti")
        self.found(case, loc="Taipei")
        self.assertEqual(self.review([case]), {case["url"]: 1})
        self.assertEqual(self.sections()[case["url"]], "country")

    def test_reviews_saved_before_the_place_rules_move_with_no_new_page_or_model_call(self):
        # A recorded answer is judged again by the model when its check changes, so it is not part of this.
        pages = [case for case in PAGES if not case.get("answer")]
        self.found(*pages)
        cache = bodies.load()
        old = {}
        for case in pages:
            job = bodies.as_job(case["url"], cache[case["url"]])
            verdict = self.undecided(dict(job=job))
            old[case["url"]] = dict(verdict, fingerprint=review_decisions.fingerprint(job), scan_fingerprints=[],
                                    hard=[], soft=["reviewed: check"], reader="Connected Chrome",
                                    location_page_checked=True, date="2026-12-29",
                                    geography_policy=report.rules.GEOGRAPHY_POLICY,
                                    luna_review_version=agent.signature())
        review_decisions.F.write_text(json.dumps({review_decisions.identity(url): item for url, item in old.items()}))
        mine = pages[0]["url"]
        marks.set_fields(mine, state="wont")
        agent.snapshot(self.before)
        self.assertEqual(self.review(pages), {})
        found = self.sections()
        for case in pages[1:]:
            with self.subTest(page=case["id"], why=case["why"]):
                self.assertEqual(found[case["url"]], SECTIONS[case["expected"]])
        self.assertEqual((marks.load()[mine]["state"], review_decisions.load()[review_decisions.identity(mine)]["bucket"]),
                         ("wont", "check"))

    def test_a_page_that_does_not_open_is_tried_again_then_waits_for_a_person(self):
        opens_late, never = PAGES[0], PAGES[1]
        self.found(opens_late, never)

        def read(url, time):
            if url == never["url"] or time == 1:
                raise browser_reader.UnreadPage("Chrome could not read this posting")
            return opens_late["page"]
        self.assertEqual(self.review([opens_late, never], read), {opens_late["url"]: 2, never["url"]: 2})
        found = self.sections()
        self.assertEqual((found[opens_late["url"]], found[never["url"]]), ("country", "awaiting"))
        row = next(row for row in report.load(dashboard=True, salary=False) if row["url"] == never["url"])
        self.assertIn("could not read this posting", row["agent_pending_reason"])

    def test_a_second_try_replaces_the_first_one_in_the_counts_and_the_failure_list(self):
        late, never = PAGES[0], PAGES[1]
        self.found(late, never)

        def read(url, time):
            if url == never["url"] or time == 1:
                raise browser_reader.UnreadPage("Chrome could not read this posting")
            return late["page"]
        with mock.patch.object(browser_reader, "read_again") as again:
            self.review([late, never], read)
        self.assertEqual({call.args[0]["url"] for call in again.call_args_list}, {late["url"], never["url"]})
        result = self.result
        self.assertEqual((result["reviewed"], result["failed"], result["pending"]), (1, 1, 1))
        self.assertEqual(len(list(self.before.parent.glob("**/failure.json"))), 1)

    def test_a_review_that_had_the_rules_at_its_page_read_is_not_settled_again_from_saved_text(self):
        case = PAGES[0]
        self.found(case)
        self.review([case])
        store = review_decisions.load()
        saved = store[review_decisions.identity(case["url"])]
        self.assertEqual(saved["place_rules"], places.VERSION)
        saved.update(bucket="check", location_eligible="unclear")
        review_decisions.F.write_text(json.dumps(store))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(scan_review.settle_saved(self.shared, self.before.parent / "copy"), [])

    def test_a_page_read_again_counts_before_the_saved_text(self):
        """The board gives less text than the page, and only the page says where the job is."""
        case = dict(PAGES[0], title="QA Engineer", page="Work from anywhere: think flexible within your country, not borderless. " * 20)
        self.found(dict(case, page="Remote-first. Work from anywhere. " * 20), loc="Remote / Japan")
        self.review([case])
        self.assertEqual(self.sections()[case["url"]], "other_market")
        store = review_decisions.load()
        saved = store[review_decisions.identity(case["url"])]
        del saved["market"], saved["place_rules"]
        review_decisions.F.write_text(json.dumps(store))
        self.assertEqual(self.sections()[case["url"]], "unclear")
        with contextlib.redirect_stdout(io.StringIO()):
            scan_review.settle_saved(self.shared, self.before.parent / "copy", {case["url"]: case["page"]})
        self.assertEqual(self.sections()[case["url"]], "other_market")

    def test_a_page_with_no_posting_on_it_waits_for_a_person_and_is_never_location_unclear(self):
        case = PAGES[0]
        self.found(case)

        def partial(source, *_):
            return dict(self.undecided(source), access_status="partial")
        for _ in range(agent.READ_TRIES):
            self.review([case], classify=partial)
            self.assertEqual(self.sections()[case["url"]], "awaiting")

    def test_a_bot_check_is_never_kept_as_the_text_of_a_job(self):
        case = PAGES[0]
        self.found(case)
        cache = bodies.load()
        bodies.put(cache, case["url"], dict(url=case["url"], title="Just a moment...", loc="", country="",
                                            body="Verify you are human by completing the action below."))
        bodies.save(cache)
        self.review([case])
        self.assertIn(case["title"], bodies.load()[case["url"]]["body"])

    def test_an_on_list_place_never_hides_a_restriction_the_posting_states(self):
        base = next(case for case in PAGES if case["id"] == "newsweek")
        locked = dict(base, page=base["page"] + "\nCandidates must reside in Argentina and be authorized to work in Argentina.")
        self.found(locked)
        self.review([locked])
        self.assertIn(self.sections()[base["url"]], ("other_market", "unclear"))


if __name__ == "__main__":
    unittest.main()
