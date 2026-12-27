"""Derive $/million-token rates per (model, tier) from Cost Explorer usage types."""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))  # python3 -I drops this
import json, subprocess, collections, re, sys, datetime as dt
from dashconfig import CE_REGION

# Cost Explorer labels token usage three different ways depending on the model
# family: snake_case (`..._cache_read_tokens_standard-Units`), CamelCase
# (`..._CacheReadInputTokenCount-Units`) and hyphenated
# (`...-DeepSeek-R1-input-tokens`). Matching only the first missed 333 of 360
# token usage types, which left whole models absent from rates.json.
#
# ORDER MATTERS: "CacheReadInputTokenCount" contains "InputToken", so the cache
# patterns must be tested before the plain input/output ones or all cache cost
# would be folded into the input tier.
TIER_PATTERNS = [
    (re.compile(r'cache[_\-]?read',   re.I), "cache_read"),
    (re.compile(r'cache[_\-]?write',  re.I), "cache_write"),
    (re.compile(r'output[_\-]?tokens?', re.I), "output"),
    (re.compile(r'input[_\-]?tokens?',  re.I), "input"),
]

import fcntl
import sqlite3
import time
from pathlib import Path
from models import catalogue, resolve

FILE = Path('rates.json')
TIERS = ('input', 'output', 'cache_read', 'cache_write')
EDITION = ' (Amazon Bedrock Edition)'


def aws(*args):
    return json.loads(subprocess.check_output(
        ['aws', *args, '--output', 'json'], timeout=240))


def ce(start, end, services=None):
    filters = [{'Dimensions': {'Key': 'RECORD_TYPE', 'Values': ['Usage']}}]
    if services:
        filters.append({'Dimensions': {'Key': 'SERVICE', 'Values': services}})
    return aws('ce', 'get-cost-and-usage', '--region', CE_REGION,
               '--time-period', f'Start={start},End={end}',
               '--granularity', 'DAILY' if services else 'MONTHLY',
               '--metrics', 'UnblendedCost', 'UsageQuantity',
               '--filter', json.dumps({'And': filters} if services else filters[0]),
               '--group-by', 'Type=DIMENSION,Key=SERVICE',
               *(['Type=DIMENSION,Key=USAGE_TYPE'] if services else []))['ResultsByTime']


def multiplier(unit):
    return {'1ktokens': 1000, '1mtokens': 1, 'tokens': 1000000,
            'token': 1000000}.get(unit.lower().replace(' ', ''))


def norm(s):
    return re.sub('[^a-z0-9.]', '', s.lower())


# Exact Bedrock pricing labels and usage types whose catalogue names differ.
ALIASES = {
    'Gemma 3 27B': 'Gemma 3 27B PT',
    'Qwen3 32B': 'Qwen3 32B (dense)',
    'Qwen3 Coder 30B A3B': 'Qwen3-Coder-30B-A3B-Instruct',
    'NVIDIA Nemotron Nano 2': 'NVIDIA Nemotron Nano 9B v2',
    'NVIDIA Nemotron Nano 2 VL': 'NVIDIA Nemotron Nano 12B v2 VL BF16',
    'Mistral Large': 'Mistral Large (24.02)',
}
USAGE = {
    'TitanEmbeddingV2-Text': 'Titan Text Embeddings V2',
    'TitanEmbeddingsG1-Text': 'Titan Embeddings G1 - Text',
    'Gemma-3-27B-IT': 'Gemma 3 27B PT',
    'Nemotron-Nano-9B-V2': 'NVIDIA Nemotron Nano 9B v2',
    'Nemotron-Nano-12B-V2-VL-BF16': 'NVIDIA Nemotron Nano 12B v2 VL BF16',
}


def invoices(periods, cat):
    aliases = {norm(k): {v} for k, v in {**ALIASES, **USAGE}.items()}
    for mid, (_, name) in cat.items():
        for alias in (mid, name):
            aliases.setdefault(norm(alias), set()).add(name)
    totals = collections.defaultdict(lambda: [0., 0.])
    for period in periods:
        day = period['TimePeriod']['Start']
        for group in period['Groups']:
            service, usage = group['Keys']
            match = next(((p.search(usage), t) for p, t in TIER_PATTERNS if p.search(usage)), None)
            if not match:
                continue
            token, tier = match
            if service.endswith(EDITION):
                model = service[:-len(EDITION)]
            else:
                prefix = usage[:token.start()].partition('-')[2].rstrip('-_')
                names = aliases.get(norm(re.sub('-mantle$', '', prefix)), set())
                if len(names) != 1:
                    continue
                model = next(iter(names))
            metrics = group['Metrics']
            quantity = metrics['UsageQuantity']
            factor = multiplier(quantity['Unit'])
            if factor and float(quantity['Amount']) > 0:
                pair = totals[model, tier, day]
                pair[0] += float(metrics['UnblendedCost']['Amount'])
                pair[1] += float(quantity['Amount']) / factor
    for key, (cost, qty) in totals.items():
        if cost > 0:
            yield (*key, cost / qty)


def public(products, cat):
    for blob in products:
        d = json.loads(blob)
        a = d['product']['attributes']
        label = a.get('inferenceType', '').lower().strip()
        if not label and a.get('service_tier') == 'standard':
            label = {'input_tokens_mantle': 'input tokens',
                     'output_tokens_mantle': 'output tokens',
                     'Cache Read Input Tokens': 'cache read tokens'}.get(a.get('tokenType'))
        tier = {'input tokens':'input', 'output tokens':'output',
                'cache read tokens':'cache_read', 'cache write tokens':'cache_write',
                'cache write tokens 30m':'cache_write',
                'prompt cache read input tokens':'cache_read',
                'prompt cache write input tokens':'cache_write'}.get(label)
        usage = a.get('usagetype', '').lower()
        model = a.get('model') or USAGE.get(a.get('usagetype','').partition('-')[2].split('-input-tokens')[0])
        if not tier or not model or re.search(
                r'[_-](global|batch|flex|priority|long_ctx|1h|latency|reserved)([_-]|$)', usage):
            continue
        if model in cat:
            model = cat[model][1]
        for term in d['terms'].get('OnDemand', {}).values():
            for dim in term['priceDimensions'].values():
                factor = multiplier(dim['unit'])
                if factor and dim.get('beginRange','0') == '0':
                    price = float(dim['pricePerUnit']['USD']) * factor
                    if price > 0:
                        yield ALIASES.get(model, model), tier, price


def list_prices(regions, cat):
    prices = {}
    for region in regions:
        for service in ('AmazonBedrockFoundationModels', 'AmazonBedrockService', 'AmazonBedrock'):
            products = aws('pricing', 'get-products', '--region', 'us-east-1',
                           '--service-code', service, '--filters',
                           f'Type=TERM_MATCH,Field=regionCode,Value={region}')['PriceList']
            for model, tier, price in public(products, cat):
                prices.setdefault((model, tier), price)
    return prices


def update(rt, billed, prices, today):
    # Store observed prices separately from daily invoice data. A new list
    # price must not overwrite what was known on a previous day.
    for model, tier, day, price in billed:
        r = rt.setdefault(model, {})
        r.setdefault('_daily', {}).setdefault(tier, {})[day] = price
    for (model, tier), price in prices.items():
        r = rt.setdefault(model, {})
        series = r.setdefault('_public', {}).setdefault(tier, {})
        if not series or series[max(series)] != price:
            series[today] = price


def price_for(r, tier, day):
    daily = r.get('_daily', {}).get(tier, {})
    if day in daily:
        return daily[day], 'invoice'
    prior = max((d for d in daily if d < day), default=None)
    public = r.get('_public', {}).get(tier, {})
    observed = max((d for d in public if d <= day), default=None)
    if prior and (not observed or prior >= observed):
        return daily[prior], 'estimate'
    if public:
        return public[observed or min(public)], 'list'
    if daily:
        return daily[min(daily)], 'estimate'
    if tier in r:
        return r[tier], 'list' if r.get('_source') == 'list' else 'estimate'
    return None, None


def due(rt, now):
    if not rt.get('_updated'):
        return True
    if (now - dt.datetime.fromisoformat(rt['_updated'])).total_seconds() >= 86400:
        return True
    # Check only recent activity. Persistent gaps are retried once a day.
    since = (now - dt.timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    with sqlite3.connect('file:spend.db?mode=ro', uri=True) as db:
        rows = db.execute("""SELECT model_id, max(in_tok), max(out_tok),
                           max(cache_read), max(cache_write) FROM calls
                           WHERE ts >= ? GROUP BY model_id""", (since,)).fetchall()
    cat, keys = catalogue(), set(rt)
    for mid, *counts in rows:
        key, _ = resolve(mid, cat, keys)
        for tier, count in zip(TIERS, counts):
            if count and price_for(rt.get(key, {}), tier, now.date().isoformat())[0] is None:
                if [mid, tier] not in rt.get('_checked', []):
                    return True
    return False


def main(lock):
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date()
    rt = json.loads(FILE.read_text()) if FILE.exists() else {}
    if '--due' in sys.argv:
        # Rebuild once after an importer upgrade, even with a recent old snapshot.
        previous = lock.read().split()
        if previous and previous[0] == 'v2' and time.time() - float(previous[1]) < 3600:
            return
        if rt.get('_format') == 2 and not due(rt, now):
            return
    lock.seek(0)
    lock.truncate()
    lock.write(f'v2 {time.time()}')
    lock.flush()
    start = (today - dt.timedelta(days=120)).isoformat()
    end = (today + dt.timedelta(days=1)).isoformat()
    services = sorted({g['Keys'][0] for p in ce(start, end) for g in p['Groups']
                       if g['Keys'][0].endswith(EDITION) or
                       g['Keys'][0] in ('Amazon Bedrock', 'Amazon Bedrock Service')})
    if not services:
        raise ValueError('No Bedrock billing data')
    cat = catalogue(force=True)
    billed = list(invoices(ce(start, end, services), cat))
    prices = list_prices(dict.fromkeys([CE_REGION, 'us-east-2', 'us-west-1', 'us-west-2']), cat)
    if not billed or not prices:
        raise ValueError('Incomplete AWS pricing response')
    update(rt, billed, prices, today.isoformat())
    rt['_format'] = 2
    rt['_updated'] = now.isoformat()
    rt['_checked'] = []
    if Path('spend.db').exists():
        with sqlite3.connect('file:spend.db?mode=ro', uri=True) as db:
            ids = db.execute('SELECT DISTINCT model_id FROM calls').fetchall()
        keys = set(rt)
        for (mid,) in ids:
            key, _ = resolve(mid, cat, keys)
            for tier in TIERS:
                if price_for(rt.get(key, {}), tier, today.isoformat())[0] is None:
                    rt['_checked'].append([mid, tier])
    tmp = FILE.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(rt, sort_keys=True))
    tmp.replace(FILE)
    print(f'Updated {len(billed)} daily rates and {len(prices)} public rates')


if __name__ == '__main__':
    with open('.rates.lock', 'a+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock.seek(0)
        main(lock)
