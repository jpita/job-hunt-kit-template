import os
import re
from urllib.parse import unquote, urlsplit


def posting_url(url):
    parts = urlsplit(url)
    host = (parts.hostname or '').lower()
    if host.endswith('.myworkdayjobs.com') and '/job/' in parts.path:
        parts = parts._replace(path=re.sub(r'/apply(?:/useMyLastApplication)?/?$', '', parts.path))
        url = parts.geturl()
    if (host.endswith(('.myworkdayjobs.com', '.recruitee.com', '.breezy.hr',
                       '.teamtailor.com', '.greenhouse.io', '.ashbyhq.com'))
            or host in ('ats.rippling.com', 'jobs.smartrecruiters.com')):
        suffix = re.search(r'%3f|%23|%26(?=(?:hl|sl|tl|client|ref|source|utm_[a-z_]+)(?:%3d|=))',
                           parts.path, re.I)
        if suffix:
            query = parts.query
            if suffix[0].lower() == '%3f':
                query = unquote(parts.path[suffix.end():]).split('#', 1)[0]
                if parts.query:
                    query += '&' + parts.query
            return parts._replace(path=parts.path[:suffix.start()], query=query).geturl()
    return url


def posting_title(url, title, company=''):
    """The job title inside the tab title of a Greenhouse or Ashby posting page."""
    title = title or ''
    host = (urlsplit(url).hostname or '').lower()
    if host.endswith('.greenhouse.io'):
        match = re.fullmatch(r'Job Application for (.+) at .+', title)
        return match[1].strip() if match else title
    if host.endswith('.ashbyhq.com'):
        # "Tester @ night shift" is a job title. Only the employer's own name is cut.
        # The board name is a short form of it: "base-power" for "Base Power Company".
        name, at, employer = title.rpartition(' @ ')
        plain = lambda text: re.sub(r'[\W_]+', '', text or '').casefold()
        first = plain(re.split(r'[\W_]+', (company or '').strip())[0])
        shared = len(os.path.commonprefix([plain(employer), plain(company)]))
        if at and len(first) >= 3 and shared >= min(5, len(first)):
            return name.strip()
    return title
