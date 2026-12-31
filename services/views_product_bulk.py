"""Edição em massa de produtos. As regras ficam em utils/product_bulk.py."""
import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.paginator import Paginator
from django.http import JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.views.decorators.http import require_GET, require_POST

from .models import Product, ProductBulkEdit, ProductCategory, Supplier
from .utils import product_bulk as bulk
from .utils.bom import attach_available_stock
from .views_stock import is_manager

PAGE_SIZE = 50
PREVIEW_ROWS = 100
FILTER_PARAMS = (
    'search', 'category', 'supplier', 'type', 'status', 'source', 'active',
    'price_min', 'price_max', 'missing',
)


def manager_view(view):
    return login_required(user_passes_test(is_manager)(view))


def _build_rows(products, fields, choices):
    rows = []
    for product in attach_available_stock(products):
        cells = []
        for field in fields:
            value = bulk.canonical(product, field)
            text = bulk.display(value, field, choices)
            cells.append({
                'field': field, 'value': value, 'display': text,
                'initial': value if field.is_select else text,
                'locked': bulk.is_locked(product, field),
                'max_length': getattr(field.model_field, 'max_length', None) if field.kind == 'text' else None,
            })
        rows.append({
            'product': product, 'id': str(product.pk), 'cells': cells,
            'price': bulk.format_decimal(product.default_unit_price),
            'stock': bulk.format_decimal(product.available_stock, 0),
            'registered_stock': bulk.format_decimal(product.current_stock, 0),
        })
    return rows


@require_GET
@manager_view
def product_bulk_edit(request):
    choices = bulk.Choices()
    page_obj = Paginator(
        bulk.filter_products(request.GET).order_by('name', 'pk'), PAGE_SIZE,
    ).get_page(request.GET.get('page'))
    selected = [n for n in request.GET.getlist('cols') if n in bulk.FIELDS] or bulk.DEFAULT_COLUMNS
    fields = [f for f in bulk.FIELDS.values() if f.name in selected]

    # Só os filtros viajam para "todos os resultados"; página e colunas não.
    filters = QueryDict(mutable=True)
    for name in FILTER_PARAMS:
        if request.GET.get(name):
            filters[name] = request.GET[name]

    return render(request, 'services/product_bulk/edit.html', {
        'page_obj': page_obj,
        'rows': _build_rows(page_obj.object_list, fields, choices),
        'fields': fields,
        'column_groups': [
            (label, [(f, f in fields) for f in bulk.FIELDS.values() if f.group == key])
            for key, label in bulk.GROUPS
        ],
        'action_groups': [
            (label, [f for f in bulk.FIELDS.values() if f.group == key and f.batch])
            for key, label in bulk.GROUPS
        ],
        'roundings': bulk.ROUNDINGS.items(),
        'filters': filters,
        'categories': ProductCategory.objects.order_by('name'),
        'suppliers': Supplier.objects.order_by('name'),
        'types': Product.Type.choices,
        'sources': Product.RegistrationSource.choices,
        'config': {
            'query': filters.urlencode(),
            'total': page_obj.paginator.count,
            'ops': bulk.OPS,
            'priceOps': list(bulk.PRICE_OPS),
            'fields': {
                f.name: {
                    'label': f.label, 'kind': f.kind, 'price': f.is_price, 'nullable': f.nullable,
                    'options': list(choices.get(f).items()) if f.is_select else None,
                } for f in bulk.FIELDS.values()
            },
        },
    })


def _error_response(exc, status=400):
    return JsonResponse({'message': exc.message, 'errors': exc.errors}, status=status)


def _action_queryset(payload):
    if payload.get('all'):
        queryset = bulk.filter_products(QueryDict(str(payload.get('query') or '')))
        if queryset.count() != payload.get('expected'):
            raise bulk.BulkEditError(
                'A quantidade de produtos deste filtro mudou. Recarregue a página e confira a seleção.')
        return queryset
    ids = payload.get('ids')
    if not isinstance(ids, list) or not ids or not all(
            isinstance(i, str) and i.isascii() and i.isdigit() for i in ids):
        raise bulk.BulkEditError('Selecione ao menos um produto.')
    return Product.objects.filter(pk__in=ids)


@require_POST
@manager_view
def product_bulk_preview(request):
    try:
        payload = json.loads(request.body)
        if not isinstance(payload, dict):
            raise ValueError
    except ValueError:
        return JsonResponse({'message': 'Dados inválidos.', 'errors': []}, status=400)
    try:
        if payload.get('mode') == 'grid':
            changes, errors, notes = bulk.changes_from_grid(payload.get('cells'))
            description = 'Edição na grade'
        else:
            action = payload.get('action')
            changes, errors, notes = bulk.changes_from_action(_action_queryset(payload), action)
            description = bulk.describe_action(action)
        if not changes and not errors and notes:
            raise bulk.BulkEditError('Nenhuma alteração a fazer. ' + ' '.join(notes))
        batch = bulk.create_preview(request.user, changes, errors, description)
        notes = notes + bulk.composite_notes(changes)
    except bulk.BulkEditError as exc:
        return _error_response(exc)
    return JsonResponse({'html': render_to_string('services/product_bulk/_preview.html', {
        'batch': batch, 'items': batch.items.all()[:PREVIEW_ROWS],
        'hidden_count': max(batch.change_count - PREVIEW_ROWS, 0), 'notes': notes,
    }, request=request)})


@require_POST
@manager_view
def product_bulk_apply(request, pk):
    try:
        batch = bulk.apply_preview(pk, request.user)
    except bulk.BulkEditError as exc:
        return _error_response(exc, status=409)
    messages.success(
        request,
        f'{batch.product_count} produto(s) atualizado(s). Para reverter, abra o histórico de edições em massa.',
    )
    return JsonResponse({'ok': True})


@require_GET
@manager_view
def product_bulk_history(request):
    batches = ProductBulkEdit.objects.exclude(
        status=ProductBulkEdit.Status.PREVIA).select_related('user', 'undone_by').order_by('-applied_at')
    return render(request, 'services/product_bulk/history.html', {
        'page_obj': Paginator(batches, 20).get_page(request.GET.get('page')),
    })


@require_GET
@manager_view
def product_bulk_detail(request, pk):
    batch = get_object_or_404(ProductBulkEdit.objects.select_related('user', 'undone_by'), pk=pk)
    return render(request, 'services/product_bulk/detail.html', {
        'batch': batch,
        'page_obj': Paginator(batch.items.all(), 100).get_page(request.GET.get('page')),
        'skipped_count': batch.items.exclude(undo_note='').count(),
    })


@require_POST
@manager_view
def product_bulk_undo(request, pk):
    get_object_or_404(ProductBulkEdit, pk=pk)
    try:
        _batch, restored, skipped = bulk.undo(pk, request.user)
    except bulk.BulkEditError as exc:
        messages.error(request, exc.message)
    else:
        if skipped:
            messages.warning(
                request,
                f'{restored} alteração(ões) desfeita(s); {skipped} mantida(s). Veja o motivo em cada linha.')
        else:
            messages.success(request, f'{restored} alteração(ões) desfeita(s).')
    return redirect('product_bulk_detail', pk=pk)
