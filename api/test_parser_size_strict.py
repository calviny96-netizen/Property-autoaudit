import unittest

from parser import parse_message


class MinimumRangeKeepsMaximum(unittest.TestCase):
    """"minim 2000- 2500" is a range: the maximum must survive (a 12,000 m² listing is not a fit)."""

    def test_min_word_followed_by_range(self):
        cases = {
            'Dicari gudang surabaya\nluas bangunan minim 2000- 2500\nbudget 20M': ('building', 2000, 2500),
            'Dicari gudang\nluas bangunan minim 2200- 2500': ('building', 2200, 2500),
            'Dicari gudang\nLB min 2000-2500': ('building', 2000, 2500),
            'Dicari gudang\nLB minimum 1500 - 2000 m2': ('building', 1500, 2000),
            'Dicari tanah\nLT minimal 2000 s/d 3000': ('land', 2000, 3000),
            'Dicari tanah\nluas tanah minim 2000-2500': ('land', 2000, 2500),
            'Dicari tanah\nLT minimum 2000-3000': ('land', 2000, 3000),
        }
        for text, (kind, lo, hi) in cases.items():
            with self.subTest(text=text):
                doc = parse_message(text)
                got = (doc.building_area_min, doc.building_area_max) if kind == 'building' else (doc.land_area_min, doc.land_area_max)
                self.assertEqual(got, (lo, hi))

    def test_plain_minimum_stays_open_ended(self):
        for text, kind in (('Dicari tanah\nLT min 2000', 'land'), ('Dicari gudang\nluas bangunan minim 3000 m2', 'building'),
                           ('Dicari tanah\nLT minimal 450', 'land')):
            with self.subTest(text=text):
                doc = parse_message(text)
                got = (doc.building_area_min, doc.building_area_max) if kind == 'building' else (doc.land_area_min, doc.land_area_max)
                self.assertIsNotNone(got[0])
                self.assertIsNone(got[1])

    def test_minimum_and_maximum_words(self):
        for text, expected in (('Dicari pabrik\nLuas tanah minimum 1 hektar dan maximum 2 hektar', (10000, 20000)),
                               ('Dicari rumah\nLuas minimum 300m', (300, None)),
                               ('Dicari tanah\nLT maximum 500', (None, 500))):
            with self.subTest(text=text):
                doc = parse_message(text)
                self.assertEqual((doc.land_area_min, doc.land_area_max), expected)

    def test_frontage_minimum_is_not_the_area(self):
        doc = parse_message('BUYER LAHAN INDUSTRI\nLT5000-9000 ┃ lebar min40-50 ┃ panjang min120-150 (rasio 1:3)')
        self.assertEqual((doc.land_area_min, doc.land_area_max), (5000, 9000))

    def test_floor_count_after_dash_is_not_a_maximum(self):
        doc = parse_message('Dicari rumah\nLB min 220 - 2 lantai')
        self.assertEqual((doc.building_area_min, doc.building_area_max), (220, None))

    def test_range_after_min_with_units_and_other_connectors(self):
        cases = {
            'Dicari tanah\nLuas Tanah minim 700 m² - 1200 m²': (700, 1200),
            'Dicari tanah\nluas tanah minimal 500m2 -1200m2': (500, 1200),
            'Dicari tanah\nLUAS MIN 300AN- 400AN': (300, 400),
            'Dicari tanah\nLuas tanah min 250an-300an': (250, 300),
            'Dicari tanah\nLT min 3000 m2 sampai 5000 m2': (3000, 5000),
            'Dicari tanah\nLT min 2000 s.d 2500': (2000, 2500),
            'Dicari tanah\nLT minimal 2000 hingga 2500': (2000, 2500),
            'Dicari tanah\nLT minimal 2000 sampai dengan 2500': (2000, 2500),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                doc = parse_message(text)
                self.assertEqual((doc.land_area_min, doc.land_area_max), expected)

    def test_range_with_units_on_both_ends(self):
        for text in ('Dicari tanah\nLT 3000 m2 - 5000 m2', 'Dicari tanah\nLT 3000 m2 s/d 5000 m2', 'Dicari tanah\nLT 3000 s.d 5000'):
            with self.subTest(text=text):
                doc = parse_message(text)
                self.assertEqual((doc.land_area_min, doc.land_area_max), (3000, 5000))

    def test_price_or_count_after_min_is_not_a_maximum(self):
        for text, kind in (('Dicari tanah\nLT min 100 - 200 jt', 'land'), ('Dicari tanah\nLT min 100 - 200 juta', 'land'),
                           ('Dicari rumah\nLB min 100 - 150 kamar', 'building'), ('Dicari rumah\nLB min 1000 - 250.000/m2', 'building'),
                           ('Dicari rumah\nLB min 1000 - 5.000.000', 'building'), ('Dicari rumah\nLB min 1000 - 2500000000', 'building'),
                           ('Dicari rumah\nLB min 220 - 2 lantai', 'building')):
            with self.subTest(text=text):
                doc = parse_message(text)
                got = (doc.building_area_min, doc.building_area_max) if kind == 'building' else (doc.land_area_min, doc.land_area_max)
                self.assertIsNotNone(got[0])
                self.assertIsNone(got[1])

    def test_frontage_numbers_after_a_single_area_are_not_the_area(self):
        for text in ('Dicari tanah\nLT5000 ┃ lebar min40-50 ┃ panjang min120-150', 'Dicari tanah\nLT 5000 ┃ lebar 40-50',
                     'Dicari tanah\nLT 5000 ┃ lebar min 40'):
            with self.subTest(text=text):
                doc = parse_message(text)
                self.assertEqual((doc.land_area_min, doc.land_area_max), (5000, 5000))

    def test_range_of_the_second_line_does_not_leak(self):
        doc = parse_message('Dicari tanah\nLT 500 m2\nLB 300 m2')
        self.assertEqual(((doc.land_area_min, doc.land_area_max), (doc.building_area_min, doc.building_area_max)), ((500, 500), (300, 300)))


class NegatedStrictLocation(unittest.TestCase):
    def test_tidak_harus_and_bisa_luar_are_not_strict(self):
        text = ('Dicari gudang\ntdk harus surabaya, bisa luar surabaya ( max 1.5jam dr surabaya ) seperti gempol, pandaan, '
                'gresik dll\nLB 2000')
        doc = parse_message(text)
        self.assertFalse(doc.location_strict)
        self.assertEqual(doc.strict_locations, [])

    def test_negation_variants(self):
        for neg in ('tidak harus', 'tdk harus', 'gak harus', 'ga harus', 'nggak harus'):
            with self.subTest(neg=neg):
                doc = parse_message(f'Dicari rumah\n{neg} sidoarjo\nLB 200')
                self.assertFalse(doc.location_strict)

    def test_real_strict_phrases_stay_strict(self):
        for text, place in (('Dicari gudang harus surabaya\nLB 2000', 'surabaya'),
                            ('Dicari rumah hanya sidoarjo\nLB 200', 'sidoarjo'),
                            ('Dicari rumah sidoarjo saja\nLB 200', 'sidoarjo')):
            with self.subTest(text=text):
                doc = parse_message(text)
                self.assertTrue(doc.location_strict)
                self.assertEqual(doc.strict_locations, [place])


    def test_refused_outside_stays_strict(self):
        for text in ('wajib sidoarjo, tidak bisa di luar sidoarjo', 'harus sidoarjo, tdk boleh luar sidoarjo',
                     'harus sidoarjo, gak bisa luar kota', 'hanya sidoarjo, tidak boleh di luar sidoarjo',
                     'wajib sidoarjo, ga bs luar sidoarjo', 'wajib sidoarjo, nggak bisa luar sidoarjo', 'harus sidoarjo, bisa luar biasa'):
            with self.subTest(text=text):
                doc = parse_message(f'Dicari rumah\n{text}')
                self.assertTrue(doc.location_strict)
                self.assertEqual(doc.strict_locations, ['sidoarjo'])

    def test_allowed_outside_lifts_the_place_it_names(self):
        for text in ('harus sidoarjo, bisa luar sidoarjo asal dekat', 'harus di sidoarjo. boleh luar sidoarjo kalau murah',
                     'tdk harus sidoarjo, bisa luar sidoarjo'):
            with self.subTest(text=text):
                doc = parse_message(f'Dicari rumah\n{text}')
                self.assertFalse(doc.location_strict)
                self.assertEqual(doc.strict_locations, [])
        # Another place is allowed: Sidoarjo stays exclusive, as on two separate lines.
        for text in ('harus sidoarjo, boleh luar surabaya', 'harus sidoarjo\nboleh luar surabaya'):
            with self.subTest(text=text):
                self.assertEqual(parse_message(f'Dicari rumah\n{text}').strict_locations, ['sidoarjo'])

    def test_not_only_is_not_strict(self):
        for text in ('tidak hanya di sidoarjo saja', 'tidak harus sidoarjo saja', 'gak hanya sidoarjo saja'):
            with self.subTest(text=text):
                self.assertFalse(parse_message(f'Dicari rumah\n{text}').location_strict)

    def test_real_marker_after_a_negated_one_counts(self):
        for text, places in (('ga harus baru harus sidoarjo', ['sidoarjo']), ('tidak harus baru, harus sidoarjo', ['sidoarjo']),
                             ('ga harus sidoarjo; harus malang', ['malang'])):
            with self.subTest(text=text):
                self.assertEqual(parse_message(f'Dicari rumah\n{text}').strict_locations, places)


class LocationIndexReadsStrictTextLikeTheParser(unittest.TestCase):
    """location_index.compare falls back to the request text when the parser lists no strict place."""

    def strict(self, text):
        import location_index
        return bool(location_index._STRICT_TEXT.search(text)) and not location_index._OUTSIDE_OK.search(text)

    def test_negated_or_allowed_is_not_strict(self):
        for text in ('tidak harus di citraland, bisa luar', 'tdk harus di citraland', 'gak wajib di surabaya',
                     'harus di citraland, boleh luar citraland'):
            with self.subTest(text=text):
                self.assertFalse(self.strict(text))

    def test_real_insistence_is_strict(self):
        for text in ('harus di citraland', 'hanya di sidoarjo, tidak bisa luar sidoarjo', 'tidak mau lokasi lain'):
            with self.subTest(text=text):
                self.assertTrue(self.strict(text))


if __name__ == '__main__':
    unittest.main()
