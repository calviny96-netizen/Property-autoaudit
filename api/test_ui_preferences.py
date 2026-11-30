"""UI/MCP preference endpoints backed by an isolated PostgreSQL database."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from harness import ServerTestCase


MATCH = '/preferences/match'
RATE = '/preferences/ai-review'
PLACES = '/preferences/locations'


def pair():
    return {'direction': 'buyer', 'source_id': str(uuid4()), 'target_id': str(uuid4()), 'status': 'warm'}


class UiPreferencesTests(ServerTestCase):
    def test_concurrent_basket_updates_and_retry_leave_other_preferences_intact(self):
        _, company_admin, client = self.make_company('Selection')
        second_session = self.client(company_admin['email'], 'isolation-user-pass')
        first, second = pair(), pair()
        self.assertEqual(self.call(client, MATCH), {'basket': None, 'export_format': None, 'custom_status_hint_seen': None})
        self.call(client, '/preferences', 'PUT', {'direction': 'property', 'statuses': ['warm']})
        self.call(client, MATCH, 'PATCH', {'export_format': 'single'})
        self.call(client, MATCH, 'PATCH', {'export_format': 'grouped', 'custom_status_hint_seen': True, 'if_unset': True})
        with ThreadPoolExecutor(max_workers=2) as pool:
            added = [pool.submit(self.call, session, MATCH + '/basket/add', 'POST', {'items': [item]})
                     for session, item in [(client, first), (second_session, second)]]
            self.assertEqual([result.result()['added'] for result in added], [1, 1])
        retry = self.call(client, MATCH + '/basket/add', 'POST', {'items': [first, first]})
        self.assertEqual((retry['added'], retry['skipped']), (0, 0))
        self.assertEqual({item['source_id'] for item in retry['basket']}, {first['source_id'], second['source_id']})
        key = f"buyer:{first['source_id']}:{first['target_id']}"
        removed = self.call(client, MATCH + '/basket/remove', 'POST', {'keys': [key]})
        self.assertEqual([item['source_id'] for item in removed['basket']], [second['source_id']])
        self.assertEqual(self.call(client, MATCH + '/basket', 'DELETE'), {'basket': []})
        self.assertEqual(self.call(client, MATCH + '/basket/add', 'POST', {'items': [first], 'if_unset': True}),
                         {'basket': [], 'added': 0, 'skipped': 0})
        self.assertEqual(self.call(client, MATCH), {'basket': [], 'export_format': 'single', 'custom_status_hint_seen': True})
        self.assertEqual(self.call(client, '/preferences'), {'direction': 'property', 'statuses': ['warm']})

    def test_company_and_actor_scope_during_platform_admin_impersonation(self):
        _, first, company_client = self.make_company('First')
        _, second, _ = self.make_company('Second')
        self.call(self.admin, MATCH, 'PATCH', {'export_format': 'single'}, owner=first)
        self.assertEqual(self.call(self.admin, MATCH, owner=first)['export_format'], 'single')
        self.assertIsNone(self.call(self.admin, MATCH, owner=second)['export_format'])
        self.assertIsNone(self.call(company_client, MATCH)['export_format'])
        self.call(company_client, MATCH, owner=second, status=403)

    def test_rate_and_location_preferences_follow_feature_grants(self):
        _, company, admin = self.make_company('Settings')
        _, member = self.make_member(admin)
        self.call(member, PLACES, status=403)
        self.call(member, RATE, status=403)
        self.call(admin, RATE, 'PATCH', {'usd_idr_rate': 17000}, status=403)
        self.assertEqual(self.call(admin, PLACES), {'ignored': None})
        self.assertEqual(self.call(admin, PLACES, 'PATCH', {'ignore': ['a', 'b', 'a']}), {'ignored': ['a', 'b']})
        self.assertEqual(self.call(admin, PLACES, 'PATCH', {'restore': ['a']}), {'ignored': ['b']})
        self.assertEqual(self.call(self.admin, PLACES, owner=company), {'ignored': None})
        self.call(self.admin, RATE, 'PATCH', {'usd_idr_rate': 17000}, owner=company)
        self.assertEqual(self.call(self.admin, RATE), {'usd_idr_rate': 17000, 'configured': True})
        self.assertEqual(self.call(admin, RATE), {'usd_idr_rate': None, 'configured': False})
        self.assertEqual(self.call(self.admin, RATE, 'PATCH', {'usd_idr_rate': None}),
                         {'usd_idr_rate': None, 'configured': True})
        self.assertEqual(self.call(self.admin, RATE, 'PATCH', {'usd_idr_rate': 18000, 'if_unset': True}),
                         {'usd_idr_rate': None, 'configured': True})
