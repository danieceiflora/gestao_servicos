"""Lista (sem alterar) cobranças de venda cujo desconto foi aplicado duas vezes."""
from django.core.management.base import BaseCommand

from core.formatting import format_money_br
from services.models import Billing, Installment


def affected_billings():
    billings = Billing.objects.filter(sale__isnull=False, sale__discount__gt=0).select_related(
        'sale', 'client').prefetch_related('installments').order_by('number')
    for billing in billings:
        installments = [i for i in billing.installments.all() if i.status != Installment.Status.CANCELADO]
        sale = billing.sale
        # O erro só ocorria na parcela única gerada sem parcelas informadas.
        if len(installments) == 1 and installments[0].base_amount == (
                sale.total_amount - sale.payment_surcharge - sale.discount):
            yield billing, installments[0]


class Command(BaseCommand):
    help = 'Lista cobranças de venda com o desconto aplicado em dobro. Não altera nenhum dado.'

    def handle(self, *args, **options):
        count = 0
        for billing, installment in affected_billings():
            count += 1
            self.stdout.write(
                f'Cobrança #{billing.number} | Venda #{billing.sale.number} | {billing.client or "Sem cliente"} | '
                f'cobrado {format_money_br(installment.amount, include_symbol=True)} | '
                f'correto {format_money_br(billing.sale.total_amount, include_symbol=True)} | '
                f'{installment.get_status_display()}'
            )
        self.stdout.write(f'{count} cobrança(s) para revisar.')
