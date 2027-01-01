"""A job that you marked must not come back."""
import base64
import contextlib
import io
import json
import pathlib
import pickle
import re
import shutil
import subprocess
import threading
import time
import unittest
from http.client import HTTPConnection
from unittest import mock

import scan_fixture
from test_report_holes import HolesCase, listing, marks, report, rule_reports, scan_agent_state, serve

WATCHED = list(serve.WATCH)

NODE = shutil.which("node")
UUID = "403b3f43-a48d-4e5b-b22f-521fabd98a0e"
# A small stand-in for the page. Each step of a scenario is a line of JavaScript.
BROWSER = r"""
const fs=require('fs');
const input=JSON.parse(fs.readFileSync(0,'utf8'));
const disk={...input.disk};
const localStorage=new Proxy({
 getItem:k=>k in disk?disk[k]:null,setItem:(k,v)=>{disk[k]=String(v)},removeItem:k=>{delete disk[k]}},
 {ownKeys:()=>Object.keys(disk),getOwnPropertyDescriptor:()=>({enumerable:true,configurable:true})});
function element(){
 const names=new Set();
 return {textContent:'',dataset:{},before(){},appendChild(){},querySelectorAll:()=>[],
  classList:{add:(...n)=>n.forEach(x=>names.add(x)),remove:(...n)=>n.forEach(x=>names.delete(x)),
   contains:n=>names.has(n),toggle:(n,on)=>on?names.add(n):names.delete(n)}};
}
const rows=input.rows.map(r=>Object.assign(element(),{
 dataset:{jobUrl:r.url,state:r.state||'',context:JSON.stringify({company:'c',title:'t',urls:r.urls||[r.url]})},closest:()=>null}));
const events={},wins={},timers=[],sent=[];
const document={body:{dataset:{built:String(input.built)}},createElement:element,
 querySelector:()=>element(),querySelectorAll:s=>s==='.job'?rows:[],
 addEventListener:(n,f)=>(events[n]=events[n]||[]).push(f)};
const window={addEventListener:(n,f)=>{wins[n]=f}};
const says=[];let undo;const say=(m,bad,back)=>{says.push(m);undo=back};
const live=true,applyFilter=()=>{},saveView=()=>{},bumpCount=()=>{},location={reload(){}};
const setTimeout=(f,ms)=>{timers.push({f,ms});return timers.length},clearTimeout=()=>{},setInterval=()=>{};
const fetch=(path,o)=>new Promise((yes,no)=>sent.push({body:JSON.parse(o.body),
 ok:at=>yes({ok:true,status:200,json:async()=>({saved:true,at,item:{url:JSON.parse(o.body).url}})}),
 status:(s,error)=>yes({ok:false,status:s,json:async()=>({error})}),lost:()=>no(new Error('timeout'))}));
const settle=async()=>{for(let i=0;i<20;i++)await new Promise(r=>setImmediate(r))};
const click=(i,state)=>{
 const b={dataset:{mark:state,url:rows[i].dataset.jobUrl},closest:s=>s==='.job'?rows[i]:s.includes('data-mark')?b:null};
 events.click.forEach(f=>f({target:b}));
};
const again=()=>timers.filter(t=>t.f.name==='sendMarks').pop().f();
const hidden=()=>rows.map(r=>r.classList.contains('hidden'));
const states=()=>sent.map(s=>s.body.state);
eval(input.script+`;(async()=>{const log=[];${input.steps};
 process.stdout.write(JSON.stringify({log,disk,says}))})()`);
"""


@unittest.skipUnless(NODE, "the page script tests need node")
class PageTests(unittest.TestCase):
    URL = "https://a.example/1"

    @classmethod
    def setUpClass(cls):
        page = report.render([], "2026-12-31", report.MAIN)
        cls.script = page[page.index("let known=null;"):page.rindex("</script>")]

    def run_page(self, steps, rows=None, built=1000, disk=None):
        done = subprocess.run([NODE, "-e", BROWSER], capture_output=True, text=True, timeout=30, input=json.dumps(dict(
            script=self.script, steps=steps, rows=rows or [dict(url=self.URL)], built=built, disk=disk or {})))
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def saved(self, **mark):
        return {"mark:" + self.URL: json.dumps(dict(state="applied", context={}, id="x", **mark))}

    def test_a_lost_answer_does_not_put_the_job_back_and_the_mark_is_sent_again(self):
        out = self.run_page("""click(0,'applied');await settle();sent[0].lost();await settle();log.push(hidden());
            again();await settle();sent[1].ok(2000);await settle();log.push(hidden(),states())""")
        self.assertEqual(out["log"], [[True], [True], ["applied", "applied"]])
        self.assertEqual(json.loads(out["disk"]["mark:" + self.URL])["saved"], 2000)

    def test_a_server_error_does_not_put_the_job_back(self):
        out = self.run_page("click(0,'wont');await settle();sent[0].status(500,'disk');await settle();log.push(hidden())")
        self.assertEqual(out["log"], [[True]])

    def test_a_refused_mark_puts_the_job_back_with_the_reason(self):
        out = self.run_page("click(0,'wont');await settle();sent[0].status(400,'bad link');await settle();log.push(hidden())")
        self.assertEqual(out["log"], [[False]])
        self.assertIn("bad link", out["says"][-1])
        self.assertEqual(out["disk"], {})

    def test_quick_clicks_are_all_sent_one_after_the_other(self):
        rows = [dict(url=f"https://a.example/{i}") for i in range(12)]
        out = self.run_page("""for(let i=0;i<12;i++)click(i,'applied');await settle();log.push(sent.length);
            for(let i=0;i<12;i++){sent[i].ok(2000);await settle()}log.push(sent.length,hidden().every(Boolean))""", rows)
        self.assertEqual(out["log"], [1, 12, True])

    def test_one_failing_mark_does_not_stop_the_others(self):
        rows = [dict(url="https://a.example/1"), dict(url="https://a.example/2")]
        out = self.run_page("""click(0,'applied');click(1,'wont');await settle();sent[0].lost();await settle();
            sent[1].ok(2000);await settle();log.push(states())""", rows)
        self.assertEqual(out["log"], [["applied", "wont"]])

    def test_an_unsaved_mark_is_sent_when_the_page_opens_again(self):
        out = self.run_page("await settle();log.push(hidden(),states())", disk=self.saved())
        self.assertEqual(out["log"], [[True], ["applied"]])

    def test_a_report_built_before_the_save_does_not_show_the_job(self):
        for built, hidden in ((1000, True), (2000, True), (2001, False)):
            with self.subTest(built=built):
                out = self.run_page("await settle();log.push(hidden(),states())", built=built, disk=self.saved(saved=2000))
                self.assertEqual(out["log"], [[hidden], []])
                self.assertEqual(bool(out["disk"]), hidden)

    def test_the_job_stays_hidden_when_another_link_leads_its_group(self):
        rows = [dict(url="https://a.example/9", urls=["https://a.example/9", self.URL])]
        out = self.run_page("await settle();log.push(hidden())", rows, disk=self.saved(saved=2000))
        self.assertEqual(out["log"], [[True]])

    def test_the_last_click_on_a_job_wins(self):
        rows = [dict(url=self.URL), dict(url=self.URL, state="applied")]
        out = self.run_page("""click(0,'applied');await settle();rows[1].classList.remove('going','hidden');click(1,'');
            await settle();sent[0].ok(2000);await settle();sent[1].ok(2001);await settle();log.push(states())""", rows)
        self.assertEqual(out["log"], [["applied", ""]])
        self.assertEqual(json.loads(out["disk"]["mark:" + self.URL])["state"], "")

    WRONG = ("const box={dataset:{},value:'US only',classList:element().classList};"
             "const form={dataset:{url:rows[0].dataset.jobUrl,context:'{}'},classList:element().classList,"
             "closest:()=>rows[0],querySelector:()=>box};rows[0].querySelector=()=>Object.assign(element(),{querySelector:()=>box});"
             "sendFeedback(form);await settle();")

    def test_a_wrong_report_is_sent_again_after_an_error(self):
        out = self.run_page(self.WRONG + "sent[0].status(500,'busy');await settle();log.push(hidden(),reports.size);"
                            "timers.filter(t=>t.f.name==='sendReports').pop().f();await settle();"
                            "log.push(sent[1].body.key===sent[0].body.key,sent[1].body.note);"
                            "sent[1].ok(1);await settle();log.push(hidden(),reports.size)")
        self.assertEqual(out["log"], [[True], 1, True, "US only", [True], 0])
        self.assertEqual(out["disk"], {})

    def test_a_refused_wrong_report_puts_the_job_back_with_its_text(self):
        out = self.run_page(self.WRONG + "box.value='';sent[0].status(400,'say what is wrong');await settle();"
                            "log.push(hidden(),box.value,reports.size)")
        self.assertEqual(out["log"], [[False], "US only", 0])

    def test_an_unsent_wrong_report_is_sent_when_the_page_opens_again(self):
        out = self.run_page("await settle();log.push(hidden(),sent[0].body.note)", disk={
            "wrong:" + self.URL: json.dumps(dict(note="US only", context={}, key="k"))})
        self.assertEqual(out["log"], [[True], "US only"])

    def test_undo_shows_the_job_again_and_saves_that(self):
        out = self.run_page("click(0,'wont');await settle();sent[0].ok(5);await settle();log.push(hidden());"
                            "undo();await settle();log.push(hidden(),states(),sent[1].body.undo===sent[0].body.id);"
                            "sent[1].ok(9);await settle();log.push(hidden(),!!undo)")
        self.assertEqual(out["log"], [[True], [False], ["wont", ""], True, [False], False])

    def test_the_page_says_when_it_sends_a_click_again(self):
        out = self.run_page("click(0,'wont');await settle();sent[0].lost();await settle();again();await settle();"
                            "log.push(...sent.map(s=>s.body.again),sent[0].body.id===sent[1].body.id)")
        self.assertEqual(out["log"], [False, True, True])

    def test_a_refused_undo_hides_the_job_again(self):
        out = self.run_page("click(0,'wont');await settle();sent[0].ok(5);await settle();undo();await settle();"
                            "sent[1].status(400,'too old');await settle();log.push(hidden(),says.pop())")
        self.assertEqual(out["log"], [[True], "too old"])

    def test_undo_works_after_another_tab_dropped_the_saved_mark(self):
        out = self.run_page("click(0,'wont');await settle();sent[0].ok(5);await settle();"
                            f"wins.storage({{key:'mark:{self.URL}',newValue:null}});"
                            "undo();await settle();log.push(hidden(),states())")
        self.assertEqual(out["log"], [[False], ["wont", ""]])

    def test_a_mark_in_another_tab_hides_the_job_here(self):
        out = self.run_page("wins.storage({key:'mark:'+rows[0].dataset.jobUrl,newValue:"
                            "JSON.stringify({state:'wont',context:{},id:'y',saved:2000})});log.push(hidden())")
        self.assertEqual(out["log"], [[True]])


    OTHER_TAB = "const tab=(state,more)=>wins.storage({key:'mark:'+rows[0].dataset.jobUrl,newValue:state===null?null:" \
                "JSON.stringify({state,context:{},id:state+'1',...more})});"

    def test_another_tab_that_closes_leaves_its_mark_to_this_one(self):
        out = self.run_page(self.OTHER_TAB + "tab('wont');again();await settle();log.push(hidden(),states())")
        self.assertEqual(out["log"], [[True], ["wont"]])

    def test_a_refusal_or_a_reopen_in_another_tab_shows_the_job_here(self):
        out = self.run_page(self.OTHER_TAB + "tab('wont');tab(null);log.push(hidden());"
                            "tab('wont',{saved:2000});tab('',{saved:2001});log.push(hidden())")
        self.assertEqual(out["log"], [[False], [False]])

    def test_a_newer_page_in_another_tab_does_not_show_the_job_here(self):
        out = self.run_page(self.OTHER_TAB + "tab('wont',{saved:2000});tab(null);log.push(hidden())")
        self.assertEqual(out["log"], [[True]])


class SameJobTests(HolesCase):
    def test_every_link_to_one_posting_is_one_job(self):
        gupy = base64.urlsafe_b64encode(b'{"jobId":13000167,"source":"gupy_portal"}').decode().rstrip("=")
        for same in (
                ("https://acme.gupy.io/jobs/13000167", f"https://acme.gupy.io/job/{gupy}=?jobBoardSource=x"),
                ("https://boards.greenhouse.io/acme/jobs/6146737004", "https://acme.example/careers?gh_jid=6146737004",
                 "https://boards.greenhouse.io/embed/job_app?for=acme&token=6146737004"),
                (f"https://jobs.ashbyhq.com/acme/{UUID}", f"https://jobs.ashbyhq.com/{UUID[::-1]}/{UUID}/application"),
                (f"https://ats.rippling.com/acme/jobs/{UUID}", f"https://ats.rippling.com/en-GB/acme/jobs/{UUID}"),
                ("https://acme.wd3.myworkdayjobs.com/en-US/Jobs/job/SDET-1_R-54961",
                 "https://acme.wd3.myworkdayjobs.com/jobs/job/Lisbon/SDET-1_r-54961"),
                ("https://www.linkedin.com/jobs/view/4487026087", "https://pt.linkedin.com/jobs/view/qa-at-acme-4487026087/")):
            self.assertEqual(len({report.job_identity(u) for u in same}), 1, same)

    def test_other_postings_stay_apart(self):
        for a, b in (("https://acme.gupy.io/jobs/1", "https://acme.gupy.io/jobs/2"),
                     ("https://acme.gupy.io/jobs/1", "https://other.gupy.io/jobs/1"),
                     ("https://acme.gupy.io/job/abc", "https://acme.gupy.io/job/abd"),
                     ("https://a.wd3.myworkdayjobs.com/J/job/QA_R-1", "https://a.wd3.myworkdayjobs.com/J/job/QA_R-2"),
                     ("https://a.wd3.myworkdayjobs.com/J/job/QA_JR_1001", "https://a.wd3.myworkdayjobs.com/J/job/Data_R_1001"),
                     ("https://a.wd3.myworkdayjobs.com/J/job/QA_REQ_2025_0012", "https://a.wd3.myworkdayjobs.com/J/job/SDET_REQ_2026_0012"),
                     ("https://a.wd3.myworkdayjobs.com/J/job/QA_R-1", "https://b.wd3.myworkdayjobs.com/J/job/QA_R-1")):
            self.assertNotEqual(report.job_identity(a), report.job_identity(b))

    def test_a_wont_holds_for_the_other_link_with_another_title(self):
        board, site = "https://boards.greenhouse.io/acme/jobs/6146737004", "https://acme.example/jobs?gh_jid=6146737004"
        self.write_board({board: listing(), site: listing(title="Careers at Acme")})
        serve.set_mark(board, context=dict(company="circle", title="Senior Quality Engineer", state="", urls=[board]), state="wont")
        self.assertEqual({r["state"] for r in report.load()}, {"wont"})

    def test_the_newest_review_of_one_link_decides_and_yours_always_wins(self):
        old, new = (f"https://jobs.ashbyhq.com/{name}/{UUID}" for name in ("acme", "Acme"))
        closed = dict(verdict="", state="luna_filtered", note="Closed", date="2026-10-19")
        glance = dict(verdict="", state="", note="Worth a glance", date="2026-12-16")
        self.assertEqual("", report.marks_finder({old: closed, new: glance})(new)["state"])
        newer_filter = {old: dict(closed, date="2026-12-20"), new: glance}
        self.assertEqual("luna_filtered", report.marks_finder(newer_filter)(new)["state"])
        yours = {old: dict(closed, state="wont"), new: glance}
        self.assertEqual("wont", report.marks_finder(yours)(new)["state"])

    def test_a_newer_review_ends_an_older_filter_when_the_board_goes_back_to_the_old_spelling(self):
        old, new = (f"https://jobs.ashbyhq.com/{name}/{UUID}" for name in ("acme", "Acme"))
        self.write_board({new: listing(closed="2026-12-20"), old: listing()})
        marks.save({old: dict(verdict="", state="luna_filtered", note="Wrong country", date="2026-10-19"),
                    new: dict(verdict="", state="", note="Worth a glance", date="2026-12-16")})
        self.assertEqual([(r["url"], r["state"], r["bucket"]) for r in report.load(dashboard=True)], [(old, "", "clean")])

    def test_a_rating_does_not_bring_back_a_filtered_job(self):
        old, new = (f"https://jobs.ashbyhq.com/{name}/{UUID}" for name in ("acme", "Acme"))
        self.write_board({old: listing(closed="2026-12-20"), new: listing()})
        marks.save({old: dict(verdict="", state="luna_filtered", note="Wrong country", date="2026-10-19")})
        marks.set_fields(new, verdict="bad", note="pays too little")
        self.assertEqual([(r["url"], r["state"]) for r in report.load(dashboard=True)], [(new, "luna_filtered")])
        marks.set_fields(new, by_review=True, note="Worth a glance")
        self.assertEqual([(r["url"], r["state"]) for r in report.load(dashboard=True)], [(new, "")])

    def test_a_filter_verdict_on_another_link_does_not_hide_the_job(self):
        board, site = "https://boards.greenhouse.io/acme/jobs/6146737004", "https://acme.example/jobs?gh_jid=6146737004"
        self.write_board({board: listing(), site: listing()})
        marks.set_fields(site, state="luna_filtered")
        self.assertEqual([(r["url"], r["state"]) for r in report.load(dashboard=True)], [(board, "")])

    def test_a_new_link_on_the_board_keeps_the_open_job_on_the_page(self):
        scan = scan_fixture.load("scan")
        today = report.datetime.date.today().isoformat()
        job = dict(listing(company="acme"), src="greenhouse")
        for old, new in (
                ("https://boards.greenhouse.io/acme/jobs/6146737004", "https://job-boards.greenhouse.io/acme/jobs/6146737004"),
                ("https://acme.example/jobs?gh_jid=6146737004", "https://acme.example/careers/open-roles?gh_jid=6146737004")):
            seen = {old: {**job, "last_seen": "2026-12-25"}, new: {**job, "last_seen": today}}
            self.assertEqual(scan.close_missing(seen, {("greenhouse", "acme")}, today), ([old], []))
            self.write_board(seen)
            self.assertEqual([(r["url"], r["bucket"], r["variants"]) for r in report.load(dashboard=True)],
                             [(new, "clean", [old])])
            for state in ("wont", "applied"):
                with self.subTest(new=new, state=state):
                    marks.F.unlink(missing_ok=True)
                    marks.set_fields(old, state=state)
                    self.assertEqual([r["state"] for r in report.load(dashboard=True)], [state])
            marks.F.unlink()

    def test_a_link_from_a_search_does_not_open_a_job_that_its_board_closed(self):
        board, found = "https://boards.greenhouse.io/acme/jobs/6146737004", "https://acme.example/jobs?gh_jid=6146737004"
        self.write_board({board: listing(company="acme", closed="2026-12-30")})
        self.google.write_text(json.dumps([dict(
            url=found, company="acme", title="Senior Quality Engineer", bucket="clean", hard=[], soft=[], first_seen="2026-12-01")]))
        self.assertEqual([(r["url"], r["bucket"]) for r in report.load(dashboard=True)], [(board, "closed")])

    def test_an_application_holds_when_the_company_name_is_spelled_with_spaces(self):
        self.write_board({"https://a.example/1": listing(company="Torc Robotics"),
                          "https://b.example/2": listing(company="torcrobotics")})
        ad = dict(title="Senior Quality Engineer", loc="", body=" ".join(f"word{i}" for i in range(80)))
        report.bodies.load.return_value = {"https://a.example/1": ad, "https://b.example/2": ad}
        marks.set_fields("https://a.example/1", row=dict(company="Torc Robotics", title="Senior Quality Engineer"), state="applied")
        self.assertEqual({r["state"] for r in report.load()}, {"applied"})


class SaveTests(HolesCase):
    URL = "https://a.example/1"

    def test_a_job_without_a_title_can_be_marked_applied(self):
        serve.set_mark(self.URL, context=dict(company="circle", title="", state="", urls=[self.URL]), state="applied")
        self.assertEqual(marks.load()[self.URL]["state"], "applied")

    def test_a_review_does_not_replace_your_mark(self):
        marks.set_fields(self.URL, state="wont")
        marks.set_fields(self.URL, by_review=True, state="luna_filtered", note="excluded")
        self.assertEqual((marks.load()[self.URL]["state"], marks.load()[self.URL]["note"]), ("wont", ""))

    def test_a_file_that_cannot_be_read_now_does_not_lose_the_other_marks(self):
        marks.set_fields(self.URL, state="wont")
        real, reads = pathlib.Path.read_text, []

        def busy_at_first(path, *args, **options):
            reads.append(path)
            if len(reads) <= 2:
                raise OSError("busy")
            return real(path, *args, **options)

        with mock.patch.object(pathlib.Path, "read_text", busy_at_first), self.assertRaises(OSError):
            marks.set_fields("https://a.example/2", state="wont")
        self.assertEqual(marks.load()[self.URL]["state"], "wont")

    def test_a_late_mark_does_not_replace_a_newer_decision(self):
        context = dict(company="circle", title="QA", state="", urls=[self.URL])
        marks.set_fields(self.URL, row=context, state="applied")
        serve.set_mark(self.URL, context=context, at=marks.now() - 60000, state="wont")
        self.assertEqual(marks.load()[self.URL]["state"], "applied")
        serve.set_mark(self.URL, context={**context, "state": "applied"}, at=marks.now() + 1, state="")
        self.assertEqual(marks.load()[self.URL]["state"], "")

    def test_a_late_mark_does_not_replace_a_newer_decision_on_another_link(self):
        urls = [self.URL, "https://a.example/2"]
        context = dict(company="circle", title="QA", state="applied", urls=urls)
        marks.set_fields(urls[1], row=context, state="applied")
        serve.set_mark(urls[0], context=context, at=marks.now() - 60000, state="")
        self.assertEqual(marks.load()[urls[1]]["state"], "applied")

    def test_a_retry_after_half_a_save_marks_the_other_links(self):
        urls = [self.URL, "https://a.example/2"]
        context, clicked = dict(company="circle", title="QA", state="", urls=urls), marks.now()
        marks.set_fields(urls[0], row=context, at=clicked, state="wont")
        serve.set_mark(urls[0], context=context, at=clicked - 1, state="wont")
        self.assertEqual([marks.load()[u]["state"] for u in urls], ["wont", "wont"])

    def test_the_age_of_a_click_reaches_the_save(self):
        save = mock.Mock()
        self.post(dict(url=self.URL, state="wont", age=60000), save)
        self.assertAlmostEqual(save.call_args.kwargs["at"], marks.now() - 60000, delta=5000)

    def test_reopening_a_job_without_a_company_leaves_the_others(self):
        urls = ["https://a.example/1", "https://b.example/2"]
        for url in urls:
            serve.set_mark(url, context=dict(company="?", title="QA", state="", urls=[url]), state="applied")
        serve.set_mark(urls[0], context=dict(company="?", title="QA", state="applied", urls=urls[:1]), state="")
        self.assertEqual([marks.load()[u]["state"] for u in urls], ["", "applied"])

    def post(self, body, save=None):
        server = serve.Server(("127.0.0.1", 0), serve.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with mock.patch.object(serve, "schedule_rebuild"), mock.patch.object(serve.Handler, "log_message"), \
                mock.patch.object(serve, "set_mark", save or serve.set_mark):
            link = HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            self.addCleanup(link.close)
            link.request("POST", "/mark", json.dumps(body))
            answer = link.getresponse()
            return answer.status, json.loads(answer.read())

    def test_the_answer_says_when_the_mark_was_saved(self):
        before = time.time_ns() // 10**6
        status, body = self.post(dict(url=self.URL, state="wont", context=dict(
            company="circle", title="QA", state="", urls=[self.URL] + [f"https://a.example/{'x' * 90}{i}" for i in range(400)])))
        self.assertEqual((status, body["saved"]), (200, True))
        self.assertGreaterEqual(body["at"], before)

    def test_a_disk_error_asks_the_page_to_try_again(self):
        status, _ = self.post(dict(url=self.URL, state="wont"), mock.Mock(side_effect=OSError("disk")))
        self.assertEqual(status, 500)


class ClickTests(HolesCase):
    """A click saves the mark and moves the job. The next page load needs no build."""

    def setUp(self):
        super().setUp()
        for name in ("OUT", "OUT_NO", "OUT_SALARY", "ROWS"):
            self.patch(report, name, self.root / f"{name}.html")
        for name, file in (("PAGE", report.OUT), ("ASIDE", report.OUT_NO), ("SALARY", report.OUT_SALARY),
                           ("ROWS", report.ROWS), ("WATCH", [self.board, self.google])):
            self.patch(serve, name, file)
        self.patch(serve, "_pages", {})
        self.patch(report.runlog, "record", mock.Mock())
        text = {"title": "SDET", "loc": "Remote", "body": "The same long text of one posting."}
        report.bodies.load.return_value = {
            "https://a.example/1": text, "https://b.example/9": text,
            "https://c.example/3": dict(text, loc="Berlin")}
        self.write_board({
            "https://a.example/1": listing(title="SDET"),
            "https://b.example/9": listing(title="SDET"),
            "https://c.example/3": listing(title="SDET", check=["Location unclear"]),
            "https://a.example/4": listing(title="QA Lead"),
            "https://a.example/5": listing(title="QA Lead", company="other", blocked=["US only"]),
            "https://boards.greenhouse.io/x/jobs/600": listing(title="QA Engineer", company="x"),
            "https://a.example/careers?gh_jid=600": listing(title="QA Engineer II", company="x"),
            "https://a.example/7": listing(title="Tester", company="gone", closed="2026-12-01")})
        self.urls = list(json.loads(self.board.read_text()))
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        report.main()
        self.patch(serve, "build_report", mock.Mock(side_effect=AssertionError("a click started a build")))

    def place(self, url):
        """The page and the section that show this job."""
        found = []
        for which in (serve.PAGE, serve.ASIDE):
            for section in serve.page(which).decode().split('<details id="')[1:]:
                if f'data-job-url="{url}"' in section:
                    found.append((which.name, section[:section.index('"')]))
        return found

    def click(self, url, state):
        row = next(r for r in report.load(dashboard=True) if report.job_identity(r["url"]) == report.job_identity(url))
        serve.set_mark(url, state=state, context=dict(
            company=row["company"], title=row["title"], state=row["state"], urls=[url]))

    def test_a_marked_job_moves_and_a_reopened_job_goes_back(self):
        url = "https://a.example/4"
        before = self.place(url)
        self.assertEqual(before, [("OUT.html", "clean")])
        for state in ("wont", "applied"):
            self.click(url, state)
            self.assertEqual(self.place(url), [("OUT_NO.html", "handled")])
            self.click(url, "")
            self.assertEqual(self.place(url), before)

    def test_a_job_that_was_marked_before_the_build_can_be_reopened(self):
        url = "https://a.example/4"
        before = self.place(url)
        self.click(url, "wont")
        with mock.patch.object(serve, "build_report", report.main):
            serve.build_report()
        self.assertEqual(self.place(url), [("OUT_NO.html", "handled")])
        self.click(url, "")
        self.assertEqual(self.place(url), before)

    def test_every_click_gives_the_lists_of_a_full_build(self):
        first = pickle.loads(report.ROWS.read_bytes())
        for url in self.urls:
            for states in (("wont",), ("applied",), ("wont", ""), ("applied", ""), ("applied", "wont")):
                marks.F.unlink(missing_ok=True)
                for state in states:
                    self.click(url, state)
                quick = report.current_rows(first, marks.read(), [])
                full = report.load(dashboard=True)
                self.assertEqual(*[sorted((report.job_identity(r["url"]), r["bucket"], r["state"],
                                           bool(r.get("application_warning"))) for r in rows)
                                   for rows in (quick, full)], (url, states))

    def test_the_warning_goes_away_with_the_application(self):
        self.write_board({"https://a.example/4": listing(title="QA Lead"), "https://a.example/8": listing(title="SDET")})
        for state in ("", "wont"):
            marks.F.unlink(missing_ok=True)
            self.click("https://a.example/4", "applied")
            report.main()
            self.assertEqual(self.place("https://a.example/8"), [("OUT.html", "check")])
            self.click("https://a.example/4", state)
            self.assertEqual(self.place("https://a.example/8"), [("OUT.html", "clean")])

    def test_the_warning_names_the_newest_application(self):
        urls = [f"https://a.example/{i}" for i in (4, 5, 6)]
        self.write_board({u: listing(title=title) for u, title in zip(urls, ("QA Lead", "SDET", "QA Architect"))})
        self.click(urls[0], "applied")
        report.main()
        self.click(urls[1], "applied")
        self.click(urls[0], "")
        built = report.pickle.loads(report.ROWS.read_bytes())
        for rows in (report.current_rows(built, marks.load(), []), report.load(dashboard=True)):
            found = {r["url"]: (r.get("application_warning") or {}).get("url") for r in rows}
            self.assertEqual(found, {urls[0]: urls[1], urls[1]: None, urls[2]: urls[1]})

    def test_a_note_from_the_terminal_shows_without_a_build(self):
        marks.set_fields("https://a.example/4", verdict="bad", note="pays too little")
        page = serve.page(serve.PAGE).decode()
        self.assertIn("pays too little", page)
        self.assertIn('data-mark="bad"', page)

    def test_a_reported_job_moves_without_a_build(self):
        url = "https://a.example/4"
        before = self.place(url)
        rule_reports.load.return_value = [dict(url=url, note="hiring in India only", open=True)]
        serve._pages.clear()
        self.assertEqual(self.place(url), [("OUT.html", "reported")])
        self.assertIn("hiring in India only", serve.page(serve.PAGE).decode())
        rule_reports.load.return_value = []
        serve._pages.clear()
        self.assertEqual(self.place(url), before)

    def test_a_reported_job_leaves_awaiting_review(self):
        url = "https://a.example/4"
        scan_agent_state.F.write_text(json.dumps({url: {"stage": "review"}}))
        report.main()
        self.assertEqual(self.place(url), [("OUT.html", "awaiting")])
        rule_reports.load.return_value = [dict(url=url, note="hiring in India only", open=True)]
        serve._pages.clear()
        self.assertEqual(self.place(url), [("OUT.html", "reported")])
        report.main()
        serve._pages.clear()
        self.assertEqual(self.place(url), [("OUT.html", "reported")])

    def test_the_page_is_newer_than_the_marks_on_it(self):
        self.click("https://a.example/4", "wont")
        built = int(re.search(r'data-built="(\d+)"', serve.page(serve.PAGE).decode())[1])
        self.assertGreaterEqual(built, marks.F.stat().st_mtime_ns // 10**6)

    def test_an_unreadable_file_gives_the_last_built_page(self):
        serve.ROWS.write_bytes(b"damaged")
        with mock.patch.object(serve.traceback, "print_exc"):
            self.assertEqual(serve.page(serve.PAGE), serve.PAGE.read_bytes())

    def test_the_files_of_your_clicks_start_no_build(self):
        names = {f.name for f in WATCHED}
        self.assertFalse(names & {"feedback.json", "rule-reports.json"})
        self.assertIn("board-seen.json", names)


class BuildTests(HolesCase):
    def setUp(self):
        super().setUp()
        for name in ("OUT", "OUT_NO", "OUT_SALARY", "ROWS"):
            patch = mock.patch.object(report, name, self.root / f"{name}.html")
            patch.start()
            self.addCleanup(patch.stop)

    def test_marks_that_cannot_be_read_stop_the_build(self):
        report.OUT.write_text("the last good page")
        with mock.patch.object(marks, "read", side_effect=OSError("busy")), self.assertRaises(OSError):
            report.main()
        self.assertEqual(report.OUT.read_text(), "the last good page")

    def test_two_builds_do_not_run_at_the_same_time(self):
        running, most = [], []

        def build():
            running.append(1)
            most.append(len(running))
            time.sleep(0.05)
            running.pop()

        with mock.patch.object(report, "build", build):
            threads = [threading.Thread(target=report.main) for _ in range(3)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        self.assertEqual(most, [1, 1, 1])


if __name__ == "__main__":
    unittest.main()
