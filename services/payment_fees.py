"""Tarifas da empresa e taxa cobrada do cliente por método de pagamento.

Tarifa (`tarifa_*`): custo da operadora, reduz o líquido. Taxa do cliente
(`taxa_cliente_*`): somada ao valor da parcela e guardada em
`Installment.customer_surcharge`. Toda tela informa valores SEM a taxa; só este
módulo a calcula. `static/js/customer-fee.js` replica a conta para exibição.
"""
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings


CENT = Decimal('0.01')


def product_terms(product_code):
    return settings.INTEGRATED_PAYMENT_PRODUCTS.get(product_code)


def terms_for_method(method):
    product = product_terms(method.integrated_product) if method.integra_gateway else None
    if product:
        return {
            'product': method.integrated_product,
            'percent': str(product['percent']), 'minimum': str(product['minimum']),
            'maximum': str(product['maximum']), 'fixed': '0',
        }
    return {
        'product': '', 'percent': str(method.tarifa_porcentagem),
        'minimum': str(method.tarifa_minima), 'maximum': str(method.tarifa_maxima),
        'fixed': str(method.tarifa_fixa),
    }


def calculate_fee(amount, terms):
    amount = Decimal(str(amount))
    percentage = amount * Decimal(terms['percent']) / Decimal('100')
    variable = max(percentage, Decimal(terms['minimum']))
    maximum = Decimal(terms['maximum'])
    if maximum:
        variable = min(variable, maximum)
    fee = (variable + Decimal(terms['fixed'])).quantize(CENT, rounding=ROUND_HALF_UP)
    return min(max(fee, Decimal('0')), amount)


def customer_fees(parts, *, fixed_charged=(), waive=False):
    """Taxa de cada parte `(método, valor sem taxa)`, na mesma ordem.

    O percentual incide em cada parte; o valor fixo, uma vez por método. Métodos
    em `fixed_charged` (ids) já cobraram o fixo nesta venda.
    """
    charged = set(fixed_charged)
    fees = []
    for method, base in parts:
        base = Decimal(str(base))
        if waive or method is None or not method.cobra_taxa_cliente or base <= 0:
            fees.append(Decimal('0.00'))
            continue
        fee = _percent_of(base, method.taxa_cliente_percentual)
        if method.pk not in charged:
            fee += Decimal(str(method.taxa_cliente_fixa))
            charged.add(method.pk)
        fees.append(fee.quantize(CENT, rounding=ROUND_HALF_UP))
    return fees


def payment_options(amount):
    """Métodos ativos com a taxa e o total que o cliente pagará por `amount`."""
    from services.models import PaymentMethod
    options = []
    for method in PaymentMethod.objects.filter(ativo=True).order_by('descricao', 'pk'):
        fee, = customer_fees([(method, amount)])
        options.append({'method': method, 'fee': fee, 'total': amount + fee})
    return options


def _percent_of(base, percent):
    return (base * Decimal(str(percent)) / Decimal('100')).quantize(CENT, rounding=ROUND_HALF_UP)


def fixed_charged_methods(installment):
    """Métodos cujo valor fixo já foi cobrado nas demais parcelas ou nos recebimentos desta."""
    charged = set(installment.actual_payments.values_list('metodo_pagamento_id', flat=True))
    others = installment.billing.installments.exclude(pk=installment.pk).exclude(status='CANCELADO')
    for other in others.select_related('payment_method'):
        method = other.payment_method
        if method and other.customer_surcharge > _percent_of(other.base_amount, method.taxa_cliente_percentual):
            charged.add(method.pk)
    return charged


def can_change_customer_fee(installment):
    """A taxa só muda enquanto o valor não foi pago, cobrado no gateway ou faturado.

    Sem método definido, cada recebimento define a própria taxa, mesmo parcial.
    """
    if installment.status in ('PAGO', 'CANCELADO') or installment.has_gateway_charge_blocking_generation:
        return False
    if installment.payment_method_id and installment.actual_payments.exists():
        return False
    sale = installment.billing.sale
    return not (sale and sale.fiscal_documents.exclude(status__in=['ERRO', 'CANCELADO']).exists())


def shift_billing_surcharge(billing, delta):
    """Leva uma variação da taxa das parcelas para o total da cobrança e da venda."""
    if not delta:
        return
    billing.total_amount += delta
    billing.save(update_fields=['total_amount', 'updated_at'])
    sale = billing.sale
    if sale:
        sale.payment_surcharge += delta
        sale.total_amount += delta
        type(sale).objects.filter(pk=sale.pk).update(
            payment_surcharge=sale.payment_surcharge, total_amount=sale.total_amount,
        )


def set_installment_surcharge(installment, surcharge):
    """Substitui a taxa embutida na parcela e atualiza cobrança e venda."""
    delta = surcharge - installment.customer_surcharge
    if not delta:
        return
    installment.amount += delta
    installment.customer_surcharge = surcharge
    installment.save(update_fields=['amount', 'customer_surcharge'])
    shift_billing_surcharge(installment.billing, delta)


def change_installment_method(installment, method, *, waive=False):
    """Troca o método previsto e recalcula a taxa, se ela ainda puder mudar."""
    adjustable = can_change_customer_fee(installment) and not installment.actual_payments.exists()
    installment.payment_method = method
    installment.save(update_fields=['payment_method'])
    if adjustable:
        fee, = customer_fees([(method, installment.base_amount)],
                             fixed_charged=fixed_charged_methods(installment), waive=waive)
        set_installment_surcharge(installment, fee)


def receipt_quote(installment):
    """Dados para calcular a taxa ao receber uma parcela (tela e servidor)."""
    paid = installment.get_total_paid()
    if not can_change_customer_fee(installment):
        return {'adjustable': False, 'base': installment.amount - paid, 'planned_method': None,
                'planned_fee': Decimal('0.00'), 'fixed_charged': set()}
    planned = installment.payment_method_id
    # Sem método previsto, toda taxa existente pertence a recebimentos anteriores.
    settled_fee = Decimal('0.00') if planned else installment.customer_surcharge
    return {
        'adjustable': True, 'planned_method': planned,
        'base': installment.base_amount - (paid - settled_fee),
        'planned_fee': installment.customer_surcharge if planned else Decimal('0.00'),
        'fixed_charged': fixed_charged_methods(installment),
    }


def apply_receipt_fees(installment, rows, *, waive=False):
    """Ajusta a parcela para os recebimentos `(método, valor sem taxa)` e devolve suas taxas.

    Quem paga com o método previsto usa a taxa já gravada na parcela, não a do
    cadastro atual. O saldo que continuar em aberto mantém sua fração dela.
    Se a taxa não puder mudar, os valores informados já são os finais (taxa zero).
    """
    quote = receipt_quote(installment)
    zero = Decimal('0.00')
    if not quote['adjustable']:
        return [zero] * len(rows)
    planned_left, base, open_base = quote['planned_fee'], quote['base'], quote['base']

    def planned_share(value):
        return min((quote['planned_fee'] * value / base).quantize(CENT, rounding=ROUND_HALF_UP), planned_left)

    fees = customer_fees(rows, fixed_charged=quote['fixed_charged'], waive=waive)
    for index, (method, value) in enumerate(rows):
        if method.pk == quote['planned_method']:
            # Quem quita o saldo leva o resto, sem perder centavos no arredondamento.
            share = planned_left if value >= open_base else planned_share(value)
            planned_left -= share
            fees[index] = zero if waive else share
        open_base -= value
    pending = planned_share(open_base) if open_base > 0 else zero
    settled = zero if quote['planned_method'] else installment.customer_surcharge
    set_installment_surcharge(installment, settled + sum(fees, zero) + pending)
    return fees


def waiver_requested(value, user):
    """Dispensar a taxa é decisão de gerente; o servidor recusa o pedido dos demais."""
    if value not in (True, '1', 'true'):
        return False
    if not user.is_manager:
        raise ValueError('Apenas gerentes podem dispensar a taxa do pagamento.')
    return True
