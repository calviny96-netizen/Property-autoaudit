import os
import unittest
from unittest.mock import patch

from parser import parse_bubble

SELLERS = (
    '*JUAL RUMAH WARU REGENCY*\nCari rumah yang nyaman untuk keluarga? Rewwin Waru\nLT 120 LB 90, 3KT\nHarga Rp 700.000.000 nego\nHub 0812xxxx1111',
    '🔥 DIJUAL RUMAH MEWAH KERTAJAYA INDAH REGENCY 🔥\nCari rumah luas, siap huni, dekat kampus?\nLT 200 LB 250\nHarga Rp 5,5M\nWA 0812xxxx2222',
    '🏢 DISEWAKAN RUKO ROYAL PARK REGENCY\nLagi cari ruko untuk usaha? LT 80 LB 160 3 lantai\nRp 120jt/th\n0812xxxx3333',
    '*DI JUAL CEPAT* Apartment Sukolilo Dian Regency\nCocok untuk generasi Z yang mencari hunian. Luas 36 m2, harga Rp 400jt',
    'FOR RENT! RUKO CENTRAL PARK MULYOSARI - BANYAK DICARI\nLT 60 LB 180, harga Rp 90jt/th\n0812xxxx4444',
    '*SEWA CEPAT : RUKO NORTH JUNCTION*\nMAU SEWA 3 Lantai, LT 100, LB 300\nHarga Rp 150jt/th',
    'Dijual Rumah Raya Arjuna\nLT 150 LB 120 SHM\nHrg 27jt/m Nego (Buyer only)\nKonig Property 0812xxxx5555',
    '*DIJUAL CEPAT RUMAH SIAP HUNI* JL LEBAK BULUS II\nLT 300 LB 250 CASH KERAS\nHarga Rp 9M BUYER ONLY',
    'Dijual Rumah Citraland Utama LT 150 LB 100 harga Rp 2,1M. request buyer langsung hubungi',
    '*JUAL URGENT BU REQUEST*\nRumah Darmo Permai LT 200 LB 180 SHM harga Rp 3M nego',
    '*JUAL RUMAH GAYUNG KEBONSARI* (Butuh Cepat Laku)\nLT312 LB 280\n💰 3,5M nego',
)
BUYERS = (
    'Cari rumah Surabaya Barat, budget 2M, yang jual hubungi saya',
    'Buyer request rumah Pakuwon, LT 200 an, budget 3-4M, japri spek',
    'Renter request gudang Margomulyo LB 1000, budget 500jt/th',
    'Hot buyer rumah Surabaya barat LT 250 up budget 4-5M',
    'Mau beli rumah dijual di Darmo, LT 150, budget Rp 2M',
    'WTB rumah Citraland LT 150-200 budget 2.5M, cari sewa juga boleh',
)


class SellerFirst(unittest.TestCase):
    def kinds(self, text):
        return [d.classification for d in parse_bubble(text)]

    def test_seller_texts_are_listings(self):
        for text in SELLERS:
            with self.subTest(text=text[:40]):
                self.assertEqual(self.kinds(text)[0], 'property_listing')

    def test_real_requests_stay_buyer(self):
        for text in BUYERS:
            with self.subTest(text=text[:40]):
                self.assertEqual(self.kinds(text)[0], 'buyer_request')

    def test_seller_with_strong_request_phrase_is_buyer(self):
        text = 'Dijual? Bukan. Buyer request rumah Pakuwon LT 200, budget 3M, japri spek'
        self.assertEqual(self.kinds(text)[0], 'buyer_request')

    def test_mixed_bubble_keeps_each_part(self):
        text = ('1. Buyer request rumah Pakuwon, LT 200, budget 3M\n'
                '2. *JUAL RUMAH GAYUNG KEBONSARI* (Butuh Cepat Laku) LT312 LB 280 harga Rp 3,5M')
        kinds = self.kinds(text)
        self.assertIn('buyer_request', kinds)
        self.assertIn('property_listing', kinds)

    def test_rollback_flag_restores_previous_behaviour(self):
        with patch.dict(os.environ, {'PARSER_SELLER_FIRST': '0'}):
            old = [self.kinds(text)[0] for text in SELLERS]
        new = [self.kinds(text)[0] for text in SELLERS]
        self.assertEqual(set(new), {'property_listing'})
        self.assertIn('buyer_request', old)  # the flag really restores the previous (wrong) answers


if __name__ == '__main__':
    unittest.main()
