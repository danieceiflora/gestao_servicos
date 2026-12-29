import json
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.http import QueryDict
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from .models import (
    Product, ProductBulkEdit, ProductBulkEditItem, ProductCategory, StockMovement, Supplier, User,
)
from .utils import product_bulk as bulk


class ParseTests(SimpleTestCase):
    def test_brazilian_numbers(self):
        for raw, expected in {
            '1.234,56': '1234.56', '1234.56': '1234.56', 'R$ 10': '10', '1.234': '1234',
            '0.500': '0.500', '12,5%': '12.5', '1.234.567': '1234567',
        }.items():
            self.assertEqual(bulk.parse_decimal(raw), Decimal(expected), raw)
        self.assertIsNone(bulk.parse_decimal(' '))
        for raw in ('abc', '1e5', 'NaN', '1,2,3', '--1'):
            with self.assertRaises(ValidationError, msg=raw):
                bulk.parse_decimal(raw)

    def test_display_round_trips(self):
        for value in ('0', '0.5', '1234.56', '1000', '1234567.8912'):
            for places in (0, 2):
                self.assertEqual(
                    bulk.parse_decimal(bulk.format_decimal(Decimal(value), places)), Decimal(value))

    def test_rounding(self):
        for value, rounding, expected in [
            ('10.005', '', '10.01'), ('10.03', '0.05', '10.05'), ('10.25', '0.50', '10.50'),
            ('10.50', '1.00', '11'), ('10.30', 'end_90', '9.90'), ('10.50', 'end_90', '10.90'),
            ('0.10', 'end_90', '0.90'), ('19.60', 'end_99', '19.99'),
        ]:
            self.assertEqual(bulk._round_price(Decimal(value), rounding), Decimal(expected), (value, rounding))


class BulkEditTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user('gestor', password='x', role=User.Roles.MANAGER)
        self.client.force_login(self.manager)
        self.category = ProductCategory.objects.create(name='Chapas')
        self.a = Product.objects.create(name='A', code='A1', default_unit_price='10.00', preco_custo='5.00',
                                        current_stock='7', category=self.category)
        self.b = Product.objects.create(name='B', code='B1', default_unit_price='20.00', preco_custo='0',
                                        current_stock='3', ncm='72106100')

    def preview(self, payload):
        return self.client.post(reverse('product_bulk_preview'), json.dumps(payload), content_type='application/json')

    def grid(self, *cells):
        return self.preview({'mode': 'grid', 'cells': [
            {'id': str(p.pk), 'field': f, 'old': bulk.canonical(p, bulk.FIELDS[f]), 'new': new}
            for p, f, new in cells]})

    def action(self, field, op, value='', rounding='', **kwargs):
        payload = {'ids': [str(self.a.pk), str(self.b.pk)], **kwargs}
        return self.preview({'mode': 'action', **payload,
                             'action': {'field': field, 'op': op, 'value': value, 'rounding': rounding}})

    def batch(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return ProductBulkEdit.objects.order_by('-pk').first()

    def apply(self, response):
        batch = self.batch(response)
        result = self.client.post(reverse('product_bulk_apply', args=[batch.pk]))
        self.assertEqual(result.status_code, 200, result.content)
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        return batch

    def undo(self, batch):
        self.client.post(reverse('product_bulk_undo', args=[batch.pk]))
        self.a.refresh_from_db()
        self.b.refresh_from_db()
        batch.refresh_from_db()

    # --- acesso ---

    def test_only_managers(self):
        batch = self.batch(self.grid((self.a, 'name', 'Z')))
        self.client.force_login(User.objects.create_user('colab', password='x', role=User.Roles.COLLABORATOR))
        for url in (reverse('product_bulk_edit'), reverse('product_bulk_history'),
                    reverse('product_bulk_detail', args=[batch.pk])):
            self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(self.grid((self.a, 'name', 'X')).status_code, 302)
        for name in ('product_bulk_apply', 'product_bulk_undo'):
            self.assertEqual(self.client.post(reverse(name, args=[batch.pk])).status_code, 302)
        self.a.refresh_from_db()
        self.assertEqual(self.a.name, 'A')
        self.assertNotContains(self.client.get(reverse('product_list')), reverse('product_bulk_edit'))

    def test_preview_belongs_to_its_author(self):
        batch = self.batch(self.grid((self.a, 'name', 'Z')))
        self.client.force_login(User.objects.create_user('outro', password='x', role=User.Roles.MANAGER))
        self.assertEqual(self.client.post(reverse('product_bulk_apply', args=[batch.pk])).status_code, 409)

    # --- filtros ---

    def test_filters(self):
        supplier = Supplier.objects.create(name='Forn')
        Product.objects.filter(pk=self.b.pk).update(supplier=supplier, is_active=False)
        for query, expected in {
            'search=a1': 'A', 'missing=ncm': 'A', 'missing=cost': 'B', 'missing=category': 'B',
            f'supplier={supplier.pk}': 'B', 'active=1': 'A', 'price_min=15': 'B', 'price_max=15,00': 'A',
            f'category={self.category.pk}': 'A', 'category=x&price_min=x&search=B': 'B',
        }.items():
            names = list(bulk.filter_products(QueryDict(query)).values_list('name', flat=True))
            self.assertEqual(names, [expected], query)

    def test_list_pagination_keeps_filters(self):
        Product.objects.bulk_create([Product(name=f'P{i:02}', category=self.category) for i in range(25)])
        response = self.client.get(reverse('product_list'), {'category': self.category.pk, 'source': 'LEGACY'})
        self.assertContains(response, f'?category={self.category.pk}&amp;source=LEGACY&amp;page=2')

    # --- aplicar ---

    def test_preview_changes_nothing_until_applied(self):
        response = self.grid((self.a, 'default_unit_price', '1.234,50'), (self.b, 'ncm', '7210.61.01'))
        self.batch(response)
        self.assertIn('Preço de venda', response.json()['html'])
        self.a.refresh_from_db()
        self.assertEqual(self.a.default_unit_price, Decimal('10'))
        self.apply(response)
        self.assertEqual(self.a.default_unit_price, Decimal('1234.50'))
        self.assertEqual(self.b.ncm, '72106101')

    def test_stock_is_untouched_and_not_editable(self):
        batch = self.batch(self.action('default_unit_price', 'inc_pct', '10'))
        Product.objects.filter(pk=self.a.pk).update(current_stock='1')  # venda concorrente
        self.client.post(reverse('product_bulk_apply', args=[batch.pk]))
        self.a.refresh_from_db()
        self.assertEqual(self.a.default_unit_price, Decimal('11.00'))
        self.assertEqual(self.a.current_stock, Decimal('1'))
        self.assertFalse(StockMovement.objects.exists())
        response = self.preview({'mode': 'grid', 'cells': [
            {'id': str(self.a.pk), 'field': 'current_stock', 'old': '1', 'new': '99'}]})
        self.assertEqual(response.status_code, 400)

    def test_apply_updates_timestamp_and_runs_once(self):
        before = self.a.updated_at
        batch = self.apply(self.grid((self.a, 'name', 'Novo')))
        self.assertGreater(self.a.updated_at, before)
        self.assertEqual(self.client.post(reverse('product_bulk_apply', args=[batch.pk])).status_code, 409)

    def test_markup_skips_products_without_cost(self):
        response = self.action('default_unit_price', 'markup', '100', 'end_90')
        self.assertIn('1 produto(s) sem custo', response.json()['html'])
        self.apply(response)
        self.assertEqual(self.a.default_unit_price, Decimal('9.90'))
        self.assertEqual(self.b.default_unit_price, Decimal('20'))

    def test_set_and_clear_actions(self):
        self.apply(self.action('category', 'set', str(self.category.pk)))
        self.assertEqual(self.b.category, self.category)
        self.apply(self.action('ncm', 'clear'))
        self.assertIsNone(self.b.ncm)
        self.apply(self.action('is_active', 'set', '0'))
        self.assertFalse(self.a.is_active)

    def test_supplier_uses_uuid(self):
        supplier = Supplier.objects.create(name='Forn')
        batch = self.apply(self.action('supplier', 'set', str(supplier.pk)))
        self.assertEqual(self.a.supplier, supplier)
        page = self.client.get(reverse('product_bulk_edit'), {'supplier': supplier.pk, 'cols': 'supplier'})
        self.assertContains(page, f'<option value="{supplier.pk}" selected>Forn</option>', count=3, html=True)
        self.undo(batch)
        self.assertIsNone(self.a.supplier)

    def test_invalid_actions(self):
        for args in [('ncm', 'set', ''), ('ncm', 'set', '123'), ('min_stock', 'inc_pct', '5'),
                     ('is_active', 'clear'), ('name', 'set', 'X'), ('preco_custo', 'markup', '5'),
                     ('default_unit_price', 'inc_pct', '-5'), ('default_unit_price', 'dec_val', '15', 'end_90'),
                     ('default_unit_price', 'set', '1,234'), ('category', 'set', '999')]:
            self.assertEqual(self.action(*args).status_code, 400, args)
        self.assertFalse(ProductBulkEdit.objects.exists())

    def test_all_matching_uses_filter_and_checks_total(self):
        kwargs = {'ids': [], 'all': True, 'query': 'missing=ncm'}
        self.assertEqual(self.action('ncm', 'set', '11111111', expected=2, **kwargs).status_code, 400)
        self.apply(self.action('ncm', 'set', '11111111', expected=1, **kwargs))
        self.assertEqual((self.a.ncm, self.b.ncm), ('11111111', '72106100'))

    def test_one_invalid_cell_rejects_the_batch(self):
        response = self.grid((self.a, 'name', 'Ok'), (self.b, 'default_unit_price', '-1'))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['errors'][0]['product_id'], str(self.b.pk))
        self.assertFalse(ProductBulkEdit.objects.exists())

    def test_malformed_payloads(self):
        for payload in ([], {}, {'mode': 'grid'}, {'mode': 'grid', 'cells': [1]},
                        {'mode': 'action', 'ids': ['x'], 'action': {}},
                        {'mode': 'action', 'ids': [str(self.a.pk)], 'action': None}):
            self.assertEqual(self.preview(payload).status_code, 400, payload)

    def test_composite_cost_is_locked(self):
        Product.objects.filter(pk=self.a.pk).update(format=Product.Format.COM_COMPOSICAO)
        self.a.refresh_from_db()
        self.assertEqual(self.grid((self.a, 'preco_custo', '9')).status_code, 400)
        self.apply(self.action('preco_custo', 'set', '9'))
        self.assertEqual((self.a.preco_custo, self.b.preco_custo), (Decimal('5'), Decimal('9')))

    def test_composite_shows_why_cost_is_locked_and_keeps_price_editable(self):
        Product.objects.filter(pk=self.a.pk).update(format=Product.Format.COM_COMPOSICAO)
        self.a.refresh_from_db()
        response = self.client.get(reverse('product_bulk_edit'))
        self.assertContains(response, 'Pela composição', count=1)
        self.assertContains(response, 'data-cell="preco_custo"', count=1)
        self.assertContains(response, 'data-cell="default_unit_price"', count=2)
        self.apply(self.grid((self.a, 'default_unit_price', '15')))
        self.assertEqual(self.a.default_unit_price, Decimal('15'))

    # --- conflitos ---

    def test_stale_grid_is_refused(self):
        stale = self.a
        Product.objects.filter(pk=self.a.pk).update(default_unit_price='12')
        response = self.grid((stale, 'default_unit_price', '15'))
        self.assertEqual(response.status_code, 400)
        self.assertIn('12,00', response.json()['errors'][0]['message'])

    def test_change_between_preview_and_apply_blocks_everything(self):
        batch = self.batch(self.action('default_unit_price', 'inc_pct', '10'))
        Product.objects.filter(pk=self.a.pk).update(default_unit_price='12')
        self.assertEqual(self.client.post(reverse('product_bulk_apply', args=[batch.pk])).status_code, 409)
        self.b.refresh_from_db()
        self.assertEqual(self.b.default_unit_price, Decimal('20'))

    def test_codes_can_be_swapped_but_not_duplicated(self):
        self.assertEqual(self.grid((self.a, 'code', 'B1')).status_code, 400)
        self.assertEqual(self.grid((self.a, 'code', 'X'), (self.b, 'code', 'X')).status_code, 400)
        batch = self.apply(self.grid((self.a, 'code', 'B1'), (self.b, 'code', 'A1')))
        self.assertEqual((self.a.code, self.b.code), ('B1', 'A1'))
        self.undo(batch)
        self.assertEqual((self.a.code, self.b.code), ('A1', 'B1'))

    # --- desfazer ---

    def test_undo_skips_fields_changed_later(self):
        batch = self.apply(self.action('default_unit_price', 'inc_pct', '10'))
        Product.objects.filter(pk=self.b.pk).update(default_unit_price='30')
        self.undo(batch)
        self.assertEqual(self.a.default_unit_price, Decimal('10'))
        self.assertEqual(self.b.default_unit_price, Decimal('30'))
        self.assertEqual(batch.status, ProductBulkEdit.Status.DESFEITO)
        self.assertEqual(ProductBulkEditItem.objects.exclude(undo_note='').get().product, self.b)
        self.assertContains(self.client.get(reverse('product_bulk_detail', args=[batch.pk])), 'Alterado depois do lote')

    def test_undo_when_old_code_or_category_is_gone(self):
        batch = self.apply(self.grid((self.a, 'code', 'NOVO'), (self.a, 'category', '')))
        self.category.delete()
        Product.objects.create(name='C', code='A1')
        self.undo(batch)
        self.assertEqual(self.a.code, 'NOVO')
        self.assertIsNone(self.a.category)
        self.assertEqual(batch.items.exclude(undo_note='').count(), 2)

    # --- telas ---

    def test_pages_render(self):
        Product.objects.bulk_create([Product(name=f'P{i:04}') for i in range(60)])
        response = self.client.get(reverse('product_bulk_edit'), {'cols': list(bulk.FIELDS), 'price_min': '0'})
        self.assertContains(response, 'data-cell="origem_mercadoria"')
        self.assertContains(response, 'price_min=0')
        batch = self.apply(self.grid((self.a, 'name', '<b>x</b>')))
        self.assertContains(self.client.get(reverse('product_bulk_history')), 'Edição na grade')
        self.assertContains(self.client.get(reverse('product_bulk_detail', args=[batch.pk])), '&lt;b&gt;x')
        self.assertContains(self.client.get(reverse('product_stock_history', args=[self.a.pk])), f'Lote #{batch.pk}')

    def test_ids_above_999_are_not_localized(self):
        product = Product.objects.create(pk=12345, name='Grande')
        response = self.client.get(reverse('product_bulk_edit'), {'search': 'Grande'})
        self.assertContains(response, f'data-row="{product.pk}"')

    def test_large_batch(self):
        Product.objects.bulk_create([Product(name=f'L{i}', default_unit_price='10') for i in range(1500)])
        response = self.action('default_unit_price', 'inc_pct', '10', ids=[], all=True, query='', expected=1502)
        self.assertIn('Ver todas', response.json()['html'])
        self.apply(response)
        self.assertEqual(Product.objects.filter(default_unit_price='11').count(), 1501)
