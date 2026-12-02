"""COMPANY KNOWLEDGE of an AI Review pair: location table, distances, radius, glossary and tolerances (no database, no LLM)."""
import re
import unittest

import ai_review
from location_index import LocationIndex, parse_table
from review_context import Knowledge, company_tolerances, engine_location, knowledge_text, row_phones, tolerance_values
from test_location_index import table

FIXTURE = table([[1, 'Aang Home', 'aang', 'Jember Raya', 'Royal City (1.1); Pajajaran Cluster (3.9)'],
                 [2, 'Royal City', '', 'Jember Raya', 'Aang Home (1.1)'],
                 [3, 'Pajajaran Cluster', '', 'Jember Raya', ''],
                 [4, 'Jauh Cluster', '', 'Lain Area', '']])


def knowledge(glossary=(), settings=None, preferences=None):
    """A Knowledge object over the fixture table, as Knowledge(conn) builds it from the company's data."""
    item = Knowledge.__new__(Knowledge)
    item.index, item.radius, item.glossary = LocationIndex(parse_table(FIXTURE)), 4.0, {}
    item.company_tolerances, item.hot_floor, item.preferences = company_tolerances(settings or {}), 80.0, preferences or {}
    for entry in glossary:
        item.glossary[entry['term']] = entry
    names = sorted(item.glossary, key=len, reverse=True)
    item.pattern = re.compile(r'(?<!\w)(?:' + '|'.join(re.escape(t) for t in names) + r')(?!\w)') if names else None
    return item


class EngineLocationTests(unittest.TestCase):
    def test_reads_the_engines_location_reasons(self):
        relation, kind, km = engine_location(['Purpose: buy ✓', 'Nearby alternative: Aang Home → Royal City · 1.1 km'], 4)
        self.assertEqual((kind, km), ('nearby', 1.1))
        self.assertIn('1.1 km apart, inside the company radius of 4 km', relation)
        self.assertEqual(engine_location(['Same cluster: Royal City'], 4)[1], 'exact')
        self.assertEqual(engine_location(['Inside requested area: CitraLand'], 4)[:2], ('inside the area the buyer insists on (CitraLand)', 'exact'))
        self.assertEqual(engine_location(['Same development (CitraLand); exact cluster not confirmed'], 4)[1], 'unconfirmed')
        self.assertEqual(engine_location(['Price: 100%'], 4), (None, None, None))
        self.assertEqual(engine_location(None, 4), (None, None, None))


class KnowledgeTests(unittest.TestCase):
    def test_places_distance_and_glossary_of_a_pair(self):
        item = knowledge([{'term': 'hook', 'canonical': 'corner plot -- rumah di sudut jalan', 'kind': 'synonym', 'parent': None}])
        facts = item.for_pair('Cari rumah hook di aang, budget 2 M', 'Dijual rumah Royal City hook 1,9 M',
                              ['Nearby alternative: Aang Home → Royal City · 1.1 km'], {'exclusions': ['ruko']})
        self.assertEqual(facts['buyer_places'], ['Aang Home (development Jember Raya)'])
        self.assertEqual(facts['listing_places'], ['Royal City (development Jember Raya)'])
        self.assertEqual((facts['relation_kind'], facts['distance_km'], facts['radius_km'], facts['buyer_strict']), ('nearby', 1.1, 4.0, False))
        self.assertEqual(facts['exclusions'], ['ruko'])
        terms = {entry['term']: entry['meaning'] for entry in facts['glossary']}
        self.assertEqual(terms['aang'], 'Aang Home (development Jember Raya) (cluster)')  # the location alias comes first
        self.assertEqual(list(terms)[0], 'aang')
        self.assertIn('corner plot', terms['hook'])

    def test_neighbours_from_the_table_when_the_engine_gives_no_location(self):
        item = knowledge()
        near = item.for_pair('Cari rumah Aang Home', 'Dijual rumah Pajajaran Cluster', [], {})
        self.assertEqual((near['relation_kind'], near['distance_km']), ('nearby', 3.9))
        far = item.for_pair('Cari rumah Aang Home', 'Dijual rumah Jauh Cluster', [], {'location_strict': True, 'strict_locations': ['Aang Home']})
        self.assertEqual((far['relation'], far['relation_kind'], far['buyer_strict'], far['strict_places']), (None, None, True, ['Aang Home']))

    def test_prompt_block(self):
        self.assertEqual(knowledge_text(None), '')
        item = knowledge()
        text = knowledge_text(item.for_pair('Cari rumah aang, tidak mau ruko', 'Dijual rumah Royal City',
                                            ['Nearby alternative: Aang Home → Royal City · 1.1 km'], {'exclusions': ['ruko']}))
        lines = text.splitlines()
        self.assertTrue(lines[0].startswith('COMPANY KNOWLEDGE'))
        self.assertIn('Buyer places: Aang Home (development Jember Raya)', lines)
        self.assertIn('Buyer insists on the location: no', lines)
        self.assertIn('Buyer excludes: ruko', lines)
        self.assertTrue(any(line.startswith('Location: nearby alternative') for line in lines))
        unknown = knowledge_text(item.for_pair('Cari rumah Surabaya', 'Dijual rumah Malang', [], {}))
        self.assertIn('Location: not established by the location table; judge it from the texts', unknown)
        self.assertIn('Buyer places: not in the location table', unknown)

    def test_the_prompt_carries_the_knowledge_block(self):
        item = {'direction': 'buyer', 'engine_status': 'warm', 'engine_score': 70, 'buyer_text': 'Cari rumah aang',
                'listing_text': 'Dijual rumah Royal City', 'custom_prompt': '',
                'hints': {'buyer': {}, 'listing': {}, 'explanation': ['Nearby alternative: Aang Home → Royal City · 1.1 km'],
                          'knowledge': knowledge().for_pair('Cari rumah aang', 'Dijual rumah Royal City',
                                                            ['Nearby alternative: Aang Home → Royal City · 1.1 km'], {})}}
        message = ai_review.user_message(item)
        self.assertLess(message.index('PROPERTY LISTING'), message.index('COMPANY KNOWLEDGE'))
        self.assertLess(message.index('COMPANY KNOWLEDGE'), message.index('Rule engine hints'))
        self.assertIn('Need buyer approval', ai_review.SYSTEM_PROMPT)

    def test_review_v3_rules_for_admin_corrections(self):
        # Phase C eval: most admin corrections were "unsure" for things the listing does not mention, prices or sizes
        # slightly short, a region with example areas, and misread local terms (review-v4 keeps these rules).
        prompt = ai_review.SYSTEM_PROMPT
        for rule in ('Silence in the listing is not a contradiction', 'by no more than the price tolerance',
                     'by no more than the land or building tolerance', 'lokasi <listing area> di luar area yang disebut buyer',
                     'TS = tusuk sate', 'BU = butuh uang', 'Do not guess an abbreviation'):
            self.assertIn(rule, prompt)

    def test_review_v5_rules_against_forced_matches(self):
        # Export check (2 December 2026): 19 of 80 approved pairs were forced. A refusal shown by the listing's own name,
        # another city, a use the listing cannot serve and unit-less "DM (7,5)" prices must decide the pair.
        prompt = ai_review.SYSTEM_PROMPT
        for rule in ('3. Exclusions.', 'Wisma … Indah', 'is not silence', 'another city or regency than the one the buyer named is a reject',
                     'the listing must be able to serve that use', 'villa harian', 'A price written without a unit',
                     '"DM (7,5)" on land of thousands of m2 is Rp 7,5 M', '"DM (30)" is Rp 30 jt per year',
                     'If one of your own reasons says such a requirement fails, the decision is "reject"',
                     'Never claim the buyer named no location', 'Wisma Kedung Asem Indah, Rungkut" = reject',
                     'When the buyer names no area at all, any area fits', 'when no reason names a failed requirement, the decision is not "reject"'):
            self.assertIn(rule, prompt)
        self.assertNotIn('a price shown as "DM" or "hubungi") is not a reason', prompt)


class ToleranceTests(unittest.TestCase):
    """Prompt review-v4: the price and size reach come from the company setting or a watchlist sales preference."""
    BUYER_SALES, LISTING_SALES = '6281111111111', '6282222222222'

    def test_company_setting_by_default(self):
        item = knowledge(settings={'price_up_pct': 20, 'land_down_pct': 12, 'building_up_pct': None, 'building_tolerance_pct': 18})
        tolerance = item.for_pair('Cari rumah aang 2 M', 'Dijual rumah Royal City 2,3 M', [], {})['tolerances']
        self.assertEqual(tolerance, {'price_up_pct': 20.0, 'land_down_pct': 12.0, 'land_up_pct': 15.0, 'building_down_pct': 18.0,
                                     'building_up_pct': 18.0, 'hot_floor_pct': 80.0, 'source': 'company', 'phone': None})
        self.assertEqual(ai_review.PROMPT_VERSION, 'review-v5')

    def test_buyer_sales_first_then_listing_sales_and_unset_fields_follow_the_company(self):
        item = knowledge(preferences={self.BUYER_SALES: {'price_up_pct': 20.0}, self.LISTING_SALES: {'price_up_pct': 10.0, 'land_down_pct': 5.0}})
        both = item.tolerance_for([self.BUYER_SALES], [self.LISTING_SALES])
        self.assertEqual((both['source'], both['phone'], both['price_up_pct'], both['land_down_pct']), ('buyer_sales', self.BUYER_SALES, 20.0, 15.0))
        listing = item.tolerance_for(['6283333333333'], ['6289999999999', self.LISTING_SALES])  # buyer's sales has no preference
        self.assertEqual((listing['source'], listing['price_up_pct'], listing['land_down_pct'], listing['building_up_pct']), ('listing_sales', 10.0, 5.0, 15.0))
        self.assertEqual(item.tolerance_for([], [])['source'], 'company')
        self.assertEqual(row_phones({'contact_phone': self.BUYER_SALES, 'contact_phones': [self.BUYER_SALES, self.LISTING_SALES]}),
                         [self.BUYER_SALES, self.LISTING_SALES])
        self.assertEqual(row_phones({'contact_phone': None, 'contact_phones': None}), [])

    def test_prompt_line_has_no_phone_and_the_cache_key_follows_the_values(self):
        item = knowledge(preferences={self.BUYER_SALES: {'price_up_pct': 20.0}})
        facts = item.for_pair('Cari rumah aang 2 M', 'Dijual rumah Royal City 2,3 M', [], {}, [self.BUYER_SALES], [])
        text = knowledge_text(facts)
        self.assertIn("Tolerances (preference of the buyer's sales): price up to 20 % above the budget ceiling (Hot from 80 % of the budget); "
                      'land area down to 15 % below a stated minimum and up to 15 % above a stated maximum', text)
        self.assertNotIn(self.BUYER_SALES, text)
        company = item.for_pair('Cari rumah aang 2 M', 'Dijual rumah Royal City 2,3 M', [], {})
        self.assertIn('Tolerances (company setting): price up to 15 %', knowledge_text(company))
        buyer, listing = 'Cari rumah aang 2 M', 'Dijual rumah Royal City 2,3 M'
        self.assertNotEqual(ai_review.input_hash(buyer, listing, tolerance_values(facts)), ai_review.input_hash(buyer, listing, tolerance_values(company)))
        # Another sales with the same numbers shares the answer; knowledge without tolerances keeps the old key.
        same = knowledge(preferences={self.LISTING_SALES: {'price_up_pct': 20.0}}).for_pair(buyer, listing, [], {}, [], [self.LISTING_SALES])
        self.assertEqual(ai_review.input_hash(buyer, listing, tolerance_values(facts)), ai_review.input_hash(buyer, listing, tolerance_values(same)))
        self.assertIsNone(tolerance_values({'buyer_places': []}))
        self.assertEqual(ai_review.input_hash(buyer, listing, None), ai_review.input_hash(buyer, listing))


if __name__ == '__main__':
    unittest.main()
