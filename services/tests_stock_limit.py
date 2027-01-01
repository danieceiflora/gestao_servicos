import csv
from decimal import Decimal as D
from io import BytesIO, StringIO

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from .models import (
    CashRegister, CashSession, Client, Product, ProductComposition, Property, PurchaseInvoice,
    PurchaseInvoiceItem, Sale, SaleItem, ServiceItem, ServiceOrder, ServiceOrderTask, StockMovement,
    Supplier, User,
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

    def test_finished_product_shows_component_stock(self):
        self.assertEqual(self.available(), (99, 'Chapa'))
        for registered in ('0', '100', '-3'):  # O registrado é ignorado, mas não apagado.
            self.set_stock(self.kit, registered)
            self.set_stock(self.sheet, '200')
            self.assertEqual(self.available(), (200, 'Chapa'))
            self.kit.refresh_from_db()
            self.assertEqual(self.kit.current_stock, D(registered))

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

    def test_negative_stock_is_the_same(self):
        self.set_stock(self.sheet, '-5')
        self.assertEqual(self.available(), (-5, 'Chapa'))
        ProductComposition.objects.update(quantity=2)
        self.assertEqual(self.available(), (-3, 'Chapa'))

    def test_fractional_unit(self):
        Product.objects.filter(pk=self.kit.pk).update(unit_type=Product.UnitType.METRO)
        self.set_stock(self.sheet, '126.2375')
        self.assertEqual(self.available(), (D('126.2375'), 'Chapa'))
        ProductComposition.objects.update(quantity=2)
        self.assertEqual(self.available(), (D('63.11'), 'Chapa'))

    def test_two_levels_and_cycle(self):
        top = self.product('Conjunto', 80, format=COMPOSITE)
        self.use(top, self.kit, 2, True)
        self.assertEqual(self.available(top), (49, 'Kit calha'))
        self.use(self.kit, top, 1, True)
        self.assertEqual(self.available(top), (49, 'Kit calha'))
        self.use(self.kit, self.kit, 1, True)
        self.assertEqual(self.available(), (80, 'Conjunto'))
        self.kit.refresh_from_db()
        self.kit.reduce_stock(D('1'), notes='ciclo')
        self.sheet.refresh_from_db()
        self.assertEqual(self.sheet.current_stock, 98)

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

    def test_screens_show_component_stock(self):
        for url in (reverse('product_list'), reverse('product_bulk_edit'),
                    reverse('product_stock_history', args=[self.kit.pk])):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, 'Estoque de Chapa')
                self.assertNotContains(response, 'Registrado')
        self.assertContains(self.client.get(reverse('product_edit', args=[self.kit.pk])), 'Vem do estoque de')
        self.assertContains(self.client.get(reverse('sale_create')), 'data-limited-by="Chapa"')
        data = self.client.get(reverse('product_prices', args=[self.kit.pk])).json()
        self.assertEqual((data['available_stock'], data['stock_limited_by']), (99, 'Chapa'))
        self.assertEqual(self.client.get(reverse('api_product_stock', args=[self.kit.pk])).json()['stock'], 99)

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
            data['current_stock'] = '777'
            if expected:
                data['compositions-0-limits_stock'] = 'on'
            response = self.client.post(reverse('product_edit', args=[self.kit.pk]), data)
            self.assertEqual(response.status_code, 302)
            self.edge.refresh_from_db()
            self.assertEqual(self.edge.limits_stock, expected)
            self.kit.refresh_from_db()
            # Com a opção já marcada, o saldo enviado é ignorado; desmarcada, vale.
            self.assertEqual(self.kit.current_stock, 777 if expected else 100)

    def stock(self, product):
        return Product.objects.get(pk=product.pk).current_stock

    def test_sale_and_reversal_move_only_components(self):
        self.use(self.kit, self.rivet, 4, False)
        self.kit.reduce_stock(D('9'), user=self.user, reason=StockMovement.Reason.VENDA_DIRETA, notes='Venda')
        self.assertEqual([self.stock(p) for p in (self.kit, self.sheet, self.rivet)], [100, 90, -36])
        movement = self.kit.movements.get()
        self.assertEqual((movement.quantity, movement.saldo_apos), (9, None))
        self.assertEqual(self.sheet.movements.get().saldo_apos, 90)
        self.kit.increase_stock(D('9'), user=self.user, notes='Estorno', explode_composition=True)
        self.assertEqual([self.stock(p) for p in (self.kit, self.sheet, self.rivet)], [100, 99, 0])

    def test_products_of_the_same_sheet_move_together(self):
        gutter = self.product('Rufo', 99, format=COMPOSITE)
        self.use(gutter, self.sheet, 1, True)
        sheet = Product.objects.get(pk=self.sheet.pk)  # Carregada antes das outras baixas, como numa venda.
        for product in (self.kit, gutter, sheet):
            product.reduce_stock(D('10'), notes='Venda')
        self.assertEqual(self.stock(self.sheet), 69)
        self.assertEqual((self.available()[0], self.available(gutter)[0]), (69, 69))

    def test_manual_movement_goes_to_component(self):
        for kind, expected in (('ENTRADA', 104), ('SAIDA', 99)):
            response = self.client.post(reverse('stock_movement_create'), {
                'product': self.kit.pk, 'quantity': '5', 'movement_type': kind, 'reason': 'AJUSTE'})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.stock(self.sheet), expected)
        self.assertEqual(self.stock(self.kit), 100)

    def launch(self, **item):
        invoice = PurchaseInvoice.objects.create(supplier=Supplier.objects.create(name='Aço'), number='1')
        PurchaseInvoiceItem.objects.create(invoice=invoice, **item)
        return self.client.post(reverse('purchase_invoice_launch', args=[invoice.pk]), follow=True)

    def test_invoice_sends_stock_and_cost_to_single_component(self):
        ProductComposition.objects.update(quantity=2)
        self.launch(product=self.kit, quantity=5, unit_cost=D('30'))
        self.sheet.refresh_from_db()
        self.kit.refresh_from_db()
        self.assertEqual((self.sheet.current_stock, self.sheet.preco_custo), (109, 15))
        self.assertEqual((self.kit.current_stock, self.kit.preco_custo), (100, 30))

    def test_invoice_with_many_components_keeps_costs_and_warns(self):
        Product.objects.filter(pk=self.sheet.pk).update(preco_custo=7)
        self.use(self.kit, self.rivet, 4, False)
        response = self.launch(product=self.kit, quantity=5, unit_cost=D('30'))
        self.assertContains(response, 'Confira o custo dos componentes')
        self.sheet.refresh_from_db()
        self.kit.refresh_from_db()
        self.assertEqual((self.sheet.current_stock, self.sheet.preco_custo, self.stock(self.rivet)), (104, 7, 20))
        self.assertEqual(self.kit.preco_custo, 7)

    def test_service_order_moves_component(self):
        client = Client.objects.create(name='Cliente')
        order = ServiceOrder.objects.create(client_property=Property.objects.create(client=client))
        ServiceItem.objects.create(service_order=order, product=self.kit, description='Kit', quantity=3, unit_price=1)
        task = ServiceOrderTask.objects.create(
            service_order=order, task_type=ServiceOrderTask.TaskType.EXECUCAO, scheduled_at=timezone.now())
        order.items.update(task=task)
        task.status = ServiceOrderTask.TaskStatus.CONCLUIDO
        task.save()
        order.refresh_from_db()
        self.assertTrue(order.stock_lowered)
        self.assertEqual((self.stock(self.kit), self.stock(self.sheet)), (100, 96))
        ServiceOrderTask.objects.update(status=ServiceOrderTask.TaskStatus.CANCELADO)
        order.status = ServiceOrder.Status.CANCELADO
        order.update_status()
        self.assertEqual((self.stock(self.kit), self.stock(self.sheet)), (100, 99))

    def test_sale_cancellation_and_return_restore_component(self):
        from .sale_cancellation import cancel_sale
        sale = Sale.objects.create(user=self.user, status=Sale.Status.FINALIZADA, stock_reduced=True)
        SaleItem.objects.create(sale=sale, product=self.kit, quantity=4, unit_price=0)
        self.kit.reduce_stock(D('4'), notes='Venda')
        self.assertEqual(self.stock(self.sheet), 95)
        self.assertTrue(cancel_sale(sale.pk, self.user).success)
        self.assertEqual((self.stock(self.kit), self.stock(self.sheet)), (100, 99))

    # --- valor em estoque ---

    def test_value_is_counted_once(self):
        Product.objects.update(preco_custo=D('10'))
        own = self.product('Montado sem marcação', 50, format=COMPOSITE, preco_custo=D('10'))
        self.use(own, self.sheet, 1, False)
        empty = self.product('Composto sem ficha', 2, format=COMPOSITE, preco_custo=D('10'))
        self.assertEqual(self.client.get(reverse('product_list')).context['kpi_valor_total'], 1010)
        for product, counted in ((self.kit, True), (own, True), (self.sheet, False), (empty, False)):
            response = self.client.get(reverse('product_stock_history', args=[product.pk]))
            self.assertEqual('Contado nos componentes' in response.content.decode(), counted)

    # --- ligação em lote ---

    def link(self, **data):
        return self.client.post(reverse('product_stock_links', args=[self.sheet.pk]), data)

    def test_link_page_suggests_same_stock_and_links(self):
        Product.objects.filter(pk=self.sheet.pk).update(current_stock=D('126.2'), preco_custo=D('8'))
        metre = {'unit_type': Product.UnitType.METRO, 'preco_custo': D('3'), 'default_unit_price': D('20')}
        same = self.product('Calha 80', 126, **metre)
        service = self.product('Rufo 80', 126, type=Product.Type.SERVICO, **metre)
        other = self.product('Parafuso', 5)
        coincidence = self.product('Outra chapa', 126, type=RAW)
        page = self.client.get(reverse('product_stock_links', args=[self.sheet.pk]))
        self.assertEqual({p.name for p in page.context['candidates'] if p.suggested}, {'Calha 80', 'Rufo 80'})
        self.assertLessEqual({other, coincidence}, set(page.context['candidates']))
        self.assertEqual([e.parent for e in page.context['linked']], [self.kit])

        response = self.link(product=[same.pk, service.pk],
                             **{f'quantity_{same.pk}': '1', f'quantity_{service.pk}': '0,5'})
        self.assertRedirects(response, reverse('product_stock_links', args=[self.sheet.pk]))
        self.assertEqual(self.available(same), (D('126.2'), 'Chapa'))
        self.assertEqual(self.available(service), (D('252.4'), 'Chapa'))
        same.refresh_from_db()
        self.assertEqual((same.format, same.preco_custo, same.default_unit_price, same.current_stock),
                         (COMPOSITE, 8, 20, 126))

    def test_link_is_all_or_nothing(self):
        good = self.product('Bom', 99)
        bad = self.product('Ruim', 99)
        for value in ('0', '-1', 'abc', '', '1,234'):
            response = self.link(product=[good.pk, bad.pk],
                                 **{f'quantity_{good.pk}': '1', f'quantity_{bad.pk}': value})
            self.assertContains(response, 'Nada foi ligado')
        self.assertFalse(ProductComposition.objects.filter(parent__in=[good, bad]).exists())
        self.assertContains(self.link(), 'Selecione ao menos um produto.')

    def test_link_rejects_unsafe_products(self):
        variants = self.product('Com variação', 99, format=Product.Format.COM_VARIACOES)
        old = self.product('Ficha antiga', 99)
        self.use(old, self.rivet, 1, False)
        Product.objects.filter(pk=self.sheet.pk).update(format=COMPOSITE)
        inner = self.product('Interno', 99)
        self.use(self.sheet, inner, 1, False)
        for product in (variants, old, inner, self.sheet):
            response = self.link(product=product.pk, **{f'quantity_{product.pk}': '1'})
            self.assertContains(response, 'Nada foi ligado')
        self.assertFalse(ProductComposition.objects.filter(
            component=self.sheet, parent__in=[variants, old, inner, self.sheet]).exists())

    def test_link_and_export_require_manager(self):
        self.assertEqual(self.client.get(reverse('product_stock_links', args=[self.kit.pk])).status_code, 302)
        self.client.force_login(User.objects.create_user(username='tec', role=User.Roles.COLLABORATOR, phone=''))
        for url in (reverse('product_stock_links', args=[self.sheet.pk]), reverse('product_export', args=['csv'])):
            self.assertEqual(self.client.get(url).status_code, 302)

    # --- filtro por formato e exportação ---

    def test_format_filter(self):
        for name in ('product_list', 'product_bulk_edit'):
            response = self.client.get(reverse(name), {'format': COMPOSITE})
            self.assertEqual([p.name for p in response.context['page_obj'].object_list], ['Kit calha'])
        self.assertEqual(filter_products({'format': 'inventado'}).count(), 3)

    def export(self, kind, **params):
        return self.client.get(reverse('product_export', args=[kind]), params)

    def test_export_matches_total_and_filter(self):
        Product.objects.filter(pk=self.sheet.pk).update(preco_custo=D('3.33'), current_stock=D('126.2375'))
        for n in range(25):  # Mais de uma página.
            self.product(f'Item {n:02}', '1.5', preco_custo=D('2'))
        sheet = load_workbook(BytesIO(self.export('xlsx').content)).active
        header, *rows = sheet.iter_rows(values_only=True)
        self.assertEqual(len(rows), 28)
        value, source = header.index('Valor em estoque (R$)'), header.index('Estoque vem de')
        total = self.client.get(reverse('product_list')).context['kpi_valor_total']
        self.assertAlmostEqual(sum(row[value] for row in rows), float(total), places=6)
        kit = next(row for row in rows if row[1] == 'Kit calha')
        self.assertEqual((kit[value], kit[source], kit[header.index('Estoque')]), (0, 'Chapa', 126))
        filtered = load_workbook(BytesIO(self.export('xlsx', format=COMPOSITE).content)).active
        self.assertEqual(filtered.max_row, 2)

    @override_settings(USE_TZ=False)
    def test_export_works_with_production_dates(self):
        """Em produção USE_TZ é False, e timezone.localdate() quebra."""
        for kind in ('xlsx', 'csv'):
            response = self.export(kind)
            self.assertEqual(response.status_code, 200)
            self.assertRegex(response['Content-Disposition'], rf'produtos_\d{{4}}-\d\d-\d\d\.{kind}')

    def test_csv_opens_in_brazilian_excel(self):
        self.product('=SOMA(1;2)', '1234.5', code='007', preco_custo=D('1.10'))
        response = self.export('csv', search='SOMA')
        self.assertTrue(response.content.startswith(b'\xef\xbb\xbf'))
        header, row = csv.reader(StringIO(response.content.decode('utf-8-sig')), delimiter=';')
        self.assertEqual((row[0], row[1], row[7], row[11]), ('007', "'=SOMA(1;2)", '1234,50', '1357,95'))
        book = load_workbook(BytesIO(self.export('xlsx', search='SOMA').content)).active
        self.assertEqual((book['B2'].value, book['B2'].data_type), ('=SOMA(1;2)', 's'))
