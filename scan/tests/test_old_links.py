"""Old links leave the saved data. Your own decisions never do."""
import datetime
import gzip
import json
import sys
import unittest
from unittest import mock

import scan_fixture

marks, report, bodies, review_decisions, rule_reports, scan_agent_state, old_links = scan_fixture.load(
    'marks', 'report', 'bodies', 'review_decisions', 'rule_reports', 'scan_agent_state', 'old_links')

TODAY = datetime.date(2026, 12, 31)
OLD, EDGE, NEW = '2026-11-30', '2026-12-01', '2026-12-20'


def link(name):
    return f'https://jobs.lever.co/acme/{name}'


def mark(date=OLD, **fields):
    return dict(dict(verdict='', state='luna_filtered', note='', date=date), **fields)


def row(date=OLD, **fields):
    return dict(dict(title='Senior QA Engineer', company='acme', src='lever', loc='Remote', date=date,
                     last_seen=OLD, blocked=[], check=[]), **fields)


class OldLinks(unittest.TestCase):
    def setUp(self):
        folder = report.BOARD.parent
        for path in folder.rglob('*'):
            if path.is_file():
                path.unlink()
        # Imports inside the scanner must find the modules loaded above, not your own profile.
        for patch in (mock.patch.object(old_links, 'DAYS', 30),
                      mock.patch.dict(sys.modules, config=report.config, report=report, bodies=bodies)):
            patch.start()
            self.addCleanup(patch.stop)

    def save(self, found, board=None, google=()):
        marks.F.write_text(json.dumps(found))
        report.BOARD.write_text(json.dumps(board if board is not None else {url: row() for url in found}))
        report.GOOGLE.write_text(json.dumps(list(google)))

    def old(self):
        return old_links.remove(TODAY)

    def test_only_links_past_the_limit_go(self):
        self.save({link('old'): mark(), link('edge'): mark(EDGE), link('new'): mark(NEW)})
        self.assertEqual({link('old')}, self.old())

    def test_your_decisions_and_ratings_stay(self):
        self.save({link('applied'): mark(state='applied'), link('wont'): mark(state='wont'),
                   link('good'): mark(state='', verdict='good'), link('bad'): mark(verdict='bad'),
                   link('reopened'): mark(state='', application=dict(company='acme', title='QA', date=OLD)),
                   link('none'): mark(state='')})
        self.assertEqual({link('none')}, self.old())

    def test_another_link_of_a_job_you_decided_on_stays(self):
        self.save({'https://boards.greenhouse.io/acme/jobs/1234567': mark(state='applied'),
                   'https://job-boards.greenhouse.io/acme/jobs/1234567': mark()})
        self.assertEqual(set(), self.old())

    def test_an_old_mark_stays_while_another_link_of_the_job_is_newer(self):
        old, newer = 'https://boards.greenhouse.io/acme/jobs/1234567', 'https://job-boards.greenhouse.io/acme/jobs/1234567'
        self.save({old: mark()}, board={old: row(), newer: row(NEW)})
        self.assertEqual(set(), self.old())

    def test_a_reported_or_waiting_job_stays(self):
        self.save({link('reported'): mark(), link('waiting'): mark(), link('other'): mark()})
        rule_reports.save([dict(url=link('reported'), open=False)])
        scan_agent_state.save({link('waiting'): dict(url=link('waiting'))})
        self.assertEqual({link('other')}, self.old())

    def test_a_job_of_a_daily_list_stays(self):
        self.save({link('listed'): mark()}, board={})
        sources = report.HERE / 'sources'
        sources.mkdir(exist_ok=True)
        (sources / 'gupy.json').write_text(json.dumps({link('listed'): dict(first_seen=OLD)}))
        self.assertEqual(set(), self.old())

    def test_a_link_without_a_mark_goes_by_the_day_it_was_found(self):
        self.save({}, board={link('old'): row(), link('new'): row(NEW)},
                  google=[dict(url=link('google'), first_seen=OLD, closed=OLD)])
        self.assertEqual({link('old'), link('google')}, self.old())

    def test_jobs_that_can_come_back_go_a_few_at_a_time_oldest_first(self):
        dates = ['2026-10-03', '2026-10-01', '2026-10-02']
        found = {link(f'open{n}'): mark(day) for n, day in enumerate(dates)}
        board = {url: row(last_seen=str(TODAY)) for url in found}
        found[link('closed')], board[link('closed')] = mark(), row(closed=OLD, last_seen=str(TODAY))
        self.save(found, board)
        with mock.patch.object(old_links, 'RETURNING', 2):
            self.assertEqual({link('closed'), link('open1'), link('open2')}, self.old())

    def test_the_links_of_one_job_wait_together(self):
        mark_link, board_link = 'https://boards.greenhouse.io/acme/jobs/1234567', 'https://job-boards.greenhouse.io/acme/jobs/1234567'
        self.save({mark_link: mark()}, board={mark_link: row(), board_link: row(last_seen=str(TODAY))})
        with mock.patch.object(old_links, 'RETURNING', 0):
            self.assertEqual(set(), self.old())
        self.assertEqual({mark_link, board_link}, self.old())

    def test_a_count_changes_nothing(self):
        self.save({link('old'): mark()})
        before = {path: path.read_bytes() for path in report.BOARD.parent.rglob('*') if path.is_file()}
        self.old()
        self.assertEqual(before, {path: path.read_bytes() for path in before})

    def fill(self):
        self.save({link('old'): mark(), link('mine'): mark(state='wont')},
                  google=[dict(url=link('old'), first_seen=OLD), dict(url=link('mine'), first_seen=OLD)])
        review_decisions.F.write_text(json.dumps(
            {review_decisions.identity(link(name)): dict(bucket='country') for name in ('old', 'mine')}))
        bodies.save({link(name): dict(title='QA', body='text') for name in ('old', 'mine')})

    def test_apply_removes_the_link_everywhere_and_keeps_a_copy(self):
        self.fill()
        with mock.patch.object(report, 'main'):
            old_links.remove(TODAY, apply=True)
        self.assertEqual({link('mine')}, set(marks.read()))
        self.assertEqual({link('mine')}, set(json.loads(report.BOARD.read_text())))
        self.assertEqual([link('mine')], [item['url'] for item in json.loads(report.GOOGLE.read_text())])
        self.assertEqual({review_decisions.identity(link('mine'))}, set(review_decisions.load()))
        self.assertEqual({link('mine')}, set(bodies.load()))
        copy, = old_links.COPIES.glob('*.json.gz')
        saved = json.loads(gzip.decompress(copy.read_bytes()))
        self.assertEqual([link('old')], list(saved['marks']))
        self.assertEqual([link('old')], list(saved['texts']))

    def test_the_page_is_built_before_the_mark_goes(self):
        self.fill()
        seen = {}

        def build():
            seen.update(marks=set(marks.read()), board=set(json.loads(report.BOARD.read_text())))
        with mock.patch.object(report, 'main', side_effect=build):
            old_links.remove(TODAY, apply=True)
        self.assertEqual(dict(marks={link('old'), link('mine')}, board={link('mine')}), seen)

    def everywhere(self, url):
        return dict(mark=url in marks.read(), board=url in json.loads(report.BOARD.read_text()),
                    google=url in [item['url'] for item in json.loads(report.GOOGLE.read_text())],
                    review=review_decisions.identity(url) in review_decisions.load(), text=url in bodies.load())

    def during(self, act):
        calls = []

        def build():
            calls.append(1)
            if len(calls) == 1:
                act()
        with mock.patch.object(report, 'main', side_effect=build):
            old_links.remove(TODAY, apply=True)
        return len(calls)

    def test_a_job_you_click_during_the_cleanup_gets_its_records_back(self):
        self.fill()
        before = [path.read_text() for path in (review_decisions.F,)], bodies.load()
        builds = self.during(lambda: marks.set_fields(link('old'), row=dict(company='acme', title='QA'), state='applied'))
        self.assertEqual('applied', marks.read()[link('old')]['state'])
        self.assertEqual(dict(mark=True, board=True, google=True, review=True, text=True), self.everywhere(link('old')))
        self.assertEqual(before[1], bodies.load())
        self.assertEqual(2, builds)

    def test_a_job_you_reopen_or_report_during_the_cleanup_stays(self):
        for act in (lambda: marks.set_fields(link('old'), state=''),
                    lambda: rule_reports.add(link('old'), 'country')):
            self.setUp()
            self.fill()
            self.during(act)
            self.assertEqual({True}, set(self.everywhere(link('old')).values()))

    def test_a_damaged_file_stops_the_cleanup_before_any_write(self):
        sources = report.HERE / 'sources'
        sources.mkdir(exist_ok=True)
        for path in (marks.F, rule_reports.F, scan_agent_state.F, review_decisions.F, bodies.F, report.BOARD,
                     report.GOOGLE, sources / 'gupy.json'):
            with self.subTest(path.name):
                self.setUp()
                self.fill()
                path.write_bytes(b'{"cut')
                before = {file: file.read_bytes() for file in report.HERE.rglob('*') if file.is_file()}
                with self.assertRaises((ValueError, OSError)), mock.patch.object(report, 'main'):
                    old_links.remove(TODAY, apply=True)
                self.assertEqual(before, {file: file.read_bytes() for file in report.HERE.rglob('*') if file.is_file()})

    def test_one_bad_mark_stops_the_cleanup(self):
        self.fill()
        marks.F.write_text(json.dumps({**json.loads(marks.F.read_text()), link('bad'): None}))
        with self.assertRaises(ValueError):
            old_links.remove(TODAY, apply=True)
        self.assertEqual({link('old'), link('mine')}, set(json.loads(report.BOARD.read_text())))

    def test_a_click_is_kept_when_the_page_build_fails(self):
        self.fill()

        def build():
            marks.set_fields(link('old'), row=dict(company='acme', title='QA'), state='wont')
            raise OSError('no space')
        with mock.patch.object(report, 'main', side_effect=build), self.assertRaises(OSError):
            old_links.remove(TODAY, apply=True)
        self.assertEqual({True}, set(self.everywhere(link('old')).values()))
        self.assertEqual({link('old'), link('mine')}, set(marks.read()))

    def test_a_click_is_kept_when_the_cleanup_is_killed(self):
        for moment in ('build', 'put back'):
            with self.subTest(moment):
                self.setUp()
                self.fill()
                texts = bodies.load()

                def build():
                    marks.set_fields(link('old'), row=dict(company='acme', title='QA'), state='wont')
                    if moment == 'build':
                        raise KeyboardInterrupt
                stop = mock.patch.object(old_links, 'put_back', side_effect=KeyboardInterrupt if moment != 'build' else None)
                with mock.patch.object(report, 'main', side_effect=build), stop, self.assertRaises(KeyboardInterrupt):
                    old_links.remove(TODAY, apply=True)
                self.assertFalse(self.everywhere(link('old'))['board'])
                with mock.patch.object(report, 'main'):
                    self.assertEqual(set(), old_links.remove(TODAY, apply=True))
                self.assertEqual({True}, set(self.everywhere(link('old')).values()))
                self.assertEqual(texts, bodies.load())
                self.assertFalse(old_links.UNFINISHED.exists())

    def test_a_killed_cleanup_runs_again_and_keeps_newer_records(self):
        self.fill()
        with mock.patch.object(report, 'main', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            old_links.remove(TODAY, apply=True)
        board = json.loads(report.BOARD.read_text())
        report.BOARD.write_text(json.dumps({**board, link('old'): row(NEW, title='Newer')}))
        with mock.patch.object(report, 'main'):
            old_links.recover(TODAY)
            self.assertEqual('Newer', json.loads(report.BOARD.read_text())[link('old')]['title'])
            report.BOARD.write_text(json.dumps({**board, link('old'): row()}))
            self.assertEqual({link('old')}, old_links.remove(TODAY, apply=True))
        self.assertEqual({link('mine')}, set(marks.read()))

    def test_open_jobs_wait_their_turn_after_weeks_without_a_scan(self):
        found = {link(f'open{n}'): mark() for n in range(5)}
        self.save(found, {url: row(last_seen='2026-12-05') for url in found})
        with mock.patch.object(old_links, 'RETURNING', 2):
            self.assertEqual(2, len(self.old()))


if __name__ == '__main__':
    unittest.main()
