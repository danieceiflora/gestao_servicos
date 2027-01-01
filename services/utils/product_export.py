"""Exportação de /produtos em Excel e CSV."""
import csv
from decimal import Decimal
from io import BytesIO, StringIO

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill

from ..models import Product, ProductComposition
from .bom import attach_available_stock, component_stock_edges

# (título, largura, formato numérico ou None para texto)
COLUMNS = (
    ('Código', 16, None), ('Nome', 42, None), ('Formato', 16, None), ('Tipo', 18, None),
    ('Categoria', 22, None), ('Fornecedor', 26, None), ('Unidade', 18, None),
    ('Estoque', 14, '#,##0.00##'), ('Estoque mínimo', 15, '#,##0.00##'),
    ('Custo (R$)', 14, '#,##0.00'), ('Preço de venda (R$)', 18, '#,##0.00'),
    ('Valor em estoque (R$)', 20, '#,##0.00'), ('Estoque vem de', 36, None),
    ('NCM', 12, None), ('Situação', 12, None),
)


def product_rows(queryset):
    """Uma lista por produto, na ordem de `COLUMNS`. Números saem como Decimal."""
    products = attach_available_stock(queryset.select_related('category', 'supplier'))
    with_recipe = set(ProductComposition.objects.values_list('parent_id', flat=True))
    sources = {}
    for parent_id, name in component_stock_edges().order_by('component__name').values_list(
            'parent_id', 'component__name'):
        sources.setdefault(parent_id, []).append(name)
    for p in products:
        counted = p.format == Product.Format.COM_COMPOSICAO and p.pk in with_recipe
        yield [
            p.code or '', p.name, p.get_format_display(), p.get_type_display(),
            p.category.name if p.category else '', p.supplier.display_name if p.supplier else '',
            p.get_unit_type_display(), p.available_stock, p.min_stock, p.preco_custo, p.default_unit_price,
            Decimal('0') if counted else p.current_stock * p.preco_custo,
            ', '.join(sources.get(p.pk, [])) if counted else '',
            p.ncm or '', 'Ativo' if p.is_active else 'Inativo',
        ]


def _csv_cell(value):
    if isinstance(value, Decimal):
        integer, _, fraction = f'{value:f}'.partition('.')
        return f"{integer},{fraction.rstrip('0').ljust(2, '0')}"
    # Um nome começando por =, +, - ou @ seria executado como fórmula.
    return f"'{value}" if value[:1] in ('=', '+', '-', '@', '\t', '\r') else value


def to_csv(queryset):
    output = StringIO()
    writer = csv.writer(output, delimiter=';')
    writer.writerow([title for title, _width, _format in COLUMNS])
    writer.writerows([_csv_cell(v) for v in row] for row in product_rows(queryset))
    return output.getvalue().encode('utf-8-sig')


def to_xlsx(queryset):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Produtos'
    sheet.append([title for title, _width, _format in COLUMNS])
    for cell, (_title, width, _format) in zip(sheet[1], COLUMNS):
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', start_color='1E293B', end_color='1E293B')
        cell.alignment = Alignment(horizontal='center')
        sheet.column_dimensions[cell.column_letter].width = width
    for row_number, row in enumerate(product_rows(queryset), 2):
        for column, (value, (_title, _width, number_format)) in enumerate(zip(row, COLUMNS), 1):
            cell = sheet.cell(row=row_number, column=column)
            if number_format:
                cell.value, cell.number_format = value, number_format
            else:
                cell.value = ILLEGAL_CHARACTERS_RE.sub('', value)
                cell.data_type = 's'  # "=..." é texto, não fórmula.
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = sheet.dimensions
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
