import os
os.environ.setdefault("DASH_CONFIG", "config.example.json")
import unittest
from unittest.mock import patch

import rates
import server


class PricingTests(unittest.TestCase):
    def test_public_name_is_id_specific(self):
        mid = 'mistral.devstral-2-123b'
        cat = {mid: ['Mistral', 'Devstral 2 123B']}
        from models import resolve
        self.assertEqual(resolve(mid, cat, {'Devstral'}), ('Devstral', 'Devstral 2 123B'))

    def test_standard_cache_product(self):
        import json
        product = {'product': {'attributes': {'model': 'v.model', 'service_tier': 'standard',
                    'tokenType': 'Cache Read Input Tokens'}},
                   'terms': {'OnDemand': {'term': {'priceDimensions': {
                    'dim': {'unit': '1K tokens', 'pricePerUnit': {'USD': '0.00055'}}}}}}}
        self.assertEqual(list(rates.public([json.dumps(product)], {'v.model': ['V', 'M']})),
                         [('M', 'cache_read', .55)])

    def test_price_cut(self):
        rt = {}
        rates.update(rt, [('M', 'input', '2026-01-01', 5)], {('M', 'output'): 10}, '2026-01-01')
        rates.update(rt, [('M', 'input', '2026-02-01', 2)], {('M', 'output'): 4}, '2026-02-01')
        self.assertEqual(rates.price_for(rt['M'], 'input', '2026-01-01'), (5, 'invoice'))
        self.assertEqual(rates.price_for(rt['M'], 'input', '2026-01-10'), (5, 'estimate'))
        self.assertEqual(rates.price_for(rt['M'], 'input', '2026-02-01'), (2, 'invoice'))
        self.assertEqual(rates.price_for(rt['M'], 'output', '2026-01-10'), (10, 'list'))
        self.assertEqual(rates.price_for(rt['M'], 'output', '2026-02-01'), (4, 'list'))

    def test_generic_service_and_thousand_tokens(self):
        group = {'Keys': ['Amazon Bedrock Service', 'USE1-v.model-mantle-cache-read-tokens-standard'],
                 'Metrics': {'UsageQuantity': {'Unit': '1K tokens', 'Amount': '500'},
                             'UnblendedCost': {'Amount': '0.11'}}}
        day = {'TimePeriod': {'Start': '2026-01-01'}, 'Groups': [group]}
        self.assertEqual(list(rates.invoices([day], {'v.model': ['V', 'M']})),
                         [('M', 'cache_read', '2026-01-01', .22)])

    def test_partial_and_tiny(self):
        import sqlite3
        db = sqlite3.connect(':memory:')
        db.execute('CREATE TABLE calls(ts, user, model_id, in_tok, out_tok, cache_read, cache_write)')
        db.execute("INSERT INTO calls VALUES('2026-01-01T00:00:00Z','user','v.model',1,0,123,0)")
        with patch.object(server.sqlite3, 'connect', return_value=db), \
             patch.object(server, 'rates', return_value={'M': {'input': .1}}), \
             patch.object(server, 'catalogue', return_value={'v.model': ['V','M']}):
            rows, _, _, missing, _, _ = server.query(None, None, 'hour')
        self.assertFalse(rows[0]['priced'])
        self.assertEqual(missing, [{'model': 'M', 'tokens': 123}])
        self.assertGreater(rows[0]['cost'], 0)
