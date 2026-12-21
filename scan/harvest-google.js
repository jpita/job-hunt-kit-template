// Google "site:" harvest helpers, run through the Claude Chrome extension.
//
// The browser navigates to only the first result page of each query.
// No pagination, background fetches, or parallel navigation batches.
//
// Measured on 11-09-2026, and the reason it works this way:
//   num does nothing        Google ignores it. A result page is 10 results.
//   background fetch burns  24 rapid fetch() calls returned 429 /sorry/index,
//                           and the block then hit normal browsing too.
//   real navigation is fine Every actual page load that day succeeded.
// Repeated pagination still triggered a block on 02-10-2026. The daily cap is
// now one page per query, with at least 20 seconds between queries.
//
// Usage, sequentially, one page per query:
//   0. run `python3 scan/queries.py` and inject its output first. It sets
//      window._GROUPS, window._ROLES and window._SALARY_EXCLUSIONS from me/search.py.
//   1. navigate to window._queries()[n]
//   2. await window._page()     -> {jobs, next, blocked, count}
//   3. save the returned jobs array to the numbered checkpoint on disk
//   4. await window._waitBetweenQueries() before navigating to the next query
//   5. merge the disk checkpoints after all queries finish

const HOSTS = [
  'jobs.lever.co',
  'boards.greenhouse.io',
  'job-boards.greenhouse.io',
  'jobs.ashbyhq.com',
];

const EXTRA_HOSTS = [
  'apply.workable.com',
  'jobs.smartrecruiters.com',
  'myworkdayjobs.com',
  'teamtailor.com',
  'recruitee.com',
  'breezy.hr',
  'ats.rippling.com',
];
const SALARY_HOSTS = ['jobs.ashbyhq.com', 'greenhouse.io', 'jobs.lever.co', ...EXTRA_HOSTS];
// Your queries come from GOOGLE_QUERIES in me/search.py, via queries.py.
// GOOGLE_ROLES adds one search per extra host and one salary search per host.
// Leave it empty to run only GOOGLE_QUERIES. Keep each query short, or Google drops terms.
const GROUPS = window._GROUPS || [];
if (!GROUPS.length) throw new Error('window._GROUPS is empty: inject the output of scan/queries.py first');
const SEARCH_ROLES = window._ROLES || '';
const SALARY_TERMS = '("salary range" OR "pay range" OR "compensation range")';
// These exclusions narrow the salary search only; broad searches retain
// postings that mention an excluded phrase in an unrelated context.
const SALARY_EXCLUSIONS = window._SALARY_EXCLUSIONS || '';

const JOB_RX = [
  /https?:\/\/jobs\.lever\.co\/[A-Za-z0-9._-]{2,40}\/[0-9a-f-]{16,40}/g,
  /https?:\/\/(?:job-)?boards\.greenhouse\.io\/[A-Za-z0-9._-]{2,40}\/jobs\/\d+/g,
  /https?:\/\/jobs\.ashbyhq\.com\/[A-Za-z0-9._-]{2,40}\/[0-9a-f-]{16,40}/g,
  /https?:\/\/apply\.workable\.com\/[A-Za-z0-9._-]+\/j\/[A-Za-z0-9_-]+/gi,
  /https?:\/\/jobs\.smartrecruiters\.com\/[A-Za-z0-9._-]+\/\d+(?:-[A-Za-z0-9%._~-]+)?/gi,
  /https?:\/\/[A-Za-z0-9.-]+\.myworkdayjobs\.com\/(?:[A-Za-z0-9%._~-]+\/)*job\/(?:[A-Za-z0-9%._~-]+\/)*[A-Za-z0-9%._~-]+/gi,
  /https?:\/\/[A-Za-z0-9.-]+\.teamtailor\.com\/jobs\/\d+(?:-[A-Za-z0-9%._~-]+)?/gi,
  /https?:\/\/[A-Za-z0-9.-]+\.recruitee\.com\/(?:l\/[A-Za-z0-9_-]+\/)?o\/[A-Za-z0-9%._~-]+/gi,
  /https?:\/\/[A-Za-z0-9.-]+\.breezy\.hr\/p\/[A-Za-z0-9%._~-]+/gi,
  /https?:\/\/ats\.rippling\.com\/(?:[A-Za-z]{2}(?:-[A-Za-z0-9]{2,4})?\/)?[A-Za-z0-9._-]+\/jobs\/[0-9a-f-]{16,40}/gi,
];

window._jobs = window._jobs || new Set();

// Keep the original searches and supplement them with new platform and salary
// searches. Read only the first page of each, including searches with few hits.
window._queries = () => {
  const broad = [];
  for (const h of HOSTS) {
    for (const g of GROUPS) {
      broad.push(`site:${h} ${g}`);
    }
  }
  const added = SEARCH_ROLES ? EXTRA_HOSTS.map(h => `site:${h} ${SEARCH_ROLES}`) : [];
  const salary = SEARCH_ROLES ? SALARY_HOSTS.map(h =>
    `site:${h} "remote" ${SEARCH_ROLES} ${SALARY_TERMS} ${SALARY_EXCLUSIONS}`.trim()) : [];
  // Alternate with the broad searches so new sources also get a turn if
  // Google blocks the session before all queries finish.
  const out = [];
  for (let i = 0; i < Math.max(broad.length, added.length, salary.length); i++) {
    for (const group of [salary, broad, added]) {
      if (group[i]) out.push(group[i]);
    }
  }
  return [...new Set(out)].map(q => 'https://www.google.com/search?q=' + encodeURIComponent(q));
};

// Await this on the current page before navigating to another query.
window._waitBetweenQueries = () => new Promise(resolve => setTimeout(resolve, 20000));

// Read the current page. Pagination is deliberately disabled.
window._page = () => {
  const blocked = location.href.includes('/sorry/')
    || /Our systems have detected unusual traffic/i.test(document.body.innerText);
  if (blocked) return { blocked: true, jobs: [], next: null, total: window._jobs.size };

  // Google can wrap a result URL in /url?q=... or /url?url=.... Read those
  // links too, without navigating to a result or making background requests.
  const links = [...document.querySelectorAll('a[href]')].map(a => {
    try {
      const u = new URL(a.href, location.href);
      return u.pathname === '/url' ? (u.searchParams.get('q') || u.searchParams.get('url') || a.href) : a.href;
    } catch (_) { return ''; }
  });
  const htmlText = document.documentElement.outerHTML + '\n' + links.join('\n');
  const found = new Set();
  for (const rx of JOB_RX) {
    rx.lastIndex = 0;
    for (const m of htmlText.matchAll(rx)) found.add(m[0].replace(/^http:/, 'https:'));
  }

  let added = 0;
  for (const u of found) if (!window._jobs.has(u)) { window._jobs.add(u); added++; }

  return {
    blocked: false,
    jobs: [...found],
    count: found.size,
    added,
    total: window._jobs.size,
    next: null,
    title: document.title,
  };
};

window._all = () => ({ total: window._jobs.size, jobs: [...window._jobs] });
window._reset = () => { window._jobs = new Set(); return 'cleared'; };

({ queries: window._queries().length, carried: window._jobs.size });
