"""Custo dos compostos acompanha o custo dos componentes, venha de onde vier."""
import json
from decimal import Decimal as D
from io import StringIO

from django.contrib import admin
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from .admin import ProductAdmin
from .models import (
    Product, ProductBulkEdit, ProductComposition, PurchaseInvoice, PurchaseInvoiceItem, StockMovement, Supplier, User,
)
from .utils.bom import composites_using, refresh_composite_costs

COMPOSITE = Product.Format.COM_COMPOSICAO


class CompositeCostCase(TestCase):
    """Kit = 2 x Chapa + 3 x Parafuso; Conjunto = 2 x Kit."""

    def setUp(self):
        self.manager = User.objects.create_user('gestor', password='x', role=User.Roles.MANAGER)
        self.client.force_login(self.manager)
        raw = Product.Type.MATERIA_PRIMA
        self.sheet = self.product('Chapa', type=raw, preco_custo=D('5'), current_stock=D('7'))
        self.screw = self.product('Parafuso', type=raw, preco_custo=D('0.10'))
        self.kit = self.product('Kit', type=raw, format=COMPOSITE, preco_custo=D('10.30'), preco_custo_total=D('10.30'))
        self.bundle = self.product('Conjunto', format=COMPOSITE, preco_custo=D('20.60'), preco_custo_total=D('20.60'))
        self.compose(self.kit, self.sheet, 2)
        self.compose(self.kit, self.screw, 3)
        self.compose(self.bundle, self.kit, 2)

    def product(self, name, **kwargs):
        return Product.objects.create(name=name, **{'default_unit_price': D('99'), **kwargs})

    def compose(self, parent, component, quantity):
        return ProductComposition.objects.create(parent=parent, component=component, quantity=D(quantity))

    def costs(self):
        return tuple(Product.objects.get(pk=p.pk).preco_custo for p in (self.kit, self.bundle))


class RefreshTests(CompositeCostCase):
    def test_updates_every_level_and_only_the_cost(self):
        Product.objects.filter(pk=self.sheet.pk).update(preco_custo=D('6'))
        self.assertEqual([p.pk for p, *_ in refresh_composite_costs([self.sheet.pk])], [self.kit.pk, self.bundle.pk])
        self.assertEqual(self.costs(), (D('12.30'), D('24.60')))
        self.kit.refresh_from_db()
        self.assertEqual((self.kit.preco_custo_total, self.kit.default_unit_price), (D('12.30'), D('99')))
        self.assertFalse(StockMovement.objects.exists())
        self.assertEqual(refresh_composite_costs([self.sheet.pk]), [])

    def test_component_used_directly_and_through_another_composite(self):
        self.compose(self.bundle, self.sheet, 1)
        Product.objects.filter(pk=self.sheet.pk).update(preco_custo=D('6'))
        refresh_composite_costs([self.sheet.pk])
        self.assertEqual(self.costs(), (D('12.30'), D('30.60')))

    def test_half_cent_rounds_up(self):
        ProductComposition.objects.filter(parent=self.kit, component=self.screw).delete()
        ProductComposition.objects.filter(parent=self.kit).update(quantity=D('0.50'))
        Product.objects.filter(pk=self.sheet.pk).update(preco_custo=D('0.05'))
        refresh_composite_costs([self.sheet.pk])
        self.assertEqual(self.costs(), (D('0.03'), D('0.06')))

    def test_cycle_does_not_loop(self):
        self.compose(self.kit, self.bundle, 1)
        self.assertEqual(composites_using([self.sheet.pk]), {self.kit.pk, self.bundle.pk})
        self.assertEqual(refresh_composite_costs([self.sheet.pk]), [])

    def test_composite_without_recipe_and_former_composite_keep_their_cost(self):
        empty = self.product('Vazio', format=COMPOSITE, preco_custo=D('8'))
        Product.objects.filter(pk=self.kit.pk).update(format=Product.Format.SIMPLES, preco_custo=D('50'))
        refresh_composite_costs([empty.pk, self.sheet.pk])
        empty.refresh_from_db()
        self.assertEqual(empty.preco_custo, D('8'))
        self.assertEqual(self.costs()[0], D('50'))


class SourceTests(CompositeCostCase):
    def test_bulk_edit_warns_applies_and_undoes(self):
        preview = self.client.post(reverse('product_bulk_preview'), json.dumps({
            'mode': 'grid', 'cells': [{'id': str(self.sheet.pk), 'field': 'preco_custo', 'old': '5.00', 'new': '6'}],
        }), content_type='application/json')
        self.assertIn('O custo de 2 produto(s) com composição', preview.json()['html'])
        batch = ProductBulkEdit.objects.get()
        self.client.post(reverse('product_bulk_apply', args=[batch.pk]))
        self.assertEqual(self.costs(), (D('12.30'), D('24.60')))
        self.client.post(reverse('product_bulk_undo', args=[batch.pk]))
        self.assertEqual(self.costs(), (D('10.30'), D('20.60')))

    def test_purchase_invoice(self):
        invoice = PurchaseInvoice.objects.create(
            supplier=Supplier.objects.create(name='Forn'), issue_date='2026-01-10', generate_expense=False)
        PurchaseInvoiceItem.objects.create(invoice=invoice, product=self.sheet, quantity=1, unit_cost=D('6'))
        PurchaseInvoiceItem.objects.create(invoice=invoice, product=self.kit, quantity=1, unit_cost=D('77'))
        invoice.launch(user=self.manager)
        self.assertEqual(self.costs(), (D('12.30'), D('24.60')))

    def form_data(self, product, **changes):
        response = self.client.get(reverse('product_edit', args=[product.pk]))
        data = {}
        forms = [response.context['form'], *(
            f for name in ('composition_formset', 'variant_formset')
            for f in (response.context[name].management_form, *response.context[name].forms))]
        for form in forms:
            for bound in form:
                value = bound.value()
                if value is not None and value is not False and bound.name != 'image':
                    data[bound.html_name] = value
        return {**data, **changes}

    def test_product_form_of_component_and_composite(self):
        url = reverse('product_edit', args=[self.sheet.pk])
        self.assertEqual(self.client.post(url, self.form_data(self.sheet, preco_custo='6')).status_code, 302)
        self.assertEqual(self.costs(), (D('12.30'), D('24.60')))
        # O custo digitado no composto não vale; vale a ficha técnica.
        data = self.form_data(self.kit, preco_custo='1', **{'compositions-0-quantity': '3'})
        self.assertEqual(self.client.post(reverse('product_edit', args=[self.kit.pk]), data).status_code, 302)
        self.assertEqual(self.costs(), (D('18.30'), D('36.60')))

    def test_invalid_recipe_saves_nothing(self):
        data = self.form_data(self.kit, name='Outro nome', **{'compositions-0-quantity': ''})
        self.assertEqual(self.client.post(reverse('product_edit', args=[self.kit.pk]), data).status_code, 200)
        self.kit.refresh_from_db()
        self.assertEqual(self.kit.name, 'Kit')

    def test_new_composite_gets_cost_from_recipe(self):
        data = self.form_data(self.kit, name='Novo', code='N1', preco_custo='0')
        data = {k: v for k, v in data.items() if not k.endswith(('-id', '-parent'))}
        data['compositions-INITIAL_FORMS'] = '0'
        response = self.client.post(reverse('product_create'), data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Product.objects.get(name='Novo').preco_custo, D('10.30'))

    def test_admin(self):
        self.sheet.preco_custo = D('6')
        ProductAdmin(Product, admin.site).save_model(None, self.sheet, None, True)
        self.assertEqual(self.costs(), (D('12.30'), D('24.60')))

    def test_command_lists_and_only_fixes_when_asked(self):
        Product.objects.filter(pk=self.sheet.pk).update(preco_custo=D('6'))
        out = StringIO()
        call_command('recalcular_custos_compostos', stdout=out)
        self.assertIn('2 produto(s) desatualizado(s)', out.getvalue())
        self.assertIn('R$ 12,30', out.getvalue())
        self.assertEqual(self.costs(), (D('10.30'), D('20.60')))
        call_command('recalcular_custos_compostos', '--aplicar', stdout=out)
        self.assertEqual(self.costs(), (D('12.30'), D('24.60')))


class QuickPriceTests(CompositeCostCase):
    def setUp(self):
        super().setUp()
        self.url = reverse('product_quick_price', args=[self.sheet.pk])

    def test_shows_prices_and_how_many_products_change(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'value="5.00"')
        self.assertContains(response, 'O custo de 2 produtos')

    def test_saves_only_prices_and_updates_composites(self):
        response = self.client.post(self.url, {
            'preco_custo': '6', 'default_unit_price': '12.50', 'current_stock': '999', 'name': 'X'})
        self.assertEqual((response.status_code, response['HX-Trigger']), (204, 'componentPriceSaved'))
        self.sheet.refresh_from_db()
        self.assertEqual((self.sheet.preco_custo, self.sheet.default_unit_price, self.sheet.current_stock, self.sheet.name),
                         (D('6'), D('12.50'), D('7'), 'Chapa'))
        self.assertEqual(self.costs(), (D('12.30'), D('24.60')))

    def test_invalid_values_change_nothing(self):
        for value in ('', '-1', 'abc', '1.234', 'NaN'):
            with self.subTest(value=value):
                response = self.client.post(self.url, {'preco_custo': value, 'default_unit_price': '1'})
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'text-red-600')
                self.sheet.refresh_from_db()
                self.assertEqual((self.sheet.preco_custo, self.sheet.default_unit_price), (D('5'), D('99')))

    def test_cost_of_composite_component_is_locked(self):
        url = reverse('product_quick_price', args=[self.kit.pk])
        self.assertContains(self.client.get(url), 'também tem composição')
        self.assertEqual(self.client.post(url, {'preco_custo': '1', 'default_unit_price': '50'}).status_code, 204)
        self.kit.refresh_from_db()
        self.assertEqual((self.kit.preco_custo, self.kit.default_unit_price), (D('10.30'), D('50')))

    def test_only_managers(self):
        self.client.force_login(User.objects.create_user('colab', password='x', role=User.Roles.COLLABORATOR))
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.assertEqual(self.client.post(self.url, {'preco_custo': '6', 'default_unit_price': '1'}).status_code, 302)
        self.assertEqual(self.costs(), (D('10.30'), D('20.60')))

    def test_locked_cell_opens_components(self):
        self.assertContains(self.client.get(reverse('product_bulk_edit')),
                            reverse('product_edit', args=[self.kit.pk]) + '#componentes')
