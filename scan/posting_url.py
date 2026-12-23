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
