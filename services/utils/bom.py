"""Explosão de ficha técnica (bill of materials) de produtos compostos.

Um `Product` com `format == COM_COMPOSICAO` tem seus componentes em
`ProductComposition`. A composição é recursiva — um componente pode ele mesmo
ser composto — e o banco não impede ciclos: `unique_together('parent',
'component')` permite `parent == component`, e nada impede A → B → A.

Todo percurso da composição deve passar por aqui ou usar a mesma guarda, senão
um ciclo vira `RecursionError` em cima de uma venda.
"""

from collections import namedtuple
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

MAX_BOM_DEPTH = 5

# `limited_by`: nome do componente que segura o saldo, ou '' quando vale o registrado.
Availability = namedtuple('Availability', 'quantity limited_by')


def iter_components(product, quantity, *, max_depth=MAX_BOM_DEPTH, _visited=None, _depth=0):
    """Percorre a composição de `product`, rendendo `(component, required_qty)`.

    Rende um par por aresta visitada (não agrega). Componentes compostos são
    percorridos recursivamente, multiplicando as quantidades pelo caminho.

    Ciclos são cortados: um produto já presente no caminho atual não é
    reexpandido. `max_depth` é o teto absoluto de profundidade.
    """
    if _visited is None:
        _visited = frozenset()

    if product is None or product.pk in _visited or _depth >= max_depth:
        return

    if product.format != product.Format.COM_COMPOSICAO:
        return

    path = _visited | {product.pk}
    quantity = Decimal(quantity)

    for comp in product.compositions.select_related('component'):
        if comp.component_id in path:
            # Aresta que fecha um ciclo: não reporta nem reexpande.
            continue
        component = comp.component
        required = Decimal(comp.quantity) * quantity
        yield component, required
        yield from iter_components(
            component, required,
            max_depth=max_depth, _visited=path, _depth=_depth + 1,
        )


def explode_bom(product, quantity=1, *, max_depth=MAX_BOM_DEPTH):
    """Lista achatada e agregada de `(component, required_qty)` para `quantity`.

    O mesmo componente usado em dois ramos aparece uma única vez, com as
    quantidades somadas. Ordenado por nome, para a UI ficar estável.
    """
    totals = {}
    for component, required in iter_components(product, quantity, max_depth=max_depth):
        entry = totals.get(component.pk)
        if entry is None:
            totals[component.pk] = [component, required]
        else:
            entry[1] += required
    return sorted(
        ([component, total] for component, total in totals.values()),
        key=lambda pair: (pair[0].name or '').lower(),
    )


def find_composition_cycle(parent, component):
    """Retorna o caminho do ciclo que a aresta `parent -> component` criaria.

    `None` quando a aresta é segura. Usado por `ProductComposition.clean()` e
    pelo form de composição, antes de gravar a aresta.
    """
    if parent is None or component is None:
        return None
    if parent.pk and parent.pk == component.pk:
        return [parent.name]

    # A aresta fecha um ciclo se `parent` já é alcançável a partir de `component`.
    for reached, _qty in iter_components(component, 1):
        if reached.pk == parent.pk:
            return [parent.name, component.name, parent.name]
    return None


def composites_using(product_ids):
    """Ids dos compostos que usam os produtos, direta ou indiretamente.

    Inclui os próprios `product_ids` que forem compostos.
    """
    from ..models import Product, ProductComposition

    seen = set(product_ids)
    composite = Product.Format.COM_COMPOSICAO
    found = set(Product.objects.filter(pk__in=seen, format=composite).values_list('pk', flat=True))
    frontier = seen
    while frontier:
        parents = set(ProductComposition.objects.filter(
            component_id__in=frontier, parent__format=composite,
        ).values_list('parent_id', flat=True))
        found |= parents
        frontier = parents - seen
        seen = seen | parents
    return found


def composite_cost_changes(product_ids, *, lock=False):
    """`[(produto, custo atual, custo certo)]` dos compostos afetados e desatualizados.

    Os componentes são resolvidos antes de quem os usa. Compostos sem ficha
    técnica, ou presos num ciclo, ficam de fora: não há soma a fazer.
    """
    from ..models import Product, ProductComposition

    affected = composites_using(product_ids)
    if not affected:
        return []
    queryset = Product.objects.filter(pk__in=affected).order_by('pk')
    if lock:
        # Travar antes de ler os componentes: quem espera aqui enxerga o custo já gravado pelo outro.
        queryset = queryset.select_for_update()
    products = {p.pk: p for p in queryset}

    recipes = {}
    for parent_id, component_id, quantity, cost in ProductComposition.objects.filter(
        parent_id__in=affected,
    ).values_list('parent_id', 'component_id', 'quantity', 'component__preco_custo'):
        recipes.setdefault(parent_id, []).append((component_id, quantity, cost))

    costs, changes = {}, []
    pending = set(recipes)
    while pending:
        ready = sorted(pk for pk in pending if not any(c in pending for c, _q, _cost in recipes[pk]))
        if not ready:
            break  # Ciclo.
        for pk in ready:
            total = sum((costs.get(c, cost) * quantity for c, quantity, cost in recipes[pk]), Decimal('0'))
            costs[pk] = total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            product = products[pk]
            if (product.preco_custo, product.preco_custo_total) != (costs[pk], costs[pk]):
                changes.append((product, product.preco_custo, costs[pk]))
        pending.difference_update(ready)
    return changes


def refresh_composite_costs(product_ids):
    """Regrava o custo dos compostos afetados por uma mudança em `product_ids`.

    Chamar na mesma transação que alterou o custo. Só o custo muda: preço de
    venda e estoque nunca são tocados. Devolve o mesmo que `composite_cost_changes`.
    """
    from django.db import transaction
    from django.utils import timezone

    from ..models import Product

    with transaction.atomic():
        changes = composite_cost_changes(product_ids, lock=True)
        for product, _old, new in changes:
            Product.objects.filter(pk=product.pk).update(
                preco_custo=new, preco_custo_total=new, updated_at=timezone.now(),
            )
    return changes


def available_stock(products):
    """`{pk: Availability}`: saldo registrado, limitado pelos componentes marcados.

    Só leitura: `current_stock` nunca é alterado, então o saldo volta sozinho
    quando o componente é reposto. Uma consulta por nível da ficha técnica,
    não por produto.
    """
    from ..models import Product, ProductComposition

    composite = Product.Format.COM_COMPOSICAO
    fractional = {
        Product.UnitType.METRO, Product.UnitType.M2, Product.UnitType.LITRO, Product.UnitType.QUILO,
    }
    products = {p.pk: p for p in products if p.pk}
    known = dict(products)
    limits = {}
    frontier = {pk for pk, p in products.items() if p.format == composite}
    while frontier:
        found = set()
        for edge in ProductComposition.objects.filter(
            parent_id__in=frontier, limits_stock=True, quantity__gt=0,
        ).select_related('component').order_by('component__name', 'pk'):
            limits.setdefault(edge.parent_id, []).append(edge)
            if edge.component_id not in known:
                known[edge.component_id] = edge.component
            if edge.component.format == composite:
                found.add(edge.component_id)
        frontier = found - limits.keys()

    def resolve(pk, path):
        product = known[pk]
        best = Availability(product.current_stock, '')
        if product.format != composite or len(path) >= MAX_BOM_DEPTH:
            return best
        for edge in limits.get(pk, ()):
            if edge.component_id == pk or edge.component_id in path:
                continue  # Ciclo.
            stock = max(resolve(edge.component_id, path | {pk}).quantity, Decimal('0'))
            step = Decimal('0.01') if product.unit_type in fractional else Decimal('1')
            possible = (stock / edge.quantity).quantize(step, rounding=ROUND_DOWN)
            if possible < best.quantity:
                best = Availability(possible, edge.component.name)
        return best

    return {pk: resolve(pk, frozenset()) for pk in products}


def attach_available_stock(products):
    """Preenche `available_stock` e `stock_limited_by` em cada produto, para as telas."""
    products = list(products)
    stock = available_stock(products)
    for product in products:
        product.available_stock, product.stock_limited_by = stock.get(
            product.pk, Availability(product.current_stock, ''),
        )
    return products


def stock_limited_products():
    """Produtos cujo saldo está hoje segurado por um componente marcado."""
    from ..models import Product

    return [p for p in attach_available_stock(Product.objects.filter(
        format=Product.Format.COM_COMPOSICAO, compositions__limits_stock=True,
    ).distinct()) if p.stock_limited_by]
