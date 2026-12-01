from django.contrib.auth.models import User
from django.test import TestCase
from lxml import etree
from rest_framework.test import APIClient

from core.models import Role, UserRole, SoapRequestLog
from services.soap_client import _mask, _envelope_to_text


class ApiPermissionTests(TestCase):
    def setUp(self):
        self.admin_role, _ = Role.objects.get_or_create(name='Admin')
        self.uw_role, _ = Role.objects.get_or_create(name='Underwriter')
        self.admin = User.objects.create_user('admin1', password='pw-Admin-123')
        UserRole.objects.create(user=self.admin, role=self.admin_role)
        self.uw = User.objects.create_user('uw1', password='pw-Uw-123')
        UserRole.objects.create(user=self.uw, role=self.uw_role)
        SoapRequestLog.objects.create(user=self.admin, operation='op', request_payload='x', status='SUCCESS', duration=0.1)
        SoapRequestLog.objects.create(user=self.uw, operation='op', request_payload='x', status='SUCCESS', duration=0.1)
        self.client = APIClient()

    def test_non_admin_cannot_manage_users_or_roles(self):
        self.client.force_authenticate(self.uw)
        self.assertEqual(self.client.get('/api/users/').status_code, 403)
        self.assertEqual(self.client.post('/api/roles/', {'name': 'Hacker'}).status_code, 403)
        self.assertFalse(Role.objects.filter(name='Hacker').exists())

    def test_admin_can_manage_users(self):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get('/api/users/').status_code, 200)

    def test_logs_scoped_to_own_user_for_non_managers(self):
        self.client.force_authenticate(self.uw)
        data = self.client.get('/api/logs/').json()
        results = data['results'] if isinstance(data, dict) else data
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['user'], self.uw.id)

    def test_soap_execute_requires_role(self):
        nobody = User.objects.create_user('nobody', password='pw-Nobody-123')
        self.client.force_authenticate(nobody)
        resp = self.client.post('/api/soap/execute/getTenderInformation/', {}, format='json')
        self.assertEqual(resp.status_code, 403)

    def test_test_soap_endpoint_removed(self):
        self.assertEqual(self.client.get('/web/test-soap/').status_code, 404)


class LogMaskingTests(TestCase):
    def test_mask_dict(self):
        masked = _mask({'req': {'id': 'UAP', 'password': 'secret', 'n': [{'Password': 'x'}]}})
        self.assertEqual(masked['req']['password'], '***')
        self.assertEqual(masked['req']['n'][0]['Password'], '***')
        self.assertEqual(masked['req']['id'], 'UAP')

    def test_mask_envelope(self):
        env = etree.fromstring(
            '<s:Envelope xmlns:s="urn:s" xmlns:ns="urn:n"><s:Body><ns:req>'
            '<ns:id>UAP</ns:id><ns:password>secret</ns:password></ns:req></s:Body></s:Envelope>')
        text = _envelope_to_text(env)
        self.assertNotIn('secret', text)
        self.assertIn('<ns:password>***</ns:password>', text)
