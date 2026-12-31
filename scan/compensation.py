"""Published salary ranges, with currency and period kept explicit."""
import html
import re

import config

THRESHOLD = getattr(config.S, "SALARY_THRESHOLD_USD", 90_000)
CUR = r'(?:US\$|USD|CA\$|C\$|CAD|AU\$|A\$|AUD|R\$|BRL|EUR|€|GBP|£|\$)'
NUM = r'(?:\d{1,3}(?:[, .]\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d+)?)[kK]?'
MONEY = re.compile(rf'(?P<currency>{CUR})\s*(?P<low>{NUM})'
                   rf'(?:\s*(?:[-–—]|to|through|a|até)\s*(?P<high_currency>{CUR})?\s*(?P<high>{NUM}))?'
                   rf'(?:\s*(?P<suffix>USD|CAD|AUD|BRL|EUR|GBP))?', re.I)
AFTER = re.compile(rf'(?P<low>{NUM})\s*(?:[-–—]|to)\s*(?P<high>{NUM})\s*(?P<currency>USD|CAD|AUD|BRL|EUR|GBP)\b', re.I)
PAY = re.compile(r'\b(?:salary|salaries|base pay|base salary|pay range|pay band|annual pay|compensation|remunera\w*|salário)\b', re.I)


def clean(text):
    for _ in range(3):
        text = html.unescape(text or '')
        text = re.sub(r'<[^>]*>', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def number(text):
    text = text.strip().replace(' ', '')
    factor = 1000 if text.lower().endswith('k') else 1
    if factor != 1:
        text = text[:-1]
    if ',' in text and '.' in text:
        decimal = ',' if text.rfind(',') > text.rfind('.') else '.'
        text = text.replace('.' if decimal == ',' else ',', '').replace(decimal, '.')
    elif ',' in text:
        text = text.replace(',', '.' if len(text.rsplit(',', 1)[-1]) in (1, 2) else '')
    elif text.count('.') > 1 or ('.' in text and len(text.rsplit('.', 1)[-1]) == 3):
        text = text.replace('.', '')
    return float(text) * factor


def currency(symbol, context):
    symbol = symbol.upper()
    if symbol in ('USD', 'US$'):
        return 'USD'
    for code, symbols in [('CAD', ('CAD', 'CA$', 'C$')), ('AUD', ('AUD', 'AU$', 'A$')),
                          ('BRL', ('BRL', 'R$')), ('EUR', ('EUR', '€')), ('GBP', ('GBP', '£'))]:
        if symbol in symbols:
            return code
    if symbol == '$':
        if re.search(r'\b(?:CAD|AUD|BRL|NZD|SGD|MXN)\b', context, re.I):
            return 'unknown'
        if re.search(r'\bUSD\b|U\.?S\.?[- ](?:dollars|benchmarked)|United States', context, re.I):
            return 'USD'
    return 'unknown'


def period(context, amount):
    if re.search(r'\b(?:hourly|per hour|an hour)\b|/\s*(?:hr|hour)\b', context, re.I):
        return 'hour'
    if re.search(r'\b(?:annual|annually|yearly|per year|per annum)\b|/\s*(?:yr|year)\b', context, re.I):
        return 'year'
    if re.search(r'\b(?:monthly|per month)\b|/\s*(?:mo|month)\b', context, re.I):
        return 'month'
    if re.search(r'\b(?:weekly|per week)\b', context, re.I):
        return 'week'
    return 'year' if amount >= 20_000 else 'unknown'


def entry(low, high, code, interval, evidence, scope=''):
    low, high = float(low), float(high if high is not None else low)
    if low <= 0 or high < low:
        return None
    factor = {'year': 1, 'month': 12, 'week': 52}.get(interval)
    return dict(min=low, max=high, currency=code, period=interval,
                annual_min=low * factor if factor else None,
                annual_max=high * factor if factor else None,
                evidence=clean(evidence)[:500], scope=scope)


def ashby(value):
    out = []
    value = value or {}
    tiers = value.get('compensationTiers') or []
    components = [(c, tier.get('title') or '') for tier in tiers for c in tier.get('components') or []]
    if not components:
        components = [(c, '') for c in value.get('summaryComponents') or []]
    for component, scope in components:
        if component.get('compensationType') != 'Salary' or not component.get('minValue'):
            continue
        interval = str(component.get('interval', '')).lower().split()[-1:]
        item = entry(component['minValue'], component.get('maxValue'),
                     component.get('currencyCode') or 'unknown',
                     interval[0] if interval else 'unknown',
                     value.get('compensationTierSummary', ''), scope if len(tiers) > 1 else '')
        if item:
            out.append(item)
    return out


def lever(value):
    value = value or {}
    if not value.get('min'):
        return []
    interval = {'per-year': 'year', 'per-month': 'month', 'per-week': 'week',
                'per-hour': 'hour'}.get(value.get('interval'), 'unknown')
    item = entry(value['min'], value.get('max'), value.get('currency') or 'unknown',
                 interval, value.get('text') or json_text(value))
    return [item] if item else []


def json_text(value):
    return f'{value.get("currency", "")} {value.get("min")}–{value.get("max")} {value.get("interval", "")}'


def extract(pay='', body='', ranges=None):
    if ranges:
        return ranges
    out = []
    body = clean(body)
    for text, structured in ((clean(pay), True), (body, False)):
        for pattern in (MONEY, AFTER):
            for match in pattern.finditer(text):
                context = text[max(0, match.start() - 180):match.end() + 150]
                if not structured and not PAY.search(context):
                    continue
                labels = list(re.finditer(r'\b(?:base(?: salary| pay)?|salary|OTE|on[- ]target earnings|total compensation|equity|stock|bonus|commission|sign-on)\b',
                                         text[max(0, match.start() - 90):match.start()], re.I))
                if labels and not (labels[-1].group().lower().startswith('base') or labels[-1].group().lower() == 'salary'):
                    continue
                if re.search(r'\b(?:OTE|on[- ]target earnings|total compensation)\b', context, re.I) and not re.search(r'\bbase\b', context, re.I):
                    continue
                low = number(match['low'])
                high = number(match['high']) if match['high'] else low
                # "$150-180k": the first figure takes the k of the second.
                if low < 1000 <= high and match['high'][-1] in 'kK' and low * 1000 <= high:
                    low *= 1000
                if low < 1000 and not structured:
                    continue
                # AFTER can rediscover the tail of a range rejected by MONEY.
                if pattern is AFTER and re.search(rf'{CUR}\s*$', text[:match.start()], re.I):
                    continue
                labels = (match['currency'], match.groupdict().get('high_currency'), match.groupdict().get('suffix'))
                codes = {currency(label, '') for label in labels if label and label != '$'}
                if len(codes) > 1 or ('$' in labels and codes.intersection({'EUR', 'GBP'})):
                    continue
                symbol = next(iter(codes), match['currency'])
                # A formatted ATS dollar range can be qualified by the body.
                code = currency(symbol, context + (' ' + body if structured else ''))
                scope = ('US range; pay may be adjusted by location'
                         if re.search(r'applicants based within the United States|outside of the US.*adjust', context, re.I)
                         else '')
                item = entry(low, high, code, period(context, high), context, scope)
                if item and item not in out:
                    out.append(item)
    return out


def best(ranges, rates=None):
    comparable = []
    for value in ranges:
        if not value.get('annual_max'):
            continue
        if value['currency'] == 'USD':
            comparable.append(value)
        elif rates and (rate := rates.get('rates', {}).get(value['currency'])):
            comparable.append({**value, 'original_annual_min': value['annual_min'],
                               'original_annual_max': value['annual_max'],
                               'annual_min': value['annual_min'] / rate,
                               'annual_max': value['annual_max'] / rate,
                               'conversion_date': rates['date']})
    return max(comparable, key=lambda r: r['annual_max'], default=None)


def qualifies(row):
    value = row.get('salary')
    return bool(row.get('bucket') in ('clean', 'check', 'level') and not row.get('state')
                and value and value['annual_max'] > THRESHOLD)
