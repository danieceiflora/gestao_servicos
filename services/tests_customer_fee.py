import json
import subprocess
from datetime import date
from decimal import Decimal as D
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from pagamentos.models import GatewayCharge
from pagamentos.settlement import apply_charge_status
from services.forms import PaymentMethodForm
from services.models import (
    Billing, Client, Installment, PaymentMethod, Product, Professional, Property, Sale, SaleItem,
    SalePayment, SaleReturn, SaleSettings, ServiceItem, ServiceOrder, ServiceOrderTask, ServicePayment, User,
)
from services.payment_fees import customer_fees
from services.pos_payments import replace_part
from services.sale_refunds import _approve_return_local
from services.tests_pos_payments import PaymentFixtures
from services.utils.finance import create_billing_for_os, create_billing_for_sale, create_billing_for_task


def card(percent='3', fixed='0', **extra):
    return PaymentMethod.objects.create(**{
        'descricao': 'Cartão', 'tipo_provedor': 'CARTAO_CREDITO', 'codigo_sefaz': '03',
        'cobra_taxa_cliente': True, 'taxa_cliente_percentual': D(percent), 'taxa_cliente_fixa': D(fixed), **extra,
    })


def cash(**extra):
    return PaymentMethod.objects.create(
        **{'descricao': 'Dinheiro', 'tipo_provedor': 'DINHEIRO', 'codigo_sefaz': '01', **extra})


class SaleDiscountBillingTests(TestCase):
    """total_amount já é líquido: o desconto não pode ser aplicado de novo."""

    def setUp(self):
        user = User.objects.create_user(username='desconto', password='x', phone='')
        self.sale = Sale.objects.create(user=user, total_amount=D('90'), discount=D('10'))

    def test_default_installment_uses_net_total(self):
        billing = create_billing_for_sale(self.sale)
        self.assertEqual(billing.installments.get().amount, D('90'))
        self.assertEqual(billing.total_amount, D('90'))

    def test_command_lists_only_double_discounts_without_changing_them(self):
        billing = create_billing_for_sale(self.sale)
        out = StringIO()
        call_command('list_double_discount_billings', stdout=out)
        self.assertIn('0 cobrança(s)', out.getvalue())
        billing.installments.update(amount=D('80'))
        out = StringIO()
        call_command('list_double_discount_billings', stdout=out)
        self.assertIn(f'Cobrança #{billing.number}', out.getvalue())
        self.assertEqual(billing.installments.get().amount, D('80'))


class CustomerFeeRuleTests(TestCase):
    CASES = [
        # (percentual, fixo, valores)
        ('3', '0', ['100']), ('3', '1.50', ['50', '50']), ('2.5', '0', ['0.20', '33.33', '1.00']),
        ('0', '2', ['10', '10', '10']), ('1.15', '0.99', ['99.99', '1234.57', '0.43']),
    ]

    def test_split_percentage_and_fixed_once_per_method(self):
        method = card(fixed='1.50')
        other = cash()
        self.assertEqual(customer_fees([(other, 100), (method, 100), (method, 50)]), [D('0'), D('4.50'), D('1.50')])
        self.assertEqual(customer_fees([(method, 100)], fixed_charged=[method.pk]), [D('3.00')])
        self.assertEqual(customer_fees([(method, 100)], waive=True), [D('0')])
        self.assertEqual(customer_fees([(None, 100), (method, 0)]), [D('0'), D('0')])

    def test_half_cent_rounds_up(self):
        self.assertEqual(customer_fees([(card('2.5'), D('0.20'))]), [D('0.01')])

    def test_disabled_switch_ignores_stored_values(self):
        self.assertEqual(customer_fees([(card(cobra_taxa_cliente=False), 100)]), [D('0')])

    def test_browser_preview_matches_server(self):
        cases = []
        for percent, fixed, values in self.CASES:
            method = card(percent, fixed)
            cases.append(([{'id': 1, 'percent': percent, 'fixed': fixed, 'base': v} for v in values],
                          [str(fee) for fee in customer_fees([(method, v) for v in values])]))
        script = """
            const fs = require('node:fs'); global.window = {};
            eval(fs.readFileSync(process.argv[1], 'utf8'));
            console.log(JSON.stringify(JSON.parse(process.argv[2]).map(parts =>
                window.CustomerFee.calculate(parts).map(fee => fee.toFixed(2)))));
        """
        result = subprocess.run(
            ['node', '-e', script, str(Path(settings.BASE_DIR) / 'static/js/customer-fee.js'), json.dumps([c[0] for c in cases])],
            check=True, capture_output=True, text=True, timeout=15)
        self.assertEqual(json.loads(result.stdout), [c[1] for c in cases])


class PaymentMethodFormFeeTests(TestCase):
    def form(self, **changes):
        return PaymentMethodForm({
            'descricao': 'Cartão', 'tipo_provedor': 'CARTAO_CREDITO', 'codigo_sefaz': '03', 'ativo': 'on',
            'tarifa_porcentagem': '2', 'tarifa_minima': '0', 'tarifa_maxima': '0', 'tarifa_fixa': '0',
            'prazo_recebimento': '30', 'pos_behavior': 'RECEIVED_NOW', **changes,
        })

    def test_off_by_default_and_clears_values(self):
        form = self.form(taxa_cliente_percentual='-9', taxa_cliente_fixa='5')
        method = PaymentMethodForm(self.form().data).save()
        self.assertFalse(method.cobra_taxa_cliente)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().taxa_cliente_fixa, 0)

    def test_requires_one_valid_value(self):
        for values, field in (({}, 'taxa_cliente_percentual'), ({'taxa_cliente_percentual': '101'}, 'taxa_cliente_percentual'),
                              ({'taxa_cliente_fixa': '-1'}, 'taxa_cliente_fixa')):
            form = self.form(cobra_taxa_cliente='on', **values)
            self.assertFalse(form.is_valid())
            self.assertIn(field, form.errors)
        form = self.form(cobra_taxa_cliente='on', taxa_cliente_fixa='2')
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().customer_fee_fixed, D('2'))

    def test_pages_show_fee(self):
        self.client.force_login(User.objects.create_user(username='g', role=User.Roles.MANAGER, phone=''))
        method = card(fixed='1.50')
        self.assertContains(self.client.get(reverse('payment_method_list')), 'Cliente paga +')
        self.assertContains(self.client.get(reverse('payment_method_edit', args=[method.pk])), 'Cobrar taxa adicional do cliente')


class PosCustomerFeeTests(PaymentFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.card = card()

    def pay(self, method, amount, **extra):
        return {'method_id': method.pk, 'amount': amount, **extra}

    def fee_pix(self):
        PaymentMethod.objects.filter(pk=self.pix.pk).update(cobra_taxa_cliente=True, taxa_cliente_percentual=2)

    def assertConsistent(self, sale):
        sale.refresh_from_db()
        active = sale.billing.installments.exclude(status='CANCELADO')
        self.assertEqual(sum(i.amount for i in active), sale.total_amount)
        self.assertEqual(sum(i.customer_surcharge for i in active), sale.payment_surcharge)
        self.assertEqual(sale.billing.total_amount, sale.total_amount)

    def test_fee_applies_only_to_card_part_and_reaches_cash_register(self):
        sale = self.start(self.payload([self.pay(self.cash, '50', tendered='60'), self.pay(self.card, '100')]))
        self.assertConsistent(sale)
        self.assertEqual((sale.total_amount, sale.payment_surcharge, sale.surcharge), (D('153'), D('3'), D('0')))
        self.assertEqual(sale.status, 'FINALIZADA')
        payment = sale.payments.get(metodo_pagamento=self.card)
        self.assertEqual((payment.valor_bruto, payment.amount_tendered, payment.change_amount), (D('103'), D('103'), D('0')))
        self.assertEqual(sale.payments.get(metodo_pagamento=self.cash).change_amount, D('10'))
        self.assertEqual(sum(m.amount for m in sale.cash_movements.all()), D('153'))
        self.assertContains(self.client.get(reverse('pos_receipt', args=[sale.number])), 'Taxa do pagamento')

    def test_pos_page_renders_method_fee(self):
        self.assertContains(self.client.get(reverse('pos_home')), "percent:'3.00'")

    def test_client_cannot_send_its_own_fee_or_total(self):
        payload = self.payload([{**self.pay(self.card, '150'), 'fee': '0', 'customer_surcharge': '0'}])
        self.assertEqual(self.start(payload).total_amount, D('154.50'))
        with self.assertRaisesMessage(ValueError, 'deve ser igual'):
            self.start(self.payload([self.pay(self.card, '154.50')]))

    def test_cash_fee_must_be_covered_by_tendered_value(self):
        PaymentMethod.objects.filter(pk=self.cash.pk).update(cobra_taxa_cliente=True, taxa_cliente_fixa=2)
        with self.assertRaisesMessage(ValueError, 'deve cobrir a taxa'):
            self.start(self.payload([self.pay(self.cash, '150', tendered='150')]))
        sale = self.start(self.payload([self.pay(self.cash, '150', tendered='160')]))
        self.assertEqual(sale.payments.get().change_amount, D('8'))

    def test_only_managers_waive(self):
        payload = self.payload([self.pay(self.card, '150')], waive_customer_fee=True)
        self.user.role = User.Roles.COLLABORATOR
        self.user.save()
        with self.assertRaisesMessage(ValueError, 'Apenas gerentes'):
            self.start(payload)
        self.user.role = User.Roles.MANAGER
        self.user.save()
        self.assertEqual(self.start(payload).total_amount, D('150'))

    def test_pix_charge_includes_fee_and_swap_replaces_it(self):
        self.fee_pix()
        sale = self.start()
        self.assertEqual(self.gateway.create_charge.call_args.args[0].amount, D('102'))
        self.assertEqual(sale.total_amount, D('152'))
        part = sale.billing.installments.get(payment_method=self.pix)
        with self.assertRaisesMessage(ValueError, 'sem a taxa'):
            replace_part(sale.pk, part.pk, [self.pay(self.card, '102')])
        self.gateway.get_charge.return_value = self.result(amount=D('102'))
        self.gateway.cancel_charge.return_value = True
        response = self.post('pos_payment_replace', {
            'installment_id': part.pk, 'payments': [self.pay(self.card, '60'), self.pay(self.cash, '40')],
        }, [sale.pk])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['total'], '151.80')
        self.assertConsistent(sale)
        self.assertEqual((sale.payment_surcharge, sale.status), (D('1.80'), 'FINALIZADA'))

    def test_confirmed_pix_settles_amount_with_fee(self):
        self.fee_pix()
        sale = self.start()
        apply_charge_status(GatewayCharge.objects.get().pk, 'RECEIVED', '99.50')
        self.assertConsistent(sale)
        self.assertEqual(sale.status, 'FINALIZADA')
        self.assertEqual(sale.billing.get_remaining_balance(), 0)

    def test_changing_method_later_keeps_old_sale(self):
        sale = self.start(self.payload([self.pay(self.card, '150')]))
        PaymentMethod.objects.filter(pk=self.card.pk).update(taxa_cliente_percentual=10)
        self.assertConsistent(sale)
        self.assertEqual(sale.payment_surcharge, D('4.50'))

    def test_legacy_finalize_endpoint_charges_fee(self):
        SaleSettings.objects.update_or_create(pk=1, defaults={'billing_trigger_status': 'FINALIZADA'})
        response = self.post('pos_save_sale', self.payload([self.pay(self.card, '150')], action='finalize'))
        self.assertEqual(response.status_code, 200, response.content)
        sale = Sale.objects.get(pk=response.json()['sale_id'])
        self.assertConsistent(sale)
        self.assertEqual(sale.payments.get().valor_bruto, D('154.50'))
        self.assertEqual(sale.billing.status, 'PAGO')


class ManagerCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='gestor-taxa', password='x', role=User.Roles.MANAGER, phone='')
        self.client.force_login(self.user)
        self.customer = Client.objects.create(name='Cliente', cpf='52998224725')
        self.card = card()
        self.cash = cash()

    def receive(self, installment, *rows, **extra):
        return self.client.post(reverse('installment_pay', args=[installment.pk]), {
            'payment_method[]': [m.pk for m, _ in rows], 'payment_amount[]': [v for _, v in rows],
            'payment_date[]': [''] * len(rows), **extra})


class SaleFormFeeTests(ManagerCase):
    def setUp(self):
        super().setUp()
        SaleSettings.objects.update_or_create(pk=1, defaults={'billing_trigger_status': 'ATENDIDO'})
        self.product = Product.objects.create(name='Calha', code='C1', default_unit_price=D('100'), current_stock=50)

    def data(self, amounts, methods, **extra):
        return {
            'client': self.customer.pk, 'status': 'ATENDIDO', 'sale_type': 'PRESENCIAL', 'discount': '10', 'surcharge': '0',
            'indicador_presenca': 1, 'modalidade_frete': 9, 'forma_pagamento_sefaz': '03', 'commission_rate': '0',
            'items-TOTAL_FORMS': 1, 'items-INITIAL_FORMS': 0, 'items-MIN_NUM_FORMS': 1, 'items-MAX_NUM_FORMS': 1000,
            'items-0-product': self.product.pk, 'items-0-quantity': '2', 'items-0-unit_price': '100', 'items-0-discount': '0',
            'amount[]': amounts, 'due_date[]': ['2030-01-10', '2030-02-10'][:len(amounts)], 'payment_method_id[]': methods, **extra,
        }

    def create(self, *args, **kwargs):
        response = self.client.post(reverse('sale_create'), self.data(*args, **kwargs))
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None) and response.context['form'].errors)
        return Sale.objects.latest('pk')

    def test_installments_receive_fee_and_documents_show_it(self):
        sale = self.create(['95', '95'], [self.card.pk, self.cash.pk])
        self.assertEqual((sale.total_amount, sale.payment_surcharge), (D('192.85'), D('2.85')))
        self.assertEqual([i.amount for i in sale.billing.installments.order_by('installment_number')], [D('97.85'), D('95')])
        self.assertEqual(sale.billing.total_amount, D('192.85'))
        self.assertContains(self.client.get(reverse('public_sale_page', args=[sale.public_token])), 'Taxa do pagamento')
        self.assertContains(self.client.get(reverse('sale_detail', args=[sale.number])), "recordedFee = '2.85'")
        self.assertEqual(self.client.get(reverse('sale_pdf', args=[sale.number])).status_code, 200)
        self.assertContains(self.client.get(reverse('billing_detail', args=[sale.billing.pk])), 'Inclui taxa do pagamento')

    def test_waiver_and_other_status_warning(self):
        sale = self.create(['190'], [self.card.pk], waive_customer_fee='1')
        self.assertEqual((sale.total_amount, sale.payment_surcharge), (D('190'), D('0')))
        response = self.client.post(reverse('sale_create'), self.data(['190'], [self.card.pk], status='PRONTO'), follow=True)
        self.assertContains(response, 'ainda não foi somada')

    def test_draft_edit_adds_fee_and_duplicate_starts_without_it(self):
        draft = self.create(['190'], [self.card.pk], save_as_draft='1')
        self.assertEqual(draft.total_amount, D('190'))
        item = draft.items.get()
        response = self.client.post(reverse('sale_detail', args=[draft.number]), self.data(
            ['190'], [self.card.pk], **{'items-INITIAL_FORMS': 1, 'items-0-id': item.pk, 'items-0-sale': draft.pk}))
        self.assertEqual(response.status_code, 302)
        draft.refresh_from_db()
        self.assertEqual(draft.total_amount, D('195.70'))
        self.client.post(reverse('sale_duplicate', args=[draft.number]))
        copy = Sale.objects.latest('pk')
        self.assertEqual((copy.total_amount, copy.payment_surcharge), (D('190'), D('0')))

    def test_return_reduces_fee_proportionally(self):
        sale = self.create(['190'], [self.card.pk])
        ret = SaleReturn.objects.create(sale=sale, reason='x', user=self.user, total_refund=D('97.85'))
        _approve_return_local(ret.pk, self.user)
        inst = sale.billing.installments.get()
        self.assertEqual((inst.amount, inst.customer_surcharge, inst.base_amount), (D('97.85'), D('2.85'), D('95')))

    def test_fiscal_other_expenses(self):
        from fiscal import builders
        sale = Sale(surcharge=D('5'), payment_surcharge=D('2.85'), total_amount=D('107.85'))
        with patch.object(builders, '_build_nfe_or_nfce_common', return_value={}), \
                patch.object(builders.NFeConfig, 'load'), patch.object(Sale, 'items', SimpleNamespace(select_related=lambda *_: [])):
            payload = builders.build_nfe_or_nfce_payload(sale, 'NFCE')
        self.assertEqual(D(str(payload['valor_outras_despesas'])), D('7.85'))
        self.assertEqual(D(str(payload['formas_pagamento'][0]['valor_pagamento'])), D('107.85'))


class ReceiptFeeTests(ManagerCase):
    def installment(self, method=None, surcharge='0'):
        sale = Sale.objects.create(user=self.user, client=self.customer, total_amount=100 + D(surcharge), payment_surcharge=D(surcharge))
        billing = Billing.objects.create(client=self.customer, sale=sale, total_amount=sale.total_amount)
        return Installment.objects.create(billing=billing, installment_number=1, due_date=date(2030, 1, 1),
                                          amount=sale.total_amount, customer_surcharge=D(surcharge), payment_method=method)

    def assertState(self, inst, amount, surcharge, paid, status):
        inst.refresh_from_db()
        self.assertEqual((inst.amount, inst.customer_surcharge, inst.get_total_paid(), inst.status),
                         (D(amount), D(surcharge), D(paid), status))
        sale = Sale.objects.get(pk=inst.billing.sale_id)
        self.assertEqual((sale.total_amount, sale.payment_surcharge), (D(amount), D(surcharge)))

    def test_undefined_method_gets_fee_on_receipt(self):
        inst = self.installment()
        self.receive(inst, (self.cash, '40'), (self.card, '60'))
        self.assertState(inst, '101.80', '1.80', '101.80', 'PAGO')

    def test_undefined_method_partial_receipts(self):
        inst = self.installment()
        self.receive(inst, (self.card, '50'))
        self.assertState(inst, '101.50', '1.50', '51.50', 'PARCIAL')
        self.receive(inst, (self.card, '50'))
        self.assertState(inst, '103', '3', '103', 'PAGO')

    def test_planned_method_uses_recorded_fee(self):
        inst = self.installment(self.card, '3')
        PaymentMethod.objects.filter(pk=self.card.pk).update(taxa_cliente_percentual=10)
        self.receive(inst, (self.card, '100'))
        self.assertState(inst, '103', '3', '103', 'PAGO')

    def test_old_installment_is_not_charged_after_enabling_fee(self):
        inst = self.installment(self.card, '0')
        self.receive(inst, (self.card, '100'))
        self.assertState(inst, '100', '0', '100', 'PAGO')

    def test_paying_with_other_method_replaces_fee(self):
        inst = self.installment(self.card, '3')
        self.receive(inst, (self.cash, '100'))
        self.assertState(inst, '100', '0', '100', 'PAGO')

    def test_partial_with_other_method_keeps_share_of_open_balance(self):
        inst = self.installment(self.card, '3')
        self.receive(inst, (self.cash, '50'))
        self.assertState(inst, '101.50', '1.50', '50', 'PARCIAL')
        self.receive(inst, (self.card, '51.50'))
        self.assertState(inst, '101.50', '1.50', '101.50', 'PAGO')

    def test_waived_receipt(self):
        inst = self.installment(self.card, '3')
        self.receive(inst, (self.card, '100'), waive_customer_fee='1')
        self.assertState(inst, '100', '0', '100', 'PAGO')

    def test_issued_gateway_charge_freezes_value(self):
        inst = self.installment(self.card, '3')
        from pagamentos.models import GatewayConfig
        GatewayCharge.objects.create(installment=inst, config=GatewayConfig.load(), external_id='pay_1', method='PIX',
                                     status='PENDING', amount=D('103'), due_date=date(2030, 1, 1))
        with patch('services.views_finance._cancel_active_gateway_charges', return_value=[]):
            self.receive(inst, (self.cash, '103'))
        self.assertState(inst, '103', '3', '103', 'PAGO')


class ServiceOrderFeeTests(ManagerCase):
    def setUp(self):
        super().setUp()
        User.objects.filter(pk=self.user.pk).update(is_superuser=True)
        prop = Property.objects.create(client=self.customer, address='R', neighborhood='B', city='C', state='SP')
        self.order = ServiceOrder.objects.create(client_property=prop)
        self.task = ServiceOrderTask.objects.create(service_order=self.order, task_type='EXECUCAO', is_approved=False,
                                                    discount=D('10'), scheduled_at=timezone.now())
        product = Product.objects.create(name='Item', code='I1', default_unit_price=D('110'), current_stock=50)
        ServiceItem.objects.create(service_order=self.order, task=self.task, product=product, quantity=1, unit_price=D('110'))

    def test_task_billing_uses_preferred_method(self):
        self.task.preferred_payment_method = self.card
        billing = create_billing_for_task(self.task)
        inst = billing.installments.get()
        self.assertEqual((billing.total_amount, inst.amount, inst.customer_surcharge), (D('113'), D('103'), D('3')))
        self.assertEqual(self.task.billing_value, D('110'))
        self.assertContains(self.client.get(reverse('public_billing_page', args=[billing.public_token])), 'Taxa do pagamento')

    def test_order_billing_without_method_then_chosen(self):
        inst = create_billing_for_os(self.order).installments.get()
        base = inst.amount
        self.assertEqual(inst.customer_surcharge, 0)
        self.client.post(reverse('billing_generate_for_os', args=[self.order.pk]), {'payment_method_id': self.card.pk})
        inst.refresh_from_db()
        self.assertEqual((inst.amount, inst.payment_method), (base + inst.customer_surcharge, self.card))
        self.assertEqual(inst.customer_surcharge, (base * D('0.03')).quantize(D('0.01')))

    def test_generate_for_task_with_waiver(self):
        self.client.post(reverse('billing_generate_for_task', args=[self.task.pk]),
                         {'payment_method_id': self.card.pk, 'waive_customer_fee': '1'})
        self.assertEqual(self.task.billings.get().installments.get().amount, D('100'))

    def test_billing_create_with_installments_charges_fixed_once(self):
        PaymentMethod.objects.filter(pk=self.card.pk).update(taxa_cliente_fixa=1)
        url = reverse('billing_create_for_task', args=[self.task.pk])
        self.assertContains(self.client.get(url), 'customer-fee-summary')
        self.client.post(url, {'amount[]': ['50', '50'], 'due_date[]': ['2030-01-01', '2030-02-01'],
                               'payment_method_id[]': [self.card.pk, self.card.pk]})
        billing = self.task.billings.get()
        self.assertEqual(billing.total_amount, D('104'))
        self.assertEqual([i.amount for i in billing.installments.order_by('installment_number')], [D('52.50'), D('51.50')])

    def test_task_discount_recalculates_fee(self):
        self.task.preferred_payment_method = self.card
        self.task.save()
        create_billing_for_task(self.task)
        self.client.post(reverse('task_discount_update', args=[self.task.pk]), {'discount': '60'})
        inst = self.task.billings.get().installments.get()
        self.assertEqual((inst.amount, inst.customer_surcharge), (D('51.50'), D('1.50')))

    def test_public_approval_shows_fee_and_total(self):
        ServiceOrderTask.objects.create(service_order=self.order, task_type='ORCAMENTO', status='CONCLUIDO',
                                        scheduled_at=timezone.now())
        response = self.client.get(reverse('public_os_page', args=[self.order.public_token]))
        self.assertContains(response, 'data-fee="R$ 3,00" data-total="R$ 103,00"')
        self.assertContains(self.client.get(reverse('service_order_detail', args=[self.order.pk])), 'data-fee-base')

    def test_visit_confirmation_shows_total(self):
        response = self.client.get(reverse('task_public_confirmation', args=[self.task.confirmation_token]))
        self.assertContains(response, 'Total: R$ 103,00')

    def finish(self, payment):
        Professional.objects.create(user=self.user, name='Téc', phone='1')
        response = self.client.post(reverse('api_tecnico_sync_push'), json.dumps({'changes': [{
            'type': 'TASK_FINISH', 'payload': {'task_id': str(self.task.pk), 'finished_at': timezone.now().isoformat(),
                                               'data': {'payment': payment}}}]}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        return SalePayment.objects.get(), ServicePayment.objects.get()

    def test_offline_receipt_with_fee(self):
        payment, legacy = self.finish({'method': 'Cartão', 'method_id': self.card.pk, 'amount': 100, 'customer_fee': 3})
        self.assertEqual((payment.metodo_pagamento, payment.valor_bruto), (self.card, D('103')))
        self.assertEqual(payment.installment.customer_surcharge, D('3'))
        self.assertFalse(payment.installment.notes)
        self.assertEqual(legacy.amount, D('100'))

    def test_offline_stale_fee_records_received_money_and_flags_it(self):
        payment, _ = self.finish({'method': 'Cartão', 'method_id': self.card.pk, 'amount': 100, 'customer_fee': 2})
        self.assertEqual((payment.valor_bruto, payment.installment.customer_surcharge), (D('102'), D('2')))
        self.assertIn('Conferir taxa', payment.installment.notes)

    def test_old_app_payload_finds_method_by_name_without_inventing_money(self):
        payment, _ = self.finish({'method': 'dinheiro', 'amount': 100})
        self.assertEqual((payment.metodo_pagamento, payment.valor_bruto), (self.cash, D('100')))

    def test_bootstrap_sends_fee(self):
        Professional.objects.create(user=self.user, name='Téc', phone='1')
        methods = self.client.get(reverse('api_tecnico_bootstrap')).json()['payment_methods']
        self.assertEqual({m['descricao']: m['customer_fee_percent'] for m in methods}, {'Cartão': '3.00', 'Dinheiro': '0.00'})
