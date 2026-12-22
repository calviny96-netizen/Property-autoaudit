"""Home and its PDF: the whole market next to the own team (market_report, market_pdf)."""
import os
import unittest
from datetime import date, datetime, timedelta
from io import BytesIO
from unittest.mock import patch
from urllib.parse import urlencode

import market_pdf
import market_report as mr
from dashboard import resolve_period
from harness import ServerTestCase
from parser import _glossary_model

REGIONS = mr.Regions(_glossary_model(None).places)
TEAM_PHONE = '6281234567890'
WEEK = {'period': 'custom', 'date_from': '2026-10-05', 'date_to': '2026-10-11'}


def row(*locations, kind='house', deal='sale', **extra):
    return {'locations': list(locations), 'primary_category': kind, 'categories': [kind], 'transaction_type': deal, **extra}


class CalculationTests(unittest.TestCase):
    def test_a_neighbourhood_counts_for_its_region(self):
        result = mr.demand([row('surabaya barat'), row('citraland'), row('graha famili', 'citraland'), row('rungkut'), row('surabaya'), row(), row('zzz tempat')],
                           [row('citraland')], [row('citraland'), row('rungkut')], REGIONS)
        counts = {r['key']: (r['buyers'], r['buyers_prev'], r['stock']) for r in result['regions']}
        self.assertEqual(counts, {'surabaya barat': (3, 1, 1), 'surabaya timur': (1, 0, 1), 'surabaya': (1, 0, 0)})
        self.assertEqual((result['no_location'], result['unknown_location']), (1, 1))
        self.assertEqual(result['regions'][0]['change'], 200.0)

    def test_the_smaller_cities_add_up_without_counting_a_buyer_twice(self):
        names = ['surabaya barat', 'surabaya timur', 'surabaya selatan', 'surabaya pusat', 'surabaya utara', 'sidoarjo', 'gresik']
        buyers = [row(name) for name in names for _ in range(3)] + [row('malang', 'mojokerto'), row('malang')]
        rows = mr.demand(buyers, [], [], REGIONS)['regions']
        self.assertEqual(len(rows), mr.MAX_REGIONS + 1)
        self.assertEqual((rows[-1]['key'], rows[-1]['buyers']), ('other', 2))

    def test_area_panels_never_list_a_whole_region(self):
        buyers = [row('surabaya barat', 'citraland'), row('citraland'), row('graha famili')]
        regions = mr.demand(buyers, [], [], REGIONS)['regions']
        panels = mr.area_panels(buyers, [row('citraland', 'surabaya barat')], REGIONS, regions)
        self.assertEqual([(p['region'], [(a['key'], a['buyers'], a['stock']) for a in p['rows']]) for p in panels],
                         [('surabaya barat', [('citraland', 2, 1), ('graha famili', 1, 0)])])

    def test_opportunities_need_three_buyers_and_a_shortage(self):
        buyers = [row('citraland', deal='rent')] * 3 + [row('citraland', deal='both')] + [row('rungkut')] * 2 + [row('manyar')] * 3
        stock = [row('citraland', deal='rent')] + [row('manyar')] * 3
        found = [(o['area'], o['category'], o['transaction'], o['buyers'], o['stock'], o['short']) for o in mr.opportunities(buyers, stock, REGIONS)]
        self.assertEqual(found, [('citraland', 'house', 'rent', 4, 1, 3)])

    def test_reposts_are_posts_and_not_buyers(self):
        moment = datetime(2026, 10, 5, 9)
        def doc(entity, chat, when, author='A', own=False):
            return {'entity_id': entity, 'chat_id': chat, 'sent_at': when, 'author': author, 'own': own}
        rows = [doc(1, 'g1', moment - timedelta(days=3)), doc(1, 'g1', moment), doc(1, 'g1', moment, own=True), doc(1, 'g2', moment),
                doc(2, 'g1', moment + timedelta(hours=1))]
        posts, buyers, own = mr.buyer_period(rows, date(2026, 10, 5), date(2026, 10, 11))
        self.assertEqual((len(posts), set(buyers), own), (3, {1, 2}, {1}))     # the second export of g1 is the same post

    def test_series_lines_up_with_the_period_before(self):
        info = resolve_period('custom', '2026-10-05', '2026-10-11')
        def at(day, hour=9):
            return {'sent_at': datetime(2026, 10, day, hour)}
        series = mr.post_series([at(5), at(5, 10), at(11)], [{'sent_at': datetime(2026, 9, 28, 8)}, at(4)], info)
        self.assertEqual((series['current'], series['previous']), ([2, 0, 0, 0, 0, 0, 1], [1, 0, 0, 0, 0, 0, 1]))
        self.assertEqual(mr.hour_matrix([at(5), at(11)])[6][9], 1)

    def test_months_of_unequal_length_still_line_up(self):
        for period in ('month', 'last_month', 'week', 'last_week', 'last30'):
            info = resolve_period(period)
            self.assertLess(info['prev_end'], info['start'])        # _market_listings relies on it
            series = mr.post_series([], [{'sent_at': datetime.combine(info['prev_end'], datetime.min.time())}], info)
            self.assertEqual(len(series['current']), len(series['previous']))

    def test_stock_age_limits(self):
        today = date(2026, 10, 31)
        self.assertEqual(mr.stock_ages([today - timedelta(days=n) for n in (0, 7, 8, 30, 31)], today), {'week': 2, 'month': 2, 'old': 1})

    def test_a_number_is_never_printed_as_name_and_phone(self):
        from collections import Counter
        group = {'names': Counter(), 'phones': Counter()}
        self.assertEqual(mr.poster_label(TEAM_PHONE, group, 'sales', {TEAM_PHONE: '081234567890'}), ('+62 812-3456-7890', ''))
        self.assertEqual(mr.poster_label(TEAM_PHONE, group, 'sales', {TEAM_PHONE: 'Budi'}), ('Budi', '+62 812-3456-7890'))
        self.assertEqual(mr.poster_label('', group, 'phone', {}), ('Tanpa nomor HP', ''))


class PdfTextTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual([market_pdf.area(*pair) for pair in ((14000, 14000), (58.5, None), (90, 120), (106.865, None), (None, None))],
                         ['14.000', '58,5', '90–120', '106,9', '-'])
        self.assertEqual(market_pdf.clean('Budi 🏠 Property'), 'Budi Property')
        base = dict.fromkeys(('price_min', 'price_max', 'price_basis', 'rent_price_min', 'rent_price_max', 'rent_price_basis'))
        self.assertEqual(market_pdf.price({**base, 'transaction_type': 'sale', 'price_min': 2.4e9}), 'Jual Rp2,4 M')
        self.assertEqual(market_pdf.price({**base, 'transaction_type': 'both', 'price_min': 1e9, 'rent_price_min': 45e6}), 'Jual Rp1 M · Sewa Rp45 jt/th')
        self.assertEqual(market_pdf.price({**base, 'transaction_type': 'sale'}), '-')


class ReportTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.company, self.user, self.boss = self.make_company('Market report')
        self.member, self.staff = self.make_member(self.boss, 'Staff')

    def report(self, client=None, **params):
        return self.call(client or self.staff, '/dashboard/report?' + urlencode({**WEEK, **params}))

    def pages(self, **params):
        from pypdf import PdfReader
        content = self.call(self.staff, '/dashboard/export.pdf?' + urlencode({**WEEK, **params}))
        self.assertTrue(content.startswith(b'%PDF'))
        return [page.extract_text() for page in PdfReader(BytesIO(content)).pages]

    def fill(self):
        self.process(self.upload(self.user, messages=[
            ('Buyer request rumah Citraland LT 100 Budget 2 M', '~ Rina', '2026-10-05T09:00:00'),
            ('Buyer request rumah Citraland LT 100 Budget 2 M', '~ Rina', '2026-10-07T21:00:00'),      # repost
            ('Dicari sewa rumah Graha Famili budget 80 jt per tahun', '~ Dodi', '2026-10-06T09:00:00'),
            ('Buyer request ruko Rungkut budget max 4 M\nHub Budi 081234567890', '~ Budi', '2026-10-08T09:00:00'),
            ('Buyer request tanah Sidoarjo LT 500 budget 6 M', '~ Eko', '2026-09-30T09:00:00'),          # the week before
            ('Dijual rumah Citraland LT 100 Harga 1,8 M\nContact: Budi 081234567890', '~ Budi', '2026-10-06T10:00:00'),
            ('Dijual ruko Rungkut LT 60 LB 120 Harga 3,5 M\nInfo: Andi 081299990000', '~ Andi', '2026-10-07T10:00:00'),
        ]))

    def watch(self):
        self.call(self.boss, '/stock/tracked', 'PUT', {'phones': [TEAM_PHONE], 'labels': {TEAM_PHONE: 'Budi'}})
        self.call(self.boss, '/company/settings', 'PUT', {'listing_group_by': 'sales', 'matching_mode': 'sales'})

    def test_market_counts_everyone_and_team_only_the_watchlist(self):
        self.watch()
        self.fill()
        data = self.report()
        market, team = data['market'], data['team']
        self.assertEqual({k: v['value'] for k, v in market['cards'].items()}, {'buyers': 3, 'posts': 4, 'senders': 3, 'listings': 2})
        self.assertEqual({k: v['previous'] for k, v in market['cards'].items()}, {'buyers': 1, 'posts': 1, 'senders': 1, 'listings': 0})
        self.assertEqual({r['key']: r['buyers'] for r in market['regions']}, {'surabaya barat': 2, 'surabaya timur': 1})
        self.assertEqual(market['source']['chats'], 1)
        self.assertEqual(sum(market['posts']['current']), 4)
        self.assertEqual(sum(map(sum, market['hours'])), 4)
        self.assertEqual((team['mode'], team['everyone'], team['numbers']), ('sales', False, 1))
        self.assertEqual({k: v['value'] for k, v in team['cards'].items() if k != 'matches'}, {'buyers': 1, 'listings': 1, 'ready': 1})
        self.assertEqual([(s['label'], s['ready'], s['listings'], s['buyers']) for s in team['sales']], [('Budi', 1, 1, 1)])
        self.assertNotIn('recent', team['sales'][0])
        # Home, its older endpoint and the PDF print the same team numbers.
        overview = self.call(self.staff, '/dashboard/overview?' + urlencode(WEEK))
        self.assertEqual(overview['kpi'], data['overview']['kpi'])
        self.assertEqual((overview['kpi']['buyers'], overview['kpi']['listings']), (1, 1))
        self.assertEqual(team['cards']['matches']['value'], overview['matches']['hot'] + overview['matches']['warm'])
        text = self.pages()
        self.assertIn('Permintaan market dan stok tim', text[0])
        self.assertIn('Surabaya Barat paling dicari: 2 dari 3 buyer', text[0])
        self.assertIn(f'Hal. 1 dari {len(text)}', text[0])
        self.assertIn('Lampiran: listing per sales', text[-1])
        self.assertIn('Citraland', text[-1])

    def test_a_shorter_earlier_month_leaves_out_the_days_between(self):
        # Oct 1-10 is compared with Sep 21-30 as a custom period, but "this month" stops early in the month before.
        self.process(self.upload(self.user, messages=[
            ('Dijual rumah Citraland LT 100 Harga 1,8 M', '~ Budi', '2026-09-03T10:00:00'), ('Dijual ruko Rungkut LT 60 Harga 3,5 M', '~ Andi', '2026-09-25T10:00:00'),
            ('Dijual gudang Margomulyo LT 900 Harga 9 M', '~ Andi', '2026-10-05T10:00:00')]))
        from db import connect
        from tenant import workspace_scope
        info = {'start': date(2026, 10, 1), 'end': date(2026, 10, 10), 'prev_start': date(2026, 9, 1), 'prev_end': date(2026, 9, 10)}
        with workspace_scope(self.company['company_id']), connect() as conn:
            mr._load_market_docs(conn, info['prev_start'], info['end'], ('', []))
            self.assertEqual(mr._market_listings(conn, info), (1, 1))

    def test_without_keywords_the_team_is_the_market(self):
        self.fill()
        data = self.report()
        self.assertTrue(data['team']['everyone'])
        self.assertEqual(data['team']['cards']['buyers'], data['market']['cards']['buyers'])
        self.assertEqual(data['team']['regions'], data['market']['regions'])

    def test_empty_watchlist_leaves_the_market(self):
        self.watch()
        self.fill()
        self.call(self.boss, '/stock/tracked', 'PUT', {'phones': []})
        data = self.report()
        self.assertEqual((data['market']['cards']['buyers']['value'], data['team']['cards']['buyers']['value'], data['team']['sales']), (3, 0, []))
        self.assertGreaterEqual(len(self.pages()), 6)

    def test_every_period_draws_a_pdf_without_data(self):
        for period in ('week', 'last_week', 'month', 'last_month', 'last30'):
            with self.subTest(period):
                self.assertEqual(self.report(period=period, date_from='', date_to='')['facts'], [])
                self.assertEqual(len(self.pages(period=period, date_from='', date_to='')), 6)
        self.assertEqual(len(self.pages(date_from='2026-01-01', date_to='2026-10-11')), 6)
        self.call(self.staff, '/dashboard/report?period=nonsense', status=422)
        self.call(self.staff, '/dashboard/report?period=custom&date_from=bad', status=400)

    def test_private_to_the_company(self):
        self.fill()
        _, _, other = self.make_company('Other')
        data = self.report(other)
        self.assertEqual((data['market']['cards']['buyers']['value'], data['market']['source']['messages'], data['team']['sales']), (0, 0, []))

    def test_refresh_reads_new_uploads(self):
        self.fill()
        self.assertEqual(self.report()['market']['cards']['buyers']['value'], 3)
        self.process(self.upload(self.user, messages=[('Buyer request gudang Margomulyo budget 9 M', '~ Tono', '2026-10-09T09:00:00')], agent='Second'))
        fresh = self.report(refresh='true')
        self.assertEqual((fresh['market']['cards']['buyers']['value'], fresh['overview']['kpi']['buyers']), (4, 4))

    def test_the_switch_brings_the_old_home_and_pdf_back(self):
        self.fill()
        with patch.dict(os.environ, {'XM_MARKET_REPORT': '0'}):
            data = self.report()
            self.assertEqual((set(data), data['enabled']), ({'enabled', 'overview'}, False))
            self.assertIn('Laporan Dashboard', self.pages()[0])


if __name__ == '__main__':
    unittest.main()
