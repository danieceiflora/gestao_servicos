from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse

from services.models import Product, ProductVariant, User
from services.tests_customer_fee import ManagerCase, card, cash
from services.tests_pos_payments import PaymentFixtures


class ProductPaymentPricesTests(ManagerCase):
    def setUp(self):
        super().setUp()
        self.card.delete()
        self.card = card('5', '1', descricao='Crédito')
        self.product = Product.objects.create(name='Calha', code='C1', default_unit_price=D('100'), preco_custo=D('37.41'))
        self.url = reverse('product_payment_prices', args=[self.product.pk])

    def totals(self, **params):
        response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, 200)
        return response, {o['method'].descricao: o['total'] for o in response.context.get('fee_options', [])}

    def test_groups_methods_without_fee_and_hides_company_cost(self):
        type(self.card).objects.filter(pk=self.card.pk).update(tarifa_porcentagem=D('7.77'))
        cash(descricao='Pix')
        response, totals = self.totals()
        self.assertEqual(totals, {'Crédito': D('106.00')})
        self.assertEqual(response.context['no_fee_names'], 'Dinheiro, Pix')
        self.assertContains(response, 'R$ 106,00')
        self.assertNotContains(response, '37,41')
        self.assertNotContains(response, '7,77')

    def test_fixed_fee_is_charged_once_for_the_quantity(self):
        response, totals = self.totals(quantity='3')
        self.assertEqual(totals, {'Crédito': D('316.00')})
        self.assertEqual(response.context['copy_title'], 'Calha (3 un)')

    def test_variant_price_and_inactive_variant(self):
        ProductVariant.objects.create(product=self.product, name='Azul')
        big = ProductVariant.objects.create(product=self.product, name='Grande', additional_price=D('20'))
        off = ProductVariant.objects.create(product=self.product, name='Fora', additional_price=D('500'), is_active=False)
        self.assertEqual(self.totals(variant=big.pk)[1], {'Crédito': D('127.00')})
        self.assertEqual(self.totals(variant=off.pk)[1], {'Crédito': D('106.00')})
        self.assertEqual(self.totals(variant='x')[1], {'Crédito': D('106.00')})

    def test_ignores_inactive_methods(self):
        type(self.card).objects.filter(pk=self.card.pk).update(ativo=False)
        self.assertEqual(self.totals()[1], {})

    def test_invalid_quantity_and_missing_price_show_no_values(self):
        for quantity in ('', '0', '-1', 'abc', 'NaN', 'Infinity', '1e30'):
            with self.subTest(quantity=quantity):
                response, totals = self.totals(quantity=quantity)
                self.assertContains(response, 'Informe uma quantidade maior que zero.')
                self.assertEqual(totals, {})
        Product.objects.filter(pk=self.product.pk).update(default_unit_price=0)
        self.assertContains(self.totals()[0], 'sem preço de venda')

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_edit_link_is_only_for_managers(self):
        self.assertContains(self.client.get(self.url), 'Editar produto')
        self.client.force_login(User.objects.create_user('colab', password='x', role=User.Roles.COLLABORATOR))
        response = self.client.get(self.url)
        self.assertContains(response, 'R$ 106,00')
        self.assertNotContains(response, 'Editar produto')

    def test_product_list_opens_panel_from_table_and_card(self):
        response = self.client.get(reverse('product_list'))
        self.assertContains(response, f'hx-get="{self.url}"', count=2)
        self.assertContains(response, 'id="payment-prices-dialog"', count=1)

    def test_sale_form_publishes_methods(self):
        response = self.client.get(reverse('sale_create'))
        self.assertContains(response, 'PaymentPrices.openCart(globalTotal)')
        self.assertContains(response, 'data-name="Crédito" data-percent="5.00" data-fixed="1.00"')


class PosPaymentPricesTests(PaymentFixtures, TestCase):
    def test_pos_hides_methods_disabled_for_it(self):
        card(descricao='Só no escritório', pos_behavior='DISABLED')
        card(descricao='Cartão do caixa')
        response = self.client.get(reverse('pos_home'))
        self.assertContains(response, 'PaymentPrices.openCart(total())')
        self.assertContains(response, 'data-name="Cartão do caixa"')
        self.assertNotContains(response, 'Só no escritório')
