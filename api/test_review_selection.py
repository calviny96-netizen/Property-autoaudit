"""AI Review: which pairs of the scan a start reviews first (ai_review.prioritise)."""
import os
import unittest
from unittest.mock import patch

import ai_review

PLACED = ['Purpose: buy ✓', 'Inside Surabaya Timur: Manyar']
UNPLACED = ['Purpose: buy ✓', 'Needs check: requested location not confirmed']


def pair(name, buyer, status='custom', explanation=PLACED, direction='property'):
    buyer_row = {'id': f'b-{buyer}', 'raw_text': f'buyer {buyer}', 'public_id': f'B-{buyer}'}
    listing_row = {'id': f'l-{name}', 'raw_text': f'listing {name}', 'public_id': f'L-{name}'}
    source, target = (buyer_row, listing_row) if direction == 'buyer' else (listing_row, buyer_row)
    return {'name': name, 'direction': direction, 'source': source, 'target': {**target, 'explanation': explanation},
            'status': status, 'rank': 0, 'group': {}}


def names(pairs):
    return [item['name'] for item in pairs]


class PrioritiseTests(unittest.TestCase):
    def test_hot_and_warm_stay_first_and_are_never_held_back(self):
        pairs = [pair(f'h{i}', 'one', 'hot') for i in range(4)] + [pair('w', 'one', 'warm'), pair('c', 'two')]
        ordered, held = ai_review.prioritise(pairs, cap=2)
        self.assertEqual(names(ordered), ['h0', 'h1', 'h2', 'h3', 'w', 'c'])
        self.assertEqual(held, {'over_cap': 0, 'location_unconfirmed': 0})

    def test_one_buyer_cannot_fill_the_start(self):
        """The 26-listings-for-one-message case: the other buyers come before that buyer's sixth pair."""
        pairs = [pair(f'junk{i}', 'junk') for i in range(26)] + [pair(f'ok{i}', f'buyer{i}') for i in range(10)]
        ordered, held = ai_review.prioritise(pairs, cap=5)
        self.assertEqual(names(ordered)[:15], [f'junk{i}' for i in range(5)] + [f'ok{i}' for i in range(10)])
        self.assertEqual(names(ordered)[15:], [f'junk{i}' for i in range(5, 26)])  # held back, not dropped
        self.assertEqual(held['over_cap'], 21)

    def test_pairs_without_a_confirmed_location_come_after_the_placed_ones(self):
        pairs = [pair('u1', 'a', explanation=UNPLACED), pair('p1', 'b'), pair('u2', 'c', explanation=UNPLACED), pair('p2', 'd'),
                 pair('strict', 'e', explanation=['Location not confirmed — buyer only accepts Bukit Darmo Golf']),
                 pair('named', 'f', explanation=['Needs check: exact location not confirmed (buyer named “Alam Sutera”)']),
                 pair('exact', 'g', explanation=['Needs check: exact location not confirmed'])]
        ordered, held = ai_review.prioritise(pairs, cap=5)
        self.assertEqual(names(ordered), ['p1', 'p2', 'exact', 'u1', 'u2', 'strict', 'named'])
        self.assertEqual(held['location_unconfirmed'], 4)

    def test_a_buyer_gets_more_than_the_cap_only_after_every_other_pair(self):
        pairs = [pair('u0', 'x', explanation=UNPLACED), pair('u1', 'x', explanation=UNPLACED), pair('u2', 'x', explanation=UNPLACED)] \
            + [pair(f'p{i}', 'y') for i in range(4)]
        ordered, held = ai_review.prioritise(pairs, cap=2)
        self.assertEqual(names(ordered), ['p0', 'p1', 'u0', 'u1', 'p2', 'p3', 'u2'])
        self.assertEqual(held, {'over_cap': 3, 'location_unconfirmed': 3})

    def test_the_cap_counts_one_buyer_message_in_both_directions(self):
        pairs = [pair('a', 'same', direction='buyer'), pair('b', 'same'), pair('c', 'same', direction='buyer'), pair('d', 'other')]
        ordered, held = ai_review.prioritise(pairs, cap=2)
        self.assertEqual((names(ordered), held['over_cap']), (['a', 'b', 'd', 'c'], 1))

    def test_hot_pairs_count_towards_the_buyer_cap(self):
        pairs = [pair('h1', 'one', 'hot'), pair('h2', 'one', 'hot'), pair('c1', 'one'), pair('c2', 'two')]
        ordered, _ = ai_review.prioritise(pairs, cap=2)
        self.assertEqual(names(ordered), ['h1', 'h2', 'c2', 'c1'])

    def test_every_pair_is_kept_exactly_once(self):
        pairs = [pair(f'n{i}', f'b{i % 3}', explanation=UNPLACED if i % 2 else PLACED) for i in range(40)]
        ordered, _ = ai_review.prioritise(pairs, cap=3)
        self.assertEqual(sorted(names(ordered)), sorted(names(pairs)))


class SettingTests(unittest.TestCase):
    def test_smart_is_the_default_and_legacy_is_the_way_back(self):
        with patch.dict(os.environ):
            os.environ.pop('XM_AI_REVIEW_SELECTION', None)
            self.assertEqual(ai_review.selection_mode(), 'smart')
        for value, mode in (('legacy', 'legacy'), (' LEGACY ', 'legacy'), ('smart', 'smart'), ('', 'smart'), ('other', 'smart')):
            with patch.dict(os.environ, {'XM_AI_REVIEW_SELECTION': value}):
                self.assertEqual(ai_review.selection_mode(), mode)

    def test_cap_and_pool_have_defaults_and_bounds(self):
        with patch.dict(os.environ):
            for name in ('XM_AI_REVIEW_BUYER_CAP', 'XM_AI_REVIEW_POOL'):
                os.environ.pop(name, None)
            self.assertEqual((ai_review.buyer_cap(), ai_review.pool_factor()), (5, 4))
        with patch.dict(os.environ, {'XM_AI_REVIEW_BUYER_CAP': '3', 'XM_AI_REVIEW_POOL': '99'}):
            self.assertEqual((ai_review.buyer_cap(), ai_review.pool_factor()), (3, 20))
        with patch.dict(os.environ, {'XM_AI_REVIEW_BUYER_CAP': 'x', 'XM_AI_REVIEW_POOL': '0'}):
            self.assertEqual((ai_review.buyer_cap(), ai_review.pool_factor()), (5, 1))


if __name__ == '__main__':
    unittest.main()
