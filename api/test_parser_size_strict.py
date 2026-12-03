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


if __name__ == '__main__':
    unittest.main()
