"""Edição em massa de produtos: filtros, validação, prévia, aplicação e desfazer.

Todo o domínio mora aqui; as views só traduzem HTTP. Duas regras sustentam o
módulo:

1. **O que foi confirmado é exatamente o que foi mostrado.** A prévia é gravada
   (`ProductBulkEdit` com status PREVIA) e a confirmação aplica essas linhas,
   sem recalcular nada.
2. **Nunca sobrescrever em silêncio.** Aplicar exige que o valor atual ainda
   seja o "antes" da prévia; desfazer exige que ainda seja o "depois".

`current_stock` não é editável de propósito: saldo só muda com StockMovement.
"""
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from ..models import (
    Product, ProductBulkEdit, ProductBulkEditItem, ProductCategory, Supplier,
)
from .bom import composites_using, refresh_composite_costs, stock_limited_products

BATCH_SIZE = 200
PREVIEW_TTL = timedelta(days=1)
MAX_ERRORS = 50


class BulkEditError(Exception):
    """Lote recusado. `errors` é uma lista de {product_id, field, message}."""

    def __init__(self, message, errors=None):
        super().__init__(message)
        self.message = message
        self.errors = errors or []


@dataclass(frozen=True)
class BulkField:
    name: str
    group: str
    label: str
    kind: str  # text | digits | decimal | bool | choice | fk
    lengths: tuple = ()     # tamanhos aceitos, para kind == digits
    batch: bool = True      # disponível em "mesma mudança em muitos"

    @property
    def model_field(self):
        return Product._meta.get_field(self.name)

    @property
    def nullable(self):
        return self.model_field.null

    @property
    def is_price(self):
        return self.name in PRICE_FIELDS

    @property
    def is_select(self):
        return self.kind in ('bool', 'choice', 'fk')


PRICE_FIELDS = ('default_unit_price', 'preco_custo')

GROUPS = [
    ('precos', 'Preços'),
    ('cadastro', 'Cadastro'),
    ('estoque', 'Estoque mín./máx.'),
    ('fiscal', 'Fiscal'),
]

FIELDS = {f.name: f for f in [
    BulkField('default_unit_price', 'precos', 'Preço de venda', 'decimal'),
    BulkField('preco_custo', 'precos', 'Preço de custo', 'decimal'),
    BulkField('name', 'cadastro', 'Nome', 'text', batch=False),
    BulkField('code', 'cadastro', 'Código', 'text', batch=False),
    BulkField('supplier_code', 'cadastro', 'Cód. no fornecedor', 'text', batch=False),
    BulkField('barcode', 'cadastro', 'GTIN/EAN', 'text', batch=False),
    BulkField('category', 'cadastro', 'Categoria', 'fk'),
    BulkField('supplier', 'cadastro', 'Fornecedor', 'fk'),
    BulkField('type', 'cadastro', 'Tipo', 'choice'),
    BulkField('unit_type', 'cadastro', 'Unidade', 'choice'),
    BulkField('is_active', 'cadastro', 'Ativo', 'bool'),
    BulkField('requires_finishing', 'cadastro', 'Exige acabamento', 'bool'),
    BulkField('min_stock', 'estoque', 'Estoque mínimo', 'decimal'),
    BulkField('max_stock', 'estoque', 'Estoque máximo', 'decimal'),
    BulkField('ncm', 'fiscal', 'NCM', 'digits', lengths=(8,)),
    BulkField('cest', 'fiscal', 'CEST', 'digits', lengths=(7,)),
    BulkField('cfop_padrao', 'fiscal', 'CFOP', 'digits', lengths=(4,)),
    BulkField('origem_mercadoria', 'fiscal', 'Origem', 'choice'),
    BulkField('csosn', 'fiscal', 'CSOSN', 'digits', lengths=(3,)),
    BulkField('cst_icms', 'fiscal', 'CST ICMS', 'digits', lengths=(2,)),
    BulkField('cst_pis', 'fiscal', 'CST PIS', 'digits', lengths=(2,)),
    BulkField('cst_cofins', 'fiscal', 'CST COFINS', 'digits', lengths=(2,)),
    BulkField('aliquota_ibpt_fed', 'fiscal', 'IBPT federal (%)', 'decimal'),
    BulkField('aliquota_ibpt_est', 'fiscal', 'IBPT estadual (%)', 'decimal'),
    BulkField('aliquota_ibpt_mun', 'fiscal', 'IBPT municipal (%)', 'decimal'),
]}

DEFAULT_COLUMNS = ['code', 'default_unit_price', 'preco_custo', 'category', 'ncm']

PRICE_OPS = {
    'inc_pct': 'Aumentar em %',
    'dec_pct': 'Diminuir em %',
    'inc_val': 'Somar R$',
    'dec_val': 'Subtrair R$',
    'markup': 'Markup sobre o custo (%)',
}
OPS = {'set': 'Definir como', 'clear': 'Limpar', **PRICE_OPS}

ROUNDINGS = {
    '': 'Sem arredondamento',
    '0.05': 'Múltiplo de R$ 0,05',
    '0.10': 'Múltiplo de R$ 0,10',
    '0.50': 'Múltiplo de R$ 0,50',
    '1.00': 'Valor inteiro',
    'end_90': 'Terminar em ,90',
    'end_99': 'Terminar em ,99',
}


# --- Filtros -----------------------------------------------------------------

def _filter_decimal(value):
    try:
        return parse_decimal(value)
    except ValidationError:
        return None


def filter_stock_status(qs, status):
    """Situação pelo saldo disponível, não pelo registrado.

    Os produtos que usam o estoque de um componente são classificados em Python;
    os demais, no banco.
    """
    limited = stock_limited_products()
    if status == 'low':
        registered = Q(current_stock__gt=0, current_stock__lte=F('min_stock'))
        matches = [p.pk for p in limited if 0 < p.available_stock <= p.min_stock]
    elif status == 'zero':
        registered = Q(current_stock__lte=0)
        matches = [p.pk for p in limited if p.available_stock <= 0]
    else:
        registered = Q(current_stock__gt=F('min_stock'))
        matches = [p.pk for p in limited if p.available_stock > p.min_stock]
    return qs.filter((registered & ~Q(pk__in=[p.pk for p in limited])) | Q(pk__in=matches))


def filter_products(params, queryset=None):
    """Filtros compartilhados por /produtos/ e pela edição em massa."""
    qs = Product.objects.all() if queryset is None else queryset
    search = (params.get('search') or '').strip()
    if search:
        qs = qs.filter(Q(name__icontains=search) | Q(code__icontains=search))
    if params.get('format') in Product.Format.values:
        qs = qs.filter(format=params.get('format'))
    for param in ('category', 'supplier'):
        try:
            # Categoria usa pk inteiro; fornecedor, UUID.
            pk = Product._meta.get_field(param).to_python(params.get(param) or None)
        except ValidationError:
            continue
        if pk is not None:
            qs = qs.filter(**{f'{param}_id': pk})
    if params.get('source') in Product.RegistrationSource.values:
        qs = qs.filter(registration_source=params.get('source'))
    if params.get('type') in Product.Type.values:
        qs = qs.filter(type=params.get('type'))

    status = params.get('status')
    if status in ('low', 'zero', 'ok'):
        qs = filter_stock_status(qs, status)

    if params.get('active') in ('1', '0'):
        qs = qs.filter(is_active=params.get('active') == '1')

    price_min = _filter_decimal(params.get('price_min'))
    price_max = _filter_decimal(params.get('price_max'))
    if price_min is not None:
        qs = qs.filter(default_unit_price__gte=price_min)
    if price_max is not None:
        qs = qs.filter(default_unit_price__lte=price_max)

    missing = params.get('missing')
    if missing == 'ncm':
        qs = qs.filter(Q(ncm__isnull=True) | Q(ncm=''))
    elif missing == 'cost':
        qs = qs.filter(preco_custo=0)
    elif missing == 'category':
        qs = qs.filter(category__isnull=True)
    return qs


# --- Valores: texto digitado <-> Python <-> forma canônica gravada -----------

_THOUSANDS = re.compile(r'^-?[1-9]\d{0,2}(\.\d{3})+$')


def parse_decimal(raw):
    """Número em formato brasileiro. "1.234" é mil duzentos e trinta e quatro,
    como na tela; "0.5" e "12.5" também são aceitos. Vazio devolve None."""
    text = re.sub(r'R\$|%|\s', '', str(raw if raw is not None else ''))
    if not text:
        return None
    if ',' in text:
        text = text.replace('.', '').replace(',', '.')
    elif _THOUSANDS.match(text):
        text = text.replace('.', '')
    if not re.fullmatch(r'-?\d+(\.\d+)?', text):
        raise ValidationError('Número inválido.')
    try:
        return Decimal(text)
    except InvalidOperation:
        raise ValidationError('Número inválido.')


def format_decimal(value, min_places=2):
    text = f'{value:,.4f}'.replace(',', '_').replace('.', ',').replace('_', '.')
    integer, fraction = text.split(',')
    fraction = fraction.rstrip('0').ljust(min_places, '0')
    return f'{integer},{fraction}' if fraction else integer


class Choices:
    """Opções dos selects, carregadas uma vez por requisição."""

    def __init__(self):
        self._cache = {}

    def get(self, field):
        """dict {valor canônico: rótulo}, na ordem de exibição."""
        if field.name not in self._cache:
            if field.kind == 'bool':
                options = {'1': 'Sim', '0': 'Não'}
            elif field.kind == 'choice':
                options = {str(v): str(l) for v, l in field.model_field.choices}
            elif field.name == 'category':
                options = {str(c.pk): str(c) for c in ProductCategory.objects.order_by('name')}
            else:
                options = {str(s.pk): s.display_name for s in Supplier.objects.all()}
                options = dict(sorted(options.items(), key=lambda kv: kv[1].casefold()))
            self._cache[field.name] = options
        return self._cache[field.name]


def canonical(product, field):
    """Valor atual do produto como texto estável, comparável e gravável."""
    value = getattr(product, field.model_field.attname)
    if value is None:
        return ''
    if field.kind == 'bool':
        return '1' if value else '0'
    if field.kind == 'decimal':
        return _canonical_decimal(value, field)
    return str(value)


def _canonical_decimal(value, field):
    places = field.model_field.decimal_places
    return str(Decimal(value).quantize(Decimal(1).scaleb(-places)))


def display(value, field, choices):
    if value == '':
        return ''
    if field.is_select:
        return choices.get(field).get(value, f'(removido #{value})')
    if field.kind == 'decimal':
        return format_decimal(Decimal(value), 0 if field.group == 'estoque' else 2)
    return value


def parse_value(raw, field, choices):
    """Valida o que o usuário digitou e devolve a forma canônica."""
    raw = str(raw if raw is not None else '').strip()
    if field.is_select:
        if raw == '' and field.nullable:
            return ''
        if raw not in choices.get(field):
            raise ValidationError('Opção inválida.')
        return raw

    if field.kind == 'decimal':
        value = parse_decimal(raw)
        if value is None:
            raise ValidationError('Informe um valor.')
        return validate_decimal(value, field)

    if field.kind == 'digits':
        raw = re.sub(r'[.\-/\s]', '', raw)
        if raw and not (raw.isascii() and raw.isdigit() and len(raw) in field.lengths):
            raise ValidationError(f'{field.label} deve ter {field.lengths[0]} dígitos.')
        return raw

    if not raw:
        if field.nullable:
            return ''
        raise ValidationError('Este campo é obrigatório.')
    field.model_field.run_validators(raw)
    return raw


def validate_decimal(value, field):
    if value < 0:
        raise ValidationError('O valor não pode ser negativo.')
    places = field.model_field.decimal_places
    if value != value.quantize(Decimal(1).scaleb(-places)):
        raise ValidationError(f'Use no máximo {places} casas decimais.')
    limit = Decimal(10) ** (field.model_field.max_digits - places)
    if value >= limit:
        raise ValidationError('Valor alto demais para este campo.')
    return _canonical_decimal(value, field)


def _assign(product, field, value):
    """Escreve a forma canônica no atributo do produto (sem salvar)."""
    if value == '':
        python_value = None
    elif field.kind == 'bool':
        python_value = value == '1'
    else:
        python_value = field.model_field.to_python(value)
    setattr(product, field.model_field.attname, python_value)


def is_locked(product, field):
    """O custo de um produto composto é a soma da ficha técnica."""
    return field.name == 'preco_custo' and product.format == Product.Format.COM_COMPOSICAO


LOCKED_MESSAGE = 'O custo deste produto vem da composição.'


# --- Montagem das mudanças ---------------------------------------------------

def _error(product, field, message):
    return {
        'product_id': str(product.pk) if product else '',
        'product': product.name if product else '',
        'field': field.name if field else '',
        'label': field.label if field else '',
        'message': message,
    }


def _message(exc):
    return ' '.join(exc.messages)


def changes_from_grid(cells):
    """`cells`: [{id, field, old, new}] — `old` é o canônico que a tela recebeu."""
    choices = Choices()
    if not isinstance(cells, list) or not all(isinstance(c, dict) for c in cells):
        raise BulkEditError('Dados inválidos.')
    ids = {str(c.get('id')) for c in cells}
    if not all(i.isascii() and i.isdigit() for i in ids):
        raise BulkEditError('Dados inválidos.')
    products = {str(p.pk): p for p in Product.objects.filter(pk__in=ids)}

    changes, errors, seen = [], [], set()
    for cell in cells:
        field = FIELDS.get(cell.get('field'))
        product = products.get(str(cell.get('id')))
        if field is None:
            raise BulkEditError('Campo não permitido na edição em massa.')
        if product is None:
            raise BulkEditError('Um dos produtos não existe mais. Recarregue a página.')
        if (product.pk, field.name) in seen:
            raise BulkEditError('Dados inválidos.')
        seen.add((product.pk, field.name))

        current = canonical(product, field)
        if is_locked(product, field):
            errors.append(_error(product, field, LOCKED_MESSAGE))
            continue
        try:
            new = parse_value(cell.get('new'), field, choices)
        except ValidationError as exc:
            errors.append(_error(product, field, _message(exc)))
            continue
        if new == current:
            continue
        if current != str(cell.get('old', '')):
            shown = display(current, field, choices) or 'vazio'
            errors.append(_error(
                product, field,
                f'Outra pessoa alterou este campo; o valor atual é {shown}. '
                'Recarregue a página para continuar.',
            ))
            continue
        changes.append((product, field, current, new))
    return changes, errors, []


def _round_price(value, rounding):
    if rounding in ('end_90', 'end_99'):
        ending = Decimal('0.90') if rounding == 'end_90' else Decimal('0.99')
        units = (value - ending).quantize(Decimal(1), ROUND_HALF_UP)
        return max(units, Decimal(0)) + ending
    if rounding:
        step = Decimal(rounding)
        return (value / step).quantize(Decimal(1), ROUND_HALF_UP) * step
    return value.quantize(Decimal('0.01'), ROUND_HALF_UP)


def changes_from_action(queryset, action):
    """Mesma mudança em todos os produtos do queryset.

    `action`: {field, op, value, rounding}. Produtos em que a conta não faz
    sentido (preço zerado, custo vindo da composição) são pulados e contados.
    """
    choices = Choices()
    if not isinstance(action, dict):
        raise BulkEditError('Dados inválidos.')
    field = FIELDS.get(action.get('field'))
    op = action.get('op')
    rounding = action.get('rounding') or ''
    if field is None or not field.batch or op not in OPS:
        raise BulkEditError('Escolha um campo e uma ação válidos.')
    if op in PRICE_OPS and not field.is_price or op == 'markup' and field.name != 'default_unit_price':
        raise BulkEditError('Esta ação não se aplica ao campo escolhido.')
    if op == 'clear' and not field.nullable:
        raise BulkEditError(f'{field.label} não pode ficar vazio.')
    if rounding not in ROUNDINGS:
        raise BulkEditError('Arredondamento inválido.')

    fixed = amount = None
    try:
        if op == 'clear':
            fixed = ''
        elif op == 'set':
            if str(action.get('value') or '').strip() == '':
                raise ValidationError('Informe um valor.')
            fixed = parse_value(action.get('value'), field, choices)
        else:
            amount = parse_decimal(action.get('value'))
            if amount is None or amount <= 0:
                raise ValidationError('Informe um valor maior que zero.')
    except ValidationError as exc:
        raise BulkEditError(_message(exc))

    changes, errors = [], []
    skipped = defaultdict(int)
    for product in queryset:
        if is_locked(product, field):
            skipped['com custo calculado pela composição'] += 1
            continue
        current = canonical(product, field)
        if fixed is not None:
            new = fixed
        else:
            base = product.preco_custo if op == 'markup' else getattr(product, field.name)
            if base <= 0 and op != 'inc_val':
                skipped['sem custo cadastrado' if op == 'markup' or field.name == 'preco_custo'
                        else 'sem preço cadastrado'] += 1
                continue
            value = {
                'inc_pct': lambda: base * (1 + amount / 100),
                'dec_pct': lambda: base * (1 - amount / 100),
                'inc_val': lambda: base + amount,
                'dec_val': lambda: base - amount,
                'markup': lambda: base * (1 + amount / 100),
            }[op]()
            try:
                # Antes de arredondar: ",90" transformaria um negativo em 0,90.
                if value < 0:
                    raise ValidationError('O valor não pode ser negativo.')
                new = validate_decimal(_round_price(value, rounding), field)
            except ValidationError as exc:
                errors.append(_error(product, field, _message(exc)))
                continue
        if new != current:
            changes.append((product, field, current, new))
    notes = [f'{count} produto(s) {reason}: não serão alterados.' for reason, count in skipped.items()]
    return changes, errors, notes


def composite_notes(changes):
    """Avisa, na prévia, que o custo de outros produtos também vai mudar."""
    count = len(composites_using({p.pk for p, field, _old, _new in changes if field.name == 'preco_custo'}))
    if not count:
        return []
    return [f'O custo de {count} produto(s) com composição que usam estes itens será recalculado.']


def describe_action(action):
    field, op = FIELDS[action['field']], action['op']
    text = f'{field.label}: {OPS[op].lower()}'
    if op != 'clear':
        value = str(action.get('value')).strip()
        if field.is_select:
            value = Choices().get(field).get(value, value)
        text += f' {value}'
    if op in PRICE_OPS and action.get('rounding'):
        text += f' ({ROUNDINGS[action["rounding"]].lower()})'
    return text[:255]


def _code_conflicts(new_codes):
    """`new_codes`: {product_pk: código final}. Devolve os pks em conflito.

    Avalia o estado final, para permitir troca de códigos dentro do lote.
    """
    owners = defaultdict(list)
    for pk, code in new_codes.items():
        if code:
            owners[code].append(pk)
    conflicts = {pk for pks in owners.values() if len(pks) > 1 for pk in pks}
    taken = Product.objects.filter(code__in=list(owners)).exclude(
        pk__in=list(new_codes)
    ).values_list('code', flat=True)
    for code in taken:
        conflicts.update(owners[code])
    return conflicts


# --- Prévia / aplicar / desfazer ---------------------------------------------

@transaction.atomic
def create_preview(user, changes, errors, description):
    """Grava a prévia. Qualquer erro recusa o lote inteiro."""
    errors = list(errors)
    code_changes = {p.pk: (p, f, new) for p, f, _old, new in changes if f.name == 'code'}
    if code_changes:
        for pk in _code_conflicts({pk: new for pk, (_p, _f, new) in code_changes.items()}):
            product, field, new = code_changes[pk]
            errors.append(_error(product, field, f'O código {new} já é usado por outro produto.'))
    if errors:
        raise BulkEditError(
            f'{len(errors)} valor(es) precisam de correção. Nada foi alterado.', errors[:MAX_ERRORS],
        )
    if not changes:
        raise BulkEditError('Nenhuma alteração: os produtos já estão com esses valores.')

    ProductBulkEdit.objects.filter(
        status=ProductBulkEdit.Status.PREVIA, created_at__lt=timezone.now() - PREVIEW_TTL,
    ).delete()

    choices = Choices()
    bulk = ProductBulkEdit.objects.create(
        user=user, description=description,
        product_count=len({p.pk for p, *_ in changes}), change_count=len(changes),
    )
    ProductBulkEditItem.objects.bulk_create([
        ProductBulkEditItem(
            bulk_edit=bulk, product=product, product_name=product.name, field=field.name,
            old_value=old, new_value=new,
            old_display=display(old, field, choices), new_display=display(new, field, choices),
        )
        for product, field, old, new in changes
    ], batch_size=BATCH_SIZE)
    return bulk


def _lock_products(ids):
    # Ordem fixa por pk: dois lotes simultâneos não entram em deadlock.
    return {p.pk: p for p in Product.objects.select_for_update().filter(pk__in=ids).order_by('pk')}


def _write(assignments):
    """`assignments`: [(product, field, valor canônico)], produtos já travados.

    Grava só as colunas alteradas, para não regravar `current_stock` com um
    valor lido antes de uma venda concorrente.
    """
    by_product = defaultdict(list)
    products = {}
    for product, field, value in assignments:
        _assign(product, field, value)
        products[product.pk] = product
        by_product[product.pk].append(field.name)

    # `code` é único: libera os antigos antes, senão uma troca A<->B colide.
    code_ids = [pk for pk, names in by_product.items() if 'code' in names]
    if code_ids:
        Product.objects.filter(pk__in=code_ids).update(code=None)

    now = timezone.now()
    groups = defaultdict(list)
    for pk, names in by_product.items():
        products[pk].updated_at = now
        groups[tuple(sorted(names))].append(products[pk])
    for names, group in groups.items():
        Product.objects.bulk_update(group, [*names, 'updated_at'], batch_size=BATCH_SIZE)
    refresh_composite_costs({pk for pk, names in by_product.items() if 'preco_custo' in names})


def _fk_exists(field, value, choices):
    return field.kind != 'fk' or value == '' or value in choices.get(field)


@transaction.atomic
def apply_preview(bulk_id, user):
    bulk = ProductBulkEdit.objects.select_for_update().filter(pk=bulk_id, user=user).first()
    if bulk is None:
        raise BulkEditError('Esta prévia expirou. Gere uma nova.')
    if bulk.status != ProductBulkEdit.Status.PREVIA:
        raise BulkEditError('Este lote já foi aplicado.')

    items = list(bulk.items.all())
    products = _lock_products({i.product_id for i in items if i.product_id})
    choices = Choices()
    assignments, errors = [], []
    for item in items:
        field, product = FIELDS[item.field], products.get(item.product_id)
        if product is None:
            errors.append({'product_id': '', 'product': item.product_name, 'field': field.name,
                           'label': field.label, 'message': 'O produto foi excluído.'})
        elif is_locked(product, field):
            errors.append(_error(product, field, LOCKED_MESSAGE))
        elif canonical(product, field) != item.old_value:
            shown = display(canonical(product, field), field, choices) or 'vazio'
            errors.append(_error(product, field, f'O valor mudou depois da prévia; agora é {shown}.'))
        elif not _fk_exists(field, item.new_value, choices):
            errors.append(_error(product, field, f'{item.new_display} foi excluído(a).'))
        else:
            assignments.append((product, field, item.new_value))

    codes = {p.pk: value for p, f, value in assignments if f.name == 'code'}
    for pk in _code_conflicts(codes) if codes else ():
        errors.append(_error(products[pk], FIELDS['code'],
                             f'O código {codes[pk]} já é usado por outro produto.'))
    if errors:
        raise BulkEditError(
            'Os produtos mudaram depois da prévia. Nada foi alterado; recarregue e tente de novo.',
            errors[:MAX_ERRORS],
        )

    _write(assignments)
    bulk.status = ProductBulkEdit.Status.APLICADO
    bulk.applied_at = timezone.now()
    bulk.save(update_fields=['status', 'applied_at'])
    return bulk


@transaction.atomic
def undo(bulk_id, user):
    """Restaura o "antes" dos campos que ninguém alterou desde então."""
    bulk = ProductBulkEdit.objects.select_for_update().filter(pk=bulk_id).first()
    if bulk is None or bulk.status != ProductBulkEdit.Status.APLICADO:
        raise BulkEditError('Este lote não pode ser desfeito.')

    items = list(bulk.items.all())
    products = _lock_products({i.product_id for i in items if i.product_id})
    choices = Choices()
    restorable = {}
    for item in items:
        field, product = FIELDS[item.field], products.get(item.product_id)
        if product is None:
            item.undo_note = 'Produto excluído.'
        elif canonical(product, field) != item.new_value:
            item.undo_note = 'Alterado depois do lote.'
        elif is_locked(product, field):
            item.undo_note = LOCKED_MESSAGE
        elif not _fk_exists(field, item.old_value, choices):
            item.undo_note = f'{item.old_display} foi excluído(a).'
        else:
            restorable[item.pk] = item

    # Pular um código pode ocupar o antigo código de outro: repete até estabilizar.
    while True:
        codes = {i.product_id: i for i in restorable.values() if i.field == 'code'}
        conflicts = _code_conflicts({pk: i.old_value for pk, i in codes.items()}) if codes else set()
        if not conflicts:
            break
        for pk in conflicts:
            codes[pk].undo_note = 'O código anterior está em uso por outro produto.'
            del restorable[codes[pk].pk]

    _write([(products[i.product_id], FIELDS[i.field], i.old_value) for i in restorable.values()])
    skipped = [i for i in items if i.undo_note]
    ProductBulkEditItem.objects.bulk_update(skipped, ['undo_note'], batch_size=BATCH_SIZE)
    bulk.status = ProductBulkEdit.Status.DESFEITO
    bulk.undone_at = timezone.now()
    bulk.undone_by = user
    bulk.save(update_fields=['status', 'undone_at', 'undone_by'])
    return bulk, len(restorable), len(skipped)
