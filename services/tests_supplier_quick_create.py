import json

from django.test import TestCase
from django.urls import reverse

from .models import Supplier, User


class SupplierQuickCreateTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user(
            username='gestor', password='test-password', role=User.Roles.MANAGER)
        self.client.force_login(self.manager)
        self.url = reverse('supplier_quick_create')

    def post(self, **data):
        return self.client.post(self.url, {'client_type': 'PJ', **data})

    def assertBlocked(self, response, existing):
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('HX-Trigger', response.headers)
        self.assertContains(response, 'Usar este')
        self.assertContains(response, f'data-supplier-id="{existing.pk}"')
        self.assertEqual(Supplier.objects.count(), 1)

    def test_get_renders_form_with_pj_selected(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'Novo fornecedor')
        self.assertEqual(response.context['form']['client_type'].value(), 'PJ')

    def test_creates_with_name_only_and_returns_event(self):
        for name in ('Distribuidora  São João ', 'Outro'):
            response = self.post(name=name, cnpj='', cpf='')
            self.assertEqual(response.status_code, 204)
        supplier = Supplier.objects.get(name='Distribuidora São João')
        self.assertIsNone(supplier.cnpj)
        self.assertIsNone(supplier.cpf)

    def test_event_uses_displayed_name(self):
        response = self.post(name='Silva Comércio LTDA', trade_name='Casa Silva', cnpj='12345678000190')
        supplier = Supplier.objects.get()
        self.assertEqual(supplier.cnpj, '12.345.678/0001-90')
        self.assertEqual(json.loads(response.headers['HX-Trigger']), {
            'supplierCreated': {'id': str(supplier.pk), 'label': 'Casa Silva'},
        })

    def test_required_name_and_invalid_documents(self):
        for data, field in (
            ({'name': '  '}, 'name'),
            ({'name': 'A', 'cnpj': '123'}, 'cnpj'),
            ({'name': 'A', 'cnpj': 'abc'}, 'cnpj'),
            ({'name': 'A', 'client_type': 'PF', 'cpf': '123'}, 'cpf'),
            ({'name': 'A', 'email': 'invalido'}, 'email'),
        ):
            with self.subTest(data=data):
                response = self.post(**data)
                self.assertEqual(response.status_code, 200)
                self.assertIn(field, response.context['form'].errors)
        self.assertFalse(Supplier.objects.exists())

    def test_ignores_document_of_the_other_type(self):
        response = self.post(name='Maria', client_type='PF', cpf='12345678901', cnpj='123', trade_name='X')
        self.assertEqual(response.status_code, 204)
        supplier = Supplier.objects.get()
        self.assertEqual(supplier.cpf, '123.456.789-01')
        self.assertIsNone(supplier.cnpj)
        self.assertIsNone(supplier.trade_name)

    def test_blocks_duplicate_name_ignoring_case_and_spaces(self):
        existing = Supplier.objects.create(name='São João  Tintas')
        self.assertBlocked(self.post(name=' SÃO JOÃO TINTAS '), existing)

    def test_similar_name_is_allowed(self):
        Supplier.objects.create(name='Casa Silva')
        self.assertEqual(self.post(name='Casa Silva 2').status_code, 204)

    def test_blocks_duplicate_documents_in_any_format(self):
        existing = Supplier.objects.create(name='A', client_type='PJ', cnpj='12345678000190')
        self.assertBlocked(self.post(name='B', cnpj='12.345.678/0001-90'), existing)
        existing.delete()
        existing = Supplier.objects.create(name='A', client_type='PF', cpf='12345678901')
        self.assertBlocked(self.post(name='B', client_type='PF', cpf='123.456.789-01'), existing)

    def test_non_manager_is_denied(self):
        self.client.force_login(User.objects.create_user(
            username='colaborador', password='test-password', role=User.Roles.COLLABORATOR))
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.assertEqual(self.post(name='X').status_code, 302)
        self.assertFalse(Supplier.objects.exists())

    def test_expense_form_has_button_and_dialog_outside_form(self):
        html = self.client.get(reverse('expense_create')).content.decode()
        self.assertIn(f'hx-get="{self.url}"', html)
        self.assertIn('js/supplier-quick-create.js', html)
        form_start = html.index('id="expense-form"')
        self.assertGreater(html.index('id="supplier-quick-dialog"'), html.index('</form>', form_start))
