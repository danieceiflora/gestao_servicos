from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from .models import (
    CashRegister, CashSession, Product, ProductComposition, Sale, SaleItem, StockMovement, User,
)
from .utils.bom import available_stock
from .utils.product_bulk import filter_products

COMPOSITE = Product.Format.COM_COMPOSICAO
RAW = Product.Type.MATERIA_PRIMA


class StockLimitTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='gestor', role=User.Roles.MANAGER, phone='')
        self.client.force_login(self.user)
        self.sheet = self.product('Chapa', 99, type=RAW)
        self.rivet = self.product('Rebite', 0, type=RAW)
        self.kit = self.product('Kit calha', 100, format=COMPOSITE)
        self.edge = self.use(self.kit, self.sheet, 1, True)

    def product(self, name, stock, **extra):
        return Product.objects.create(name=name, current_stock=D(stock), **extra)

    def use(self, parent, component, quantity, limits):
        return ProductComposition.objects.create(
            parent=parent, component=component, quantity=D(quantity), limits_stock=limits)

    def available(self, product=None):
        product = Product.objects.get(pk=(product or self.kit).pk)
        return tuple(available_stock([product])[product.pk])

    def set_stock(self, product, stock):
        Product.objects.filter(pk=product.pk).update(current_stock=D(stock))

    # --- conta ---

    def test_finished_product_never_exceeds_marked_component(self):
        self.assertEqual(self.available(), (99, 'Chapa'))
        self.set_stock(self.sheet, '200')
        self.assertEqual(self.available(), (100, ''))
        self.kit.refresh_from_db()
        self.assertEqual(self.kit.current_stock, 100)

    def test_quantity_per_product_rounds_down(self):
        ProductComposition.objects.update(quantity=2)
        self.assertEqual(self.available(), (49, 'Chapa'))

    def test_unmarked_component_does_not_interfere(self):
        self.use(self.kit, self.rivet, 4, False)
        self.assertEqual(self.available(), (99, 'Chapa'))
        ProductComposition.objects.update(limits_stock=False)
        self.assertEqual(self.available(), (100, ''))

    def test_scarcest_marked_component_wins(self):
        self.set_stock(self.rivet, '30')
        self.use(self.kit, self.rivet, 4, True)
        self.assertEqual(self.available(), (7, 'Rebite'))

    def test_negative_and_zero_stock(self):
        self.set_stock(self.sheet, '-5')
        self.assertEqual(self.available(), (0, 'Chapa'))
        self.set_stock(self.kit, '0')
        self.assertEqual(self.available(), (0, ''))
        self.set_stock(self.kit, '-3')
        self.assertEqual(self.available(), (-3, ''))

    def test_fractional_unit(self):
        ProductComposition.objects.update(quantity=2)
        Product.objects.filter(pk=self.kit.pk).update(unit_type=Product.UnitType.METRO)
        self.assertEqual(self.available(), (D('49.50'), 'Chapa'))

    def test_two_levels_and_cycle(self):
        top = self.product('Conjunto', 80, format=COMPOSITE)
        self.use(top, self.kit, 2, True)
        self.assertEqual(self.available(top), (49, 'Kit calha'))
        self.use(self.kit, top, 1, True)
        self.assertEqual(self.available(top), (49, 'Kit calha'))
        self.use(self.kit, self.kit, 1, True)
        self.assertEqual(self.available(), (80, 'Conjunto'))

    def test_old_recipe_of_simple_product_is_ignored(self):
        Product.objects.update(format=Product.Format.SIMPLES)
        self.assertEqual(self.available(), (100, ''))

    def test_one_query_per_level(self):
        for n in range(5):
            self.use(self.product(f'Outro {n}', 100, format=COMPOSITE), self.sheet, 1, True)
        products = list(Product.objects.all())
        with self.assertNumQueries(1):
            available_stock(products)

    # --- filtros e telas ---

    def names(self, status):
        return set(filter_products({'status': status}).values_list('name', flat=True))

    def test_status_filters_use_available_stock(self):
        self.assertEqual(self.names('zero'), {'Rebite'})
        self.set_stock(self.sheet, '0')
        self.assertEqual(self.names('zero'), {'Rebite', 'Chapa', 'Kit calha'})
        self.assertEqual(self.names('ok'), set())
        self.set_stock(self.sheet, '10')
        Product.objects.filter(pk=self.kit.pk).update(min_stock=20)
        self.assertEqual(self.names('low'), {'Kit calha'})
        self.assertEqual(self.names('ok'), {'Chapa'})
        response = self.client.get(reverse('product_list'))
        self.assertEqual((response.context['kpi_abaixo_minimo'], response.context['kpi_zerados']), (1, 1))

    def test_screens_show_limit(self):
        for url in (reverse('product_list'), reverse('product_stock_history', args=[self.kit.pk])):
            with self.subTest(url=url):
                self.assertContains(self.client.get(url), 'Limitado por Chapa. Registrado: 100')
        self.assertContains(self.client.get(reverse('product_edit', args=[self.kit.pk])),
                            'limitado por Chapa. Registrado: 100.')
        self.assertContains(self.client.get(reverse('product_bulk_edit')), 'Registrado: 100')
        self.assertContains(self.client.get(reverse('sale_create')), 'data-limited-by="Chapa"')
        data = self.client.get(reverse('product_prices', args=[self.kit.pk])).json()
        self.assertEqual((data['current_stock'], data['available_stock'], data['stock_limited_by']),
                         (100, 99, 'Chapa'))

    def test_sale_search_keeps_large_ids_plain(self):
        Product.objects.create(pk=1234, name='Produto 1234')
        self.assertContains(self.client.get(reverse('sale_create')), 'data-id="1234"')

    def test_pos_search_and_draft(self):
        found = self.client.get(reverse('pos_product_search'), {'q': 'Kit'}).json()['products'][0]
        self.assertEqual((found['stock'], found['limited_by'], found['tracks_stock']), ('99', 'Chapa', True))
        session = CashSession.objects.create(
            register=CashRegister.objects.create(name='Caixa'), operator=self.user, opening_amount=0)
        for _ in range(2):  # O mesmo produto em dois rascunhos.
            sale = Sale.objects.create(origin=Sale.Origin.POS, cash_session=session, user=self.user,
                                       status=Sale.Status.RASCUNHO)
            SaleItem.objects.create(sale=sale, product=self.kit, quantity=1, unit_price=1)
        payloads = self.client.get(reverse('pos_home')).context['draft_payloads']
        self.assertEqual([p['items'][0]['stock'] for p in payloads], ['99', '99'])

    # --- cadastro e movimentação ---

    def test_form_saves_option(self):
        page = self.client.get(reverse('product_edit', args=[self.kit.pk]))
        data = {}
        for form in [page.context['form'], *page.context['composition_formset'].forms]:
            for bound in form:
                value = bound.value()
                if bound.name != 'image' and value is not None and value is not False:
                    data[bound.html_name] = value
        for formset in ('composition_formset', 'variant_formset'):
            management = page.context[formset].management_form
            data.update({b.html_name: b.value() for b in management})
        data.pop('compositions-0-limits_stock')
        for expected in (False, True):
            if expected:
                data['compositions-0-limits_stock'] = 'on'
            response = self.client.post(reverse('product_edit', args=[self.kit.pk]), data)
            self.assertEqual(response.status_code, 302)
            self.edge.refresh_from_db()
            self.assertEqual(self.edge.limits_stock, expected)

    def test_sale_and_reversal_move_all_components(self):
        self.use(self.kit, self.rivet, 4, False)
        self.kit.refresh_from_db()
        self.kit.reduce_stock(D('9'), user=self.user, reason=StockMovement.Reason.VENDA_DIRETA, notes='Venda')
        self.rivet.refresh_from_db()
        self.assertEqual(self.rivet.current_stock, -36)
        self.assertEqual(self.available(), (90, 'Chapa'))
        self.kit.increase_stock(D('9'), user=self.user, notes='Estorno', explode_composition=True)
        self.assertEqual(self.available(), (99, 'Chapa'))
