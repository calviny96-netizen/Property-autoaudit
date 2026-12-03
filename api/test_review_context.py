"""COMPANY KNOWLEDGE of an AI Review pair: location table, distances, radius, glossary and tolerances (no database, no LLM)."""
import hashlib
import os
import re
import unittest
from unittest.mock import MagicMock, patch

import ai_review
from location_index import LocationIndex, parse_table
from review_context import (Knowledge, company_tolerances, prompt_glossary, engine_location, knowledge_text, row_phones, sales_preferences, strict_preferences,
                            tolerance_values)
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

    def test_located_places_reach_the_prompt(self):
        entries = [{'term': 'kapas krampung', 'canonical': 'kapas krampung', 'kind': 'location', 'parent': 'surabaya timur'},
                   {'term': 'batu', 'canonical': 'batu', 'kind': 'location', 'parent': None},
                   {'term': 'kt', 'canonical': 'kamar tidur -- jumlah kamar', 'kind': 'synonym', 'parent': None},
                   {'term': 'nett', 'canonical': 'nett -- harga bersih', 'kind': 'synonym', 'parent': None}]
        kept = prompt_glossary(entries)
        self.assertIn('kapas krampung', kept)  # repeats the word but says which area it is in
        self.assertNotIn('batu', kept)  # repeats the word and says nothing more
        self.assertNotIn('nett', kept)
        item = knowledge(list(kept.values()))
        terms = {entry['term']: entry['meaning'] for entry in item.for_pair('Cari rumah Kapas Krampung', 'Dijual rumah Royal City', [], {})['glossary']}
        self.assertEqual(terms['kapas krampung'], 'kapas krampung (location, inside surabaya timur)')

    def test_area_tree_of_a_pair(self):
        from locations import Places
        item = knowledge()
        # "merr" is too generic for free text in the built-in tree; the company's own place entry makes it a place.
        item.area_tree = Places([{'term': 'merr', 'canonical': 'merr', 'kind': 'location', 'parent': 'surabaya timur'}])
        far = item.for_pair('Cari rumah dekat MERR', 'Dijual rumah Kapas Krampung', [], {})['areas']
        self.assertEqual(far['buyer'][0]['place'], 'merr')
        self.assertEqual(far['buyer'][0]['chain'][0], 'surabaya timur')
        self.assertEqual(far['listing'][0]['kecamatan'], 'tambaksari')
        self.assertIsNone(far['district'])  # MERR (a road) lies in no kecamatan: no district verdict
        apart = item.for_pair('Cari rumah Jemur Andayani', 'Dijual rumah Kapas Krampung', [], {})
        self.assertEqual(apart['areas']['district'], 'different kecamatan that do not border each other')
        text = knowledge_text(apart)
        self.assertIn('- buyer: jemur andayani → kecamatan wonocolo → surabaya selatan → surabaya', text)
        self.assertIn('- buyer and listing: different kecamatan that do not border each other', text)
        with patch.dict(os.environ, {'XM_AI_REVIEW_PROMPT': 'review-v5'}):
            self.assertNotIn('areas', item.for_pair('Cari rumah Jemur Andayani', 'Dijual rumah Kapas Krampung', [], {}))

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
        self.assertEqual(ai_review.PROMPT_VERSION, 'review-v9')
        self.assertIn('Teks buyer adalah listing', ai_review.SYSTEM_PROMPT)
        self.assertIn('2 BR jadi 1', ai_review.SYSTEM_PROMPT)
        self.assertNotIn('2 BR jadi 1', ai_review.SYSTEM_PROMPT_V5)
        self.assertNotIn('Teks buyer adalah listing', ai_review.SYSTEM_PROMPT_V5)
        self.assertNotIn('neighbouring kecamatan', ai_review.SYSTEM_PROMPT_V5)
        # review-v7: a district or street area inside a city is not met by another district without a company distance.
        self.assertIn('the same city alone is not enough', ai_review.SYSTEM_PROMPT)
        self.assertIn('Never estimate distances yourself', ai_review.SYSTEM_PROMPT)
        self.assertNotIn('Never estimate distances yourself', ai_review.SYSTEM_PROMPT_V5)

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


class StrictModeTests(unittest.TestCase):
    """Prompt review-v6: the strict mode of a watchlist sales number (strict location, strict size, instructions)."""
    BUYER_SALES, LISTING_SALES = '628165445606', '6282222222222'
    BUYER, LISTING = 'Cari tanah Sidoarjo LT 1000, budget 5 M', 'Dijual tanah Kota Batu LT 12.000, 4,5 M'

    def item(self, facts, custom=''):
        return {'direction': 'buyer', 'buyer_text': self.BUYER, 'listing_text': self.LISTING, 'custom_prompt': custom,
                'hints': {'buyer': {}, 'listing': {}, 'explanation': [], 'knowledge': facts}}

    def test_strict_row_only_keeps_what_is_on(self):
        self.assertEqual(strict_preferences({'strict_location': False, 'strict_size': False, 'review_instructions': '  '}), {})
        self.assertEqual(strict_preferences({'strict_location': True, 'strict_size': None, 'review_instructions': ' Hanya Sidoarjo '}),
                         {'strict_location': True, 'review_instructions': 'Hanya Sidoarjo'})

    def test_flags_follow_the_chosen_sales_buyer_first(self):
        item = knowledge(preferences={self.BUYER_SALES: {'strict_location': True, 'strict_size': True, 'review_instructions': 'Exact only'},
                                      self.LISTING_SALES: {'price_up_pct': 10.0}})
        buyer = item.tolerance_for([self.BUYER_SALES], [self.LISTING_SALES])
        self.assertEqual((buyer['source'], buyer['strict_location'], buyer['strict_size'], buyer['review_instructions'], buyer['price_up_pct']),
                         ('buyer_sales', True, True, 'Exact only', 15.0))
        listing = item.tolerance_for(['6283333333333'], [self.LISTING_SALES])  # the listing's sales has no strict mode
        self.assertEqual(listing['source'], 'listing_sales')
        self.assertFalse(set(listing) & {'strict_location', 'strict_size', 'review_instructions'})
        via_listing = knowledge(preferences={self.LISTING_SALES: {'strict_size': True}}).tolerance_for([], [self.LISTING_SALES])
        self.assertEqual((via_listing['source'], via_listing['strict_size']), ('listing_sales', True))

    def test_knowledge_lines_and_cache_key(self):
        strict = knowledge(preferences={self.BUYER_SALES: {'strict_location': True, 'strict_size': True}}).for_pair(
            self.BUYER, self.LISTING, [], {}, [self.BUYER_SALES], [])
        lines = knowledge_text(strict).splitlines()
        self.assertIn("Strict location: yes (preference of the buyer's sales): only the city/regency the buyer named; inside it, only the named area "
                      'or a nearby cluster within the company radius', lines)
        # Strict mode comes on top of the company knowledge, never in place of it.
        self.assertIn('Tolerances (preference of the buyer', '\n'.join(lines))
        self.assertTrue(lines[0].startswith('COMPANY KNOWLEDGE'))
        self.assertIn("Strict size: yes (preference of the buyer's sales): a single number is a target; the tolerance applies below and above it", lines)
        self.assertNotIn(self.BUYER_SALES, '\n'.join(lines))
        plain = knowledge().for_pair(self.BUYER, self.LISTING, [], {})
        self.assertNotIn('Strict', knowledge_text(plain))
        # Without strict mode the key is the review-v5 one; each switch and the instructions change it.
        self.assertEqual(set(tolerance_values(plain)), {'price_up_pct', 'land_down_pct', 'land_up_pct', 'building_down_pct', 'building_up_pct', 'hot_floor_pct'})
        hashes = {ai_review.input_hash(self.BUYER, self.LISTING, tolerance_values(plain))}
        for prefs in ({'strict_location': True}, {'strict_size': True}, {'review_instructions': 'Exact only'},
                      {'strict_location': True, 'strict_size': True}):
            facts = knowledge(preferences={self.BUYER_SALES: prefs}).for_pair(self.BUYER, self.LISTING, [], {}, [self.BUYER_SALES], [])
            hashes.add(ai_review.input_hash(self.BUYER, self.LISTING, tolerance_values(facts)))
        self.assertEqual(len(hashes), 5)

    def test_size_cap_without_a_maximum_for_every_pair(self):
        # Owner decision (3 December 2026, all sales): without a stated maximum the "above" tolerance caps the size.
        prompt = ai_review.SYSTEM_PROMPT
        self.assertNotIn('is fine unless the buyer set a maximum', prompt)
        for rule in ('when the buyer states no maximum, the cap is the largest size the buyer named (a single number or a minimum) plus that "above" tolerance',
                     'land up for LT, building up for LB; 15 % when no tolerance is given', '"LT 1000" or "min LT 1000" allows at most 1150 m2',
                     'A listing larger than the cap is a reject', 'give the cap in the reasons', 'or above the size cap',
                     'An approximate size ("± 1000 m"', 'by no more than the land or building tolerance'):
            self.assertIn(rule, prompt)
        text = knowledge_text(knowledge().for_pair(self.BUYER, self.LISTING, [], {}))
        self.assertIn('land area down to 15 % below a stated minimum and up to 15 % above a stated maximum, or above the stated size when there is no maximum', text)

    def test_system_prompt_without_strict_mode_has_no_sales_rules(self):
        plain = knowledge(preferences={self.BUYER_SALES: {'price_up_pct': 20.0}}).for_pair(self.BUYER, self.LISTING, [], {}, [self.BUYER_SALES], [])
        for facts in (plain, None, {'buyer_places': []}):  # tolerances only, older runs without knowledge or tolerances
            self.assertEqual(ai_review.system_text(self.item(facts)), ai_review.SYSTEM_PROMPT)
        self.assertEqual(ai_review.messages_for(self.item(plain))[0]['content'], ai_review.SYSTEM_PROMPT)
        for line in ('Sales strict mode', '- Strict location:', '- Strict size:', 'Custom AI Review prompt for this sales'):
            self.assertNotIn(line, ai_review.system_text(self.item(plain, 'Cek SHM')))
        self.assertEqual(ai_review.system_text(self.item(plain, 'Cek SHM')), ai_review.SYSTEM_PROMPT + '\n\nAdditional review instructions:\nCek SHM')

    def test_system_prompt_with_strict_mode(self):
        both = knowledge(preferences={self.BUYER_SALES: {'strict_location': True, 'strict_size': True, 'review_instructions': 'Jangan tawarkan luar Sidoarjo'}})
        system = ai_review.system_text(self.item(both.for_pair(self.BUYER, self.LISTING, [], {}, [self.BUYER_SALES], []), 'Cek SHM'))
        self.assertTrue(system.startswith(ai_review.SYSTEM_PROMPT + '\n\nSales strict mode.'))
        for rule in ('Kota Batu, Malang, Pasuruan or Mojokerto for a buyer who asked for Sidoarjo', 'come on top of COMPANY KNOWLEDGE',
                     'another cluster fits only when COMPANY KNOWLEDGE says it is a nearby alternative within the company radius',
                     'farther than the company radius, or whose place the location table does not establish',
                     '"bisa luar …", "atau dekat …", "tidak harus …"', '"LT 1000" allows 850 to 1150 m2',
                     'A range a–b allows a minus the "below" tolerance up to b plus the "above" tolerance',
                     '"min X" allows X minus the "below" tolerance up to X plus the "above" tolerance'):
            self.assertIn(rule, system)
        self.assertNotIn('50 %', system)
        # Order: strict rules, the run's additional instructions, then the custom prompt of this sales.
        self.assertLess(system.index('- Strict size:'), system.index('Additional review instructions:\nCek SHM'))
        self.assertLess(system.index('Additional review instructions:'), system.index('Custom AI Review prompt for this sales:\nJangan tawarkan luar Sidoarjo'))
        self.assertTrue(system.endswith('Jangan tawarkan luar Sidoarjo'))
        size_only = knowledge(preferences={self.BUYER_SALES: {'strict_size': True}}).for_pair(self.BUYER, self.LISTING, [], {}, [self.BUYER_SALES], [])
        text = ai_review.system_text(self.item(size_only))
        self.assertIn('- Strict size:', text)
        self.assertNotIn('- Strict location:', text)
        self.assertNotIn('Custom AI Review prompt', text)
        notes = knowledge(preferences={self.BUYER_SALES: {'review_instructions': 'Exact only'}}).for_pair(self.BUYER, self.LISTING, [], {}, [self.BUYER_SALES], [])
        self.assertEqual(ai_review.system_text(self.item(notes)), ai_review.SYSTEM_PROMPT + '\n\nCustom AI Review prompt for this sales:\nExact only')
        long_prompt = 'x' * 4000
        custom = knowledge(preferences={self.BUYER_SALES: {'review_instructions': long_prompt}}).for_pair(self.BUYER, self.LISTING, [], {}, [self.BUYER_SALES], [])
        self.assertTrue(ai_review.system_text(self.item(custom)).endswith(long_prompt))


class PromptRollbackTests(unittest.TestCase):
    """XM_AI_REVIEW_PROMPT=review-v5 switches back to the review-v5 prompt without a deploy."""
    SALES = '628165445606'
    BUYER, LISTING = 'Cari tanah Sidoarjo LT 1000', 'Dijual tanah Kota Batu LT 12.000'
    V5_PROMPT_SHA = '2f67b9522f430cf1aed14c6e0d5da477997de9b17d9411398c114a9198702b55'  # review-v5 SYSTEM_PROMPT on main

    def test_default_is_review_v6(self):
        with patch.dict(os.environ, {'XM_AI_REVIEW_PROMPT': ''}):
            self.assertEqual((ai_review.active_prompt_version(), ai_review.system_prompt()), ('review-v9', ai_review.SYSTEM_PROMPT))
            self.assertEqual(ai_review.prompt_version_for('deepseek/deepseek-v4.1-flash'), 'review-v9')

    def test_review_v5_switch(self):
        prefs = {self.SALES: {'price_up_pct': 20.0, 'strict_location': True, 'strict_size': True, 'review_instructions': 'Exact only'}}
        with patch.dict(os.environ, {'XM_AI_REVIEW_PROMPT': 'review-v5'}):
            self.assertEqual(hashlib.sha256(ai_review.system_prompt().encode()).hexdigest(), self.V5_PROMPT_SHA)
            self.assertEqual(ai_review.active_prompt_version(), 'review-v5')
            facts = knowledge(preferences=prefs).for_pair(self.BUYER, self.LISTING, [], {}, [self.SALES], [])
            text = knowledge_text(facts)
            self.assertNotIn('Strict', text)
            self.assertNotIn('when there is no maximum', text)
            self.assertIn("Tolerances (preference of the buyer's sales): price up to 20 %", text)
            item = {'direction': 'buyer', 'buyer_text': self.BUYER, 'listing_text': self.LISTING, 'custom_prompt': '',
                    'hints': {'buyer': {}, 'listing': {}, 'explanation': [], 'knowledge': facts}}
            self.assertEqual(ai_review.system_text(item), ai_review.SYSTEM_PROMPT_V5)
            # Same cache key as review-v5 had for these tolerances.
            self.assertEqual(set(tolerance_values(facts)), {'price_up_pct', 'land_down_pct', 'land_up_pct', 'building_down_pct', 'building_up_pct', 'hot_floor_pct'})
            self.assertEqual(ai_review.sales_batches(MagicMock(), [item]), [(None, [item])])  # no split per sales

    def test_review_v5_ignores_a_sales_that_has_only_strict_mode(self):
        # Exact rollback: a number with only a strict mode or a custom prompt is no preference in review-v5, so the
        # listing's sales tolerances (or the company's) apply as they did before review-v6.
        rows = [{'phone': '083', 'strict_size': True, 'review_instructions': 'x', 'price_up_pct': None, 'land_down_pct': None,
                 'land_up_pct': None, 'building_down_pct': None, 'building_up_pct': None, 'strict_location': False},
                {'phone': '082', 'strict_size': False, 'review_instructions': None, 'price_up_pct': None, 'land_down_pct': None,
                 'land_up_pct': 5, 'building_down_pct': None, 'building_up_pct': None, 'strict_location': True}]
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = rows
        self.assertEqual(sales_preferences(conn, 'c'), {'083': {'strict_size': True, 'review_instructions': 'x'},
                                                         '082': {'land_up_pct': 5.0, 'strict_location': True}})
        legacy = sales_preferences(conn, 'c', strict=False)
        self.assertEqual(legacy, {'082': {'land_up_pct': 5.0}})
        tolerance = knowledge(preferences=legacy).tolerance_for(['083'], ['082'])
        self.assertEqual((tolerance['land_up_pct'], tolerance['source'], tolerance['phone']), (5.0, 'listing_sales', '082'))

    def test_review_v5_token_estimate_uses_the_shorter_prompt(self):
        with patch.dict(os.environ, {'XM_AI_REVIEW_PROMPT': 'review-v5'}):
            legacy = ai_review.system_tokens()
        with patch.dict(os.environ, {'XM_AI_REVIEW_PROMPT': ''}):
            self.assertEqual(ai_review.system_tokens(), ai_review.SYSTEM_TOKENS)
        self.assertLess(legacy, ai_review.SYSTEM_TOKENS)


if __name__ == '__main__':
    unittest.main()


class IPv4FirstTests(unittest.TestCase):
    """OpenRouter connections try IPv4 before IPv6 (the production server's IPv6 route only times out)."""

    def test_ipv4_addresses_come_first(self):
        import socket
        v6a, v4a, v6b, v4b = ((socket.AF_INET6, 1, 6, '', ('::1', 443, 0, 0)), (socket.AF_INET, 1, 6, '', ('1.1.1.1', 443)),
                              (socket.AF_INET6, 1, 6, '', ('::2', 443, 0, 0)), (socket.AF_INET, 1, 6, '', ('2.2.2.2', 443)))
        self.assertEqual(ai_review.ipv4_first([v6a, v4a, v6b, v4b]), [v4a, v4b, v6a, v6b])

    def test_connect_falls_back_and_uses_a_short_connect_timeout(self):
        import socket
        infos = [(socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('::1', 443, 0, 0)), (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('1.1.1.1', 443))]
        tried = []

        class FakeSocket:
            def __init__(self, family, kind, proto):
                self.family, self.timeouts = family, []

            def settimeout(self, value):
                self.timeouts.append(value)

            def connect(self, address):
                tried.append(address[0])
                if self.family == socket.AF_INET:
                    raise OSError('IPv4 refused')

            def close(self):
                pass

        with patch('socket.getaddrinfo', return_value=infos), patch('socket.socket', FakeSocket):
            sock = ai_review.connect_ipv4_first('openrouter.ai', 443, 60, connect_timeout=5)
        self.assertEqual(tried, ['1.1.1.1', '::1'])  # IPv4 first, then IPv6
        self.assertEqual(sock.timeouts, [5, 60])  # short connect timeout, then the request timeout
