"""Liga vários produtos ao estoque de um mesmo insumo, de uma vez."""
from decimal import Decimal, ROUND_FLOOR

from django.db import transaction
from django.utils import timezone

from ..models import Product, ProductComposition
from .bom import attach_available_stock, find_composition_cycle, refresh_composite_costs

MAX_QUANTITY = Decimal('100000000')  # ProductComposition.quantity: dez dígitos, duas casas.


class StockLinkError(Exception):
    def __init__(self, errors):
        super().__init__(' '.join(errors))
        self.errors = errors


def linked_edges(component):
    return list(
        ProductComposition.objects.filter(
            component=component, limits_stock=True, parent__format=Product.Format.COM_COMPOSICAO,
        ).exclude(parent=component).select_related('parent').order_by('parent__name')
    )


def _blocked(product, recipes):
    """Motivo para não ligar por aqui, ou ''."""
    if product.format == Product.Format.COM_VARIACOES:
        return 'tem variações'
    if product.format == Product.Format.SIMPLES and product.pk in recipes:
        # Virar composto reativaria a ficha antiga inteira.
        return 'tem uma ficha de componentes antiga; ligue pela aba Componentes'
    return ''


def link_candidates(component):
    """Produtos ativos que podem ser ligados; os de saldo igual vêm primeiro.

    A sugestão compara só a parte inteira: os acabados vêm do Bling sem os centavos.
    """
    recipes = set(ProductComposition.objects.values_list('parent_id', flat=True))
    linked = {edge.parent_id for edge in linked_edges(component)}
    attach_available_stock([component])
    target = component.available_stock.to_integral_value(rounding=ROUND_FLOOR)
    candidates = []
    for product in attach_available_stock(Product.objects.filter(is_active=True).exclude(pk=component.pk)):
        if product.pk in linked or _blocked(product, recipes):
            continue
        stock = product.available_stock.to_integral_value(rounding=ROUND_FLOOR)
        # Outro insumo com o mesmo saldo é coincidência, não o mesmo material.
        product.suggested = (
            target != 0 and stock == target and product.type != Product.Type.MATERIA_PRIMA
            and not product.stock_limited_by
        )
        product.has_components = product.format == Product.Format.COM_COMPOSICAO
        candidates.append(product)
    candidates.sort(key=lambda p: (not p.suggested, p.name.casefold()))
    return candidates


def link_products(component, quantities):
    """Liga `{produto_id: quantidade}` ao estoque de `component`, ou nada.

    O saldo registrado dos produtos não é apagado, só deixa de valer.
    """
    with transaction.atomic():
        products = list(Product.objects.select_for_update().filter(pk__in=quantities).order_by('pk'))
        recipes = set(ProductComposition.objects.filter(
            parent_id__in=quantities).values_list('parent_id', flat=True))
        errors = []
        if len(products) != len(quantities):
            errors.append('Um dos produtos não existe mais. Recarregue a página.')
        for product in products:
            quantity = quantities[product.pk]
            reason = _blocked(product, recipes)
            if quantity is None or not quantity.is_finite() or not 0 < quantity < MAX_QUANTITY:
                errors.append(f'{product.name}: informe uma quantidade maior que zero.')
            elif quantity != round(quantity, 2):
                errors.append(f'{product.name}: use no máximo duas casas decimais na quantidade.')
            elif reason:
                errors.append(f'{product.name}: {reason}.')
            elif find_composition_cycle(product, component):
                errors.append(f'{product.name}: já faz parte da composição de {component.name}.')
        if errors:
            raise StockLinkError(errors)
        for product in products:
            ProductComposition.objects.update_or_create(
                parent=product, component=component,
                defaults={'quantity': quantities[product.pk], 'limits_stock': True},
            )
        Product.objects.filter(pk__in=quantities).update(
            format=Product.Format.COM_COMPOSICAO, updated_at=timezone.now())
        refresh_composite_costs([p.pk for p in products])
    return len(products)
