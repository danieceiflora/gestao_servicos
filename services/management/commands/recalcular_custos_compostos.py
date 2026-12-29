"""Confere o custo dos produtos com composição contra a soma dos componentes."""
from django.core.management.base import BaseCommand
from django.db import transaction

from core.formatting import format_money_br
from services.models import Product
from services.utils.bom import composite_cost_changes, refresh_composite_costs


class Command(BaseCommand):
    help = 'Lista produtos com composição cujo custo está desatualizado. Só corrige com --aplicar.'

    def add_arguments(self, parser):
        parser.add_argument('--aplicar', action='store_true', help='Grava os custos corrigidos.')

    @transaction.atomic
    def handle(self, *args, **options):
        ids = list(Product.objects.filter(format=Product.Format.COM_COMPOSICAO).values_list('pk', flat=True))
        changes = (refresh_composite_costs if options['aplicar'] else composite_cost_changes)(ids)
        for product, old, new in changes:
            self.stdout.write(
                f'#{product.pk} {product.name} | custo atual {format_money_br(old, include_symbol=True)} | '
                f'correto {format_money_br(new, include_symbol=True)}'
            )
        if options['aplicar']:
            self.stdout.write(f'{len(changes)} produto(s) corrigido(s).')
        else:
            self.stdout.write(f'{len(changes)} produto(s) desatualizado(s). Nada foi alterado; use --aplicar para corrigir.')
