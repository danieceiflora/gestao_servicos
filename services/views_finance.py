from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from django.views.decorators.http import require_POST
from .sale_cancellation import cancel_sale, has_receipts, guard_installment_payment, lock_open_installment
from django.contrib.auth.decorators import login_required, user_passes_test
from django.db.models import Sum, Q, F, Avg, Count, Max, Exists, OuterRef
from django.db import transaction, IntegrityError
from django.core import signing
from django.utils import timezone
from django.core.paginator import Paginator
from decimal import Decimal, InvalidOperation
from datetime import datetime, date, timedelta
import json
import calendar as _cal
from core.formatting import format_money_br
from core.tz_utils import local_today, safe_make_aware
from .models import ServiceOrderTask, ServiceOrderTeam, Professional, User, ServicePayment, Sale, SaleItem, Product, StockMovement, PaymentMethod, SalePayment, Expense, ExpenseInstallment, Client, RecurrenceRule, FinanceSettings, BankAccount, InstallmentPayment, PaymentAttachment, FinancialCategory, SaleReturn, SaleReturnItem, SaleRefund, SaleRefundPayment, SaleRefundAttachment, ProductVariant, SaleSettings, ServiceOrder, Billing, Installment
from .forms import SaleForm, SaleItemFormSet, PaymentMethodForm, ExpenseForm, ExpenseInstallmentFormSet, SupplierQuickForm, FinanceSettingsForm, SaleSettingsForm
from .expense_engine import generate_expense_installments, split_expense_amount
from django.http import HttpResponse, JsonResponse, FileResponse
import csv
import logging
import re
from io import BytesIO
from pathlib import Path

logger = logging.getLogger(__name__)
from dateutil.relativedelta import relativedelta
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib import colors
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet

from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
from .models import Billing, Installment
from .utils.bom import attach_available_stock

def is_manager(user):
    return user.is_superuser or user.role in [User.Roles.ADMIN, User.Roles.MANAGER]


def _sale_target_status(request, form):
    """Resolve a intenção de salvamento sem sobrescrever o status selecionado."""
    if request.POST.get('save_as_draft') == '1':
        return Sale.Status.RASCUNHO
    return form.cleaned_data['status']


SALE_NUMBER_PREVIEW_SALT = 'services.sale_number_preview'


def _next_sale_number():
    return (Sale.objects.aggregate(Max('number'))['number__max'] or 1000) + 1


def _posted_sale_number_preview(request):
    token = request.POST.get('sale_number_preview', '')
    if not token:
        return None
    try:
        data = signing.loads(token, salt=SALE_NUMBER_PREVIEW_SALT)
    except signing.BadSignature:
        return None
    if not isinstance(data, dict):
        return None
    number = data.get('number')
    if data.get('user_id') != request.user.pk or type(number) is not int or number < 1001:
        return None
    return number


def _save_new_sale_with_preview(sale, preview_number):
    """Resolve a prévia no primeiro INSERT; o índice único decide eventuais corridas."""
    candidate = preview_number if not Sale.objects.filter(number=preview_number).exists() else None
    for _ in range(5):
        sale.number = candidate
        try:
            # Savepoint: um conflito de unicidade não invalida a transação da venda.
            with transaction.atomic():
                sale.save()
            return
        except IntegrityError:
            if not Sale.objects.filter(number=sale.number).exists():
                raise
            sale.pk = None
            sale._state.adding = True
            candidate = None
    raise IntegrityError('Não foi possível atribuir um número único à venda. Tente novamente.')

@login_required
@user_passes_test(is_manager)
def payment_method_list(request):
    methods = PaymentMethod.objects.all().order_by('descricao')
    context = {
        'methods': methods,
        'title': 'Métodos de Pagamento',
    }
    return render(request, 'services/finance/payment_method_list.html', context)

@login_required
@user_passes_test(is_manager)
def payment_method_create(request):
    if request.method == 'POST':
        form = PaymentMethodForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "Método de pagamento criado com sucesso!")
            return redirect('payment_method_list')
    else:
        form = PaymentMethodForm()
    
    context = {
        'form': form,
        'title': 'Novo Método de Pagamento',
        'is_edit': False
    }
    return render(request, 'services/finance/payment_method_form.html', context)

@login_required
@user_passes_test(is_manager)
def payment_method_edit(request, pk):
    method = get_object_or_404(PaymentMethod, pk=pk)
    if request.method == 'POST':
        form = PaymentMethodForm(request.POST, instance=method)
        if form.is_valid():
            form.save()
            messages.success(request, "Método de pagamento atualizado com sucesso!")
            return redirect('payment_method_list')
    else:
        form = PaymentMethodForm(instance=method)
    
    context = {
        'form': form,
        'title': f'Editar: {method.descricao}',
        'is_edit': True
    }
    return render(request, 'services/finance/payment_method_form.html', context)

@login_required
@user_passes_test(is_manager)
def payment_method_toggle(request, pk):
    method = get_object_or_404(PaymentMethod, pk=pk)
    method.ativo = not method.ativo
    method.save()
    status = "ativado" if method.ativo else "desativado"
    messages.success(request, f"Método de pagamento {method.descricao} {status} com sucesso!")
    return redirect('payment_method_list')

@login_required
@user_passes_test(is_manager)
def finance_dashboard(request):
    now = timezone.now()

    def _period_param(name, default, minimum, maximum=None):
        try:
            value = int(request.GET.get(name, default))
        except (TypeError, ValueError):
            return default
        if value < minimum or (maximum is not None and value > maximum):
            return default
        return value

    month = _period_param('month', now.month, 1, 12)
    year = _period_param('year', now.year, 1, 9998)

    tz = timezone.get_current_timezone()
    start_of_month = safe_make_aware(datetime(year, month, 1), tz)
    if month == 12:
        end_of_month = safe_make_aware(datetime(year + 1, 1, 1), tz)
    else:
        end_of_month = safe_make_aware(datetime(year, month + 1, 1), tz)

    try:
        from dateutil.relativedelta import relativedelta as _rdelta
        _has_rdelta = True
    except ImportError:
        _has_rdelta = False

    def _prev_month(y, m, n):
        if _has_rdelta:
            d = date(y, m, 1) - _rdelta(months=n)
            return d.year, d.month
        total = m - 1 - n
        return y + total // 12, total % 12 + 1

    bi_months_meta = []
    for i in range(5, -1, -1):
        my, mm = _prev_month(year, month, i)
        _, ld = _cal.monthrange(my, mm)
        ms = date(my, mm, 1)
        me = date(my, mm, ld)
        tz_obj = timezone.get_current_timezone()
        ms_dt = safe_make_aware(datetime(my, mm, 1), tz_obj)
        me_dt = safe_make_aware(datetime(my, mm, ld, 23, 59, 59), tz_obj)
        label = f"{mm:02d}/{my}"
        bi_months_meta.append((my, mm, ms, me, ms_dt, me_dt, label))

    monthly_revenue_labels = [m[6] for m in bi_months_meta]
    monthly_revenue_values = []
    for my, mm, ms, me, ms_dt, me_dt, _ in bi_months_meta:
        rev = SalePayment.objects.filter(
            data_pagamento__date__gte=ms,
            data_pagamento__date__lte=me,
        ).aggregate(total=Sum('valor_bruto'))['total'] or Decimal('0')
        monthly_revenue_values.append(float(rev))

    monthly_expense_values = []
    for my, mm, ms, me, ms_dt, me_dt, _ in bi_months_meta:
        exp = InstallmentPayment.objects.filter(
            payment_date__gte=ms,
            payment_date__lte=me,
            is_discount=False,
        ).aggregate(total=Sum('amount'))['total'] or Decimal('0')
        monthly_expense_values.append(float(exp))

    _cur_my, _cur_mm, _cur_ms, _cur_me = bi_months_meta[-1][:4]
    dre_receita = SalePayment.objects.filter(
        data_pagamento__date__gte=_cur_ms,
        data_pagamento__date__lte=_cur_me,
    ).aggregate(total=Sum('valor_bruto'))['total'] or Decimal('0')

    dre_despesas = InstallmentPayment.objects.filter(
        payment_date__gte=_cur_ms,
        payment_date__lte=_cur_me,
        is_discount=False,
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0')

    dre_resultado = dre_receita - dre_despesas

    avg_ticket = ServiceOrder.objects.filter(
        status__in=[ServiceOrder.Status.FINALIZADO, ServiceOrder.Status.CONCLUIDA],
        finished_at__gte=bi_months_meta[-1][4],
        finished_at__lte=bi_months_meta[-1][5],
        estimated_value__isnull=False,
    ).aggregate(avg=Avg('estimated_value'))['avg'] or Decimal('0')

    today_date = date.today()
    total_active_installments = Installment.objects.exclude(
        status__in=[Installment.Status.PAGO, Installment.Status.CANCELADO]
    ).count()
    overdue_installments = Installment.objects.filter(
        Q(status=Installment.Status.ATRASADO) |
        Q(status=Installment.Status.PENDENTE, due_date__lt=today_date)
    ).count()
    inadimplencia_rate = round(
        (overdue_installments / total_active_installments * 100)
        if total_active_installments > 0 else 0, 1
    )

    top_clients = (
        Billing.objects
        .exclude(status=Billing.Status.CANCELADO)
        .values(cliente=F('client__name'))
        .annotate(total=Sum('total_amount'))
        .order_by('-total')[:10]
    )
    top_clients_labels = json.dumps([c['cliente'] or 'Sem nome' for c in top_clients])
    top_clients_values = json.dumps([float(c['total']) for c in top_clients])

    os_count = ServiceOrder.objects.filter(
        status__in=[ServiceOrder.Status.FINALIZADO, ServiceOrder.Status.CONCLUIDA],
        finished_at__gte=start_of_month,
        finished_at__lt=end_of_month,
    ).count()

    context = {
        'months': range(1, 13),
        'years': range(now.year - 2, now.year + 1),
        'selected_month': month,
        'selected_year': year,
        'monthly_revenue_labels_json': json.dumps(monthly_revenue_labels),
        'monthly_revenue_json': json.dumps(monthly_revenue_values),
        'monthly_expense_json': json.dumps(monthly_expense_values),
        'dre_receita': dre_receita,
        'dre_despesas': dre_despesas,
        'dre_resultado': dre_resultado,
        'avg_ticket': avg_ticket,
        'overdue_installments': overdue_installments,
        'inadimplencia_rate': inadimplencia_rate,
        'top_clients_labels_json': top_clients_labels,
        'top_clients_values_json': top_clients_values,
        'os_count': os_count,
    }

    return render(request, 'services/finance/dashboard.html', context)


@login_required
@user_passes_test(is_manager)
def finance_commissions(request):
    now = timezone.now()
    month = int(request.GET.get('month', now.month))
    year = int(request.GET.get('year', now.year))
    professional_id = request.GET.get('professional')

    tz = timezone.get_current_timezone()
    start_of_month = safe_make_aware(datetime(year, month, 1), tz)
    if month == 12:
        end_of_month = safe_make_aware(datetime(year + 1, 1, 1), tz)
    else:
        end_of_month = safe_make_aware(datetime(year, month + 1, 1), tz)

    finance_settings, _ = FinanceSettings.objects.get_or_create(pk=1)
    commission_enabled = finance_settings.enable_commission

    billable_statuses = [
        ServiceOrderTask.TaskStatus.CONCLUIDO,
        ServiceOrderTask.TaskStatus.PARCIALMENTE_EXECUTADO,
    ]
    allocations = ServiceOrderTeam.objects.filter(
        task__task_type__in=[
            ServiceOrderTask.TaskType.EXECUCAO,
            ServiceOrderTask.TaskType.GARANTIA,
            ServiceOrderTask.TaskType.RETORNO,
        ],
        task__status__in=billable_statuses,
        task__finished_at__gte=start_of_month,
        task__finished_at__lt=end_of_month
    ).select_related('task__service_order', 'professional', 'role').order_by('professional__name', 'task__finished_at')

    if professional_id:
        allocations = allocations.filter(professional_id=professional_id)

    grouped_data = {}
    total_commission_global = Decimal('0')
    total_services_value_global = Decimal('0')
    total_base_salary_global = Decimal('0')
    professionals_seen = set()

    for alloc in allocations:
        p_id = str(alloc.professional.id)
        if p_id not in grouped_data:
            grouped_data[p_id] = {
                'professional_name': alloc.professional.name,
                'base_salary': alloc.professional.base_salary or Decimal('0'),
                'items': [],
                'total_commission': Decimal('0'),
                'total_services_value': Decimal('0'),
            }

        task_value = alloc.task.billing_value or Decimal('0')
        comm_rate = alloc.role.commission_rate if alloc.role else Decimal('0')
        commission_value = (task_value * (comm_rate / 100))

        item = {
            'date': alloc.task.finished_at,
            'order_id': alloc.task.service_order.id,
            'os_number': alloc.task.service_order.number,
            'client_name': alloc.task.service_order.client_property.client.name,
            'address': alloc.task.service_order.client_property.address,
            'role': alloc.role.name if alloc.role else '---',
            'task_value': task_value,
            'comm_rate': comm_rate,
            'commission_value': commission_value,
        }

        grouped_data[p_id]['items'].append(item)
        grouped_data[p_id]['total_commission'] += commission_value
        grouped_data[p_id]['total_services_value'] += task_value

        total_commission_global += commission_value
        total_services_value_global += task_value

        if alloc.professional.id not in professionals_seen:
            professionals_seen.add(alloc.professional.id)
            total_base_salary_global += alloc.professional.base_salary or Decimal('0')

    report_items = []
    for p_id, data in grouped_data.items():
        for item in data['items']:
            item_with_name = item.copy()
            item_with_name['professional'] = data['professional_name']
            report_items.append(item_with_name)

    if request.GET.get('export') == 'xlsx':
        return export_finance_xlsx(grouped_data, month, year)
    elif request.GET.get('export') == 'pdf':
        return export_finance_pdf(grouped_data, month, year)

    context = {
        'report_items': report_items,
        'grouped_data': grouped_data,
        'commission_enabled': commission_enabled,
        'total_services_count': len(report_items),
        'total_services_value': total_services_value_global,
        'total_commission': total_commission_global,
        'total_base_salary': total_base_salary_global,
        'total_with_salary': total_commission_global + total_base_salary_global,
        'months': range(1, 13),
        'years': range(now.year - 2, now.year + 1),
        'selected_month': month,
        'selected_year': year,
        'selected_professional': professional_id,
        'professionals': Professional.objects.filter(is_active=True),
    }

    return render(request, 'services/finance/commissions.html', context)


def export_finance_xlsx(grouped_data, month, year):
    wb = Workbook()
    ws = wb.active
    ws.title = "Relatório Financeiro"

    # Styles
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    group_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    center_align = Alignment(horizontal="center")
    border = Border(left=Side(style='thin'), right=Side(style='thin'), top=Side(style='thin'), bottom=Side(style='thin'))

    # Column widths
    ws.column_dimensions['A'].width = 12
    ws.column_dimensions['B'].width = 8
    ws.column_dimensions['C'].width = 30
    ws.column_dimensions['D'].width = 40
    ws.column_dimensions['E'].width = 15
    ws.column_dimensions['F'].width = 15
    ws.column_dimensions['G'].width = 12
    ws.column_dimensions['H'].width = 15

    for p_id, data in grouped_data.items():
        # Professional Header
        ws.append([f"Colaborador: {data['professional_name']}"])
        ws.merge_cells(start_row=ws.max_row, start_column=1, end_row=ws.max_row, end_column=8)
        ws.cell(row=ws.max_row, column=1).font = Font(bold=True, size=12)
        ws.cell(row=ws.max_row, column=1).fill = group_fill

        # Table Headers
        headers = ['Data', 'OS', 'Cliente', 'Endereço', 'Função', 'Vlr. OS (Est.)', 'Comissão (%)', 'Vlr. Comissão']
        ws.append(headers)
        header_row = ws.max_row
        for cell in ws[header_row]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = center_align
            cell.border = border

        # Data Rows
        for item in data['items']:
            ws.append([
                item['date'].strftime('%d/%m/%Y'),
                item['os_number'],
                item['client_name'],
                item['address'],
                item['role'],
                float(item['task_value']),
                float(item['comm_rate']),
                float(item['commission_value'])
            ])
            curr_row = ws.max_row
            ws.cell(row=curr_row, column=6).number_format = '"R$ "#,##0.00'
            ws.cell(row=curr_row, column=8).number_format = '"R$ "#,##0.00'
            ws.cell(row=curr_row, column=7).number_format = '0.0"%"'

        # Subtotals
        ws.append(['', '', '', '', '', 'Total Comissão:', '', float(data['total_commission'])])
        ws.cell(row=ws.max_row, column=6).font = Font(bold=True)
        ws.cell(row=ws.max_row, column=8).font = Font(bold=True)
        ws.cell(row=ws.max_row, column=8).number_format = '"R$ "#,##0.00'
        
        ws.append(['', '', '', '', '', 'Salário Base:', '', float(data['base_salary'])])
        ws.cell(row=ws.max_row, column=6).font = Font(bold=True)
        ws.cell(row=ws.max_row, column=8).number_format = '"R$ "#,##0.00'
        
        ws.append(['', '', '', '', '', 'TOTAL GERAL:', '', float(data['total_commission'] + data['base_salary'])])
        last_row = ws.max_row
        ws.cell(row=last_row, column=6).font = Font(bold=True)
        ws.cell(row=last_row, column=8).font = Font(bold=True, color="FF0000")
        ws.cell(row=last_row, column=8).number_format = '"R$ "#,##0.00'
        
        ws.append([]) # Spacer
        ws.append([]) # Spacer

    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="servicos_por_colaborador_{month}_{year}.xlsx"'
    wb.save(response)
    return response

def export_finance_pdf(grouped_data, month, year):
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=20, leftMargin=20, topMargin=30, bottomMargin=30)
    elements = []
    styles = getSampleStyleSheet()
    
    for p_id, data in grouped_data.items():
        # Header for each professional
        elements.append(Paragraph("Serviços por colaborador", styles['Title']))
        now = timezone.now().astimezone(timezone.get_current_timezone())
        timestamp = now.strftime('%d/%m/%Y %H:%M:%S')
        elements.append(Paragraph(f"Colaborador: <b>{data['professional_name']}</b> | Período: {month:02d}/{year} | Gerado em: {timestamp}", styles['Normal']))
        elements.append(Spacer(1, 20))
        
        # Table
        table_data = [['Data', 'OS', 'Cliente', 'Endereço', 'Função', 'Vlr. Est. OS', 'Comis %', 'Vlr. Comis.']]
        for item in data['items']:
            table_data.append([
                item['date'].strftime('%d/%m/%Y'),
                str(item['os_number']),
                Paragraph(item['client_name'], styles['Normal']),
                Paragraph(item['address'], styles['Normal']),
                item['role'],
                format_money_br(item['task_value'], include_symbol=True),
                f"{item['comm_rate']}%",
                format_money_br(item['commission_value'], include_symbol=True)
            ])
        
        table = Table(table_data, repeatRows=1, colWidths=[60, 40, 140, 180, 100, 80, 60, 80])
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1e293b')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
            ('TOPPADDING', (0, 0), (-1, 0), 8),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
        ]))
        elements.append(table)
        elements.append(Spacer(1, 15))
        
        # Professional Totals
        summary_data = [
            ['Total Comissão', format_money_br(data['total_commission'], include_symbol=True)],
            ['Salário Base', format_money_br(data['base_salary'], include_symbol=True)],
            ['TOTAL GERAL', format_money_br(data['total_commission'] + data['base_salary'], include_symbol=True)]
        ]
        summary_table = Table(summary_data, colWidths=[150, 100])
        summary_table.setStyle(TableStyle([
            ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
            ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
            ('BACKGROUND', (0, 0), (0, -1), colors.whitesmoke),
            ('FONTSIZE', (0, 0), (-1, -1), 10),
            ('TEXTCOLOR', (1, 2), (1, 2), colors.red),
        ]))
        elements.append(summary_table)
        
        # Signature
        elements.append(Spacer(1, 40))
        sig_data = [
            ['__________________________________________', '__________________________________________'],
            [f'Assinatura: {data["professional_name"]}', 'Data']
        ]
        sig_table = Table(sig_data, colWidths=[300, 300])
        sig_table.setStyle(TableStyle([('ALIGN', (0, 0), (-1, -1), 'CENTER'), ('FONTSIZE', (0, 1), (-1, 1), 8)]))
        elements.append(sig_table)
        
        # Page break for next professional
        from reportlab.platypus import PageBreak
        elements.append(PageBreak())
    
    doc.build(elements)
    pdf = buffer.getvalue()
    buffer.close()
    
    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="servicos_por_colaborador_{month}_{year}.pdf"'
    response.write(pdf)
    return response

@login_required
def finance_professional_payments(request):
    """
    Lista pagamentos recebidos por técnicos.
    Se for gerente, vê todos (com filtro).
    Se for técnico, vê apenas os seus.
    """
    professional_id = request.GET.get('professional')
    status_filter = request.GET.get('status', 'PENDENTE')
    
    payments = ServicePayment.objects.select_related(
        'order', 'order__client_property__client', 'received_by'
    ).order_by('-paid_at')
    
    # Filtro de status
    if status_filter in ['PENDENTE', 'CONFIRMED']:
        payments = payments.filter(status=status_filter)
    
    # Filtro de permissão/profissional
    if not is_manager(request.user):
        try:
            professional = request.user.professional_profile
            payments = payments.filter(received_by=professional)
            professionals = [professional]
            selected_professional = str(professional.id)
        except Professional.DoesNotExist:
            payments = ServicePayment.objects.none()
            professionals = []
            selected_professional = None
    else:
        professionals = Professional.objects.filter(is_active=True)
        if professional_id:
            payments = payments.filter(received_by_id=professional_id)
            selected_professional = professional_id
        else:
            selected_professional = None
        
    paginator = Paginator(payments, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'payments': page_obj,  # Antigamente era 'payments': payments
        'page_obj': page_obj,
        'professionals': professionals,
        'selected_professional': selected_professional,
        'status_filter': status_filter,
        'title': 'Gestão de Recebimentos',
        'is_manager': is_manager(request.user),
        'layout_base': 'base.html' if is_manager(request.user) else 'base_equipe.html'
    }
    return render(request, 'services/finance/professional_payments.html', context)

@login_required
@user_passes_test(is_manager)
def finance_confirm_payment(request, payment_id):
    """Dá baixa em um pagamento individual."""
    payment = get_object_or_404(ServicePayment, id=payment_id)
    
    if request.method == 'POST':
        payment.status = 'CONFIRMED'
        payment.confirmed_at = timezone.now()
        payment.confirmed_by = request.user
        payment.save()
        messages.success(request, f'Pagamento de {format_money_br(payment.amount, include_symbol=True)} (OS #{payment.order.number}) baixado com sucesso.')
        
    return redirect('finance_professional_payments')

@login_required
@user_passes_test(is_manager)
def finance_bulk_confirm_payments(request):
    """Dá baixa em múltiplos pagamentos selecionados."""
    if request.method == 'POST':
        payment_ids = request.POST.getlist('payment_ids')
        if payment_ids:
            # We iterate to ensure order.update_status() is called via save() or explicitly
            payments = ServicePayment.objects.filter(id__in=payment_ids, status='PENDENTE')
            count = 0
            for p in payments:
                p.status = 'CONFIRMED'
                p.confirmed_at = timezone.now()
                p.confirmed_by = request.user
                p.save()
                count += 1
                
            messages.success(request, f'{count} pagamentos foram baixados com sucesso.')
        else:
            messages.warning(request, 'Nenhum pagamento selecionado.')
            
    return redirect('finance_professional_payments')


# --- MÓDULO DE VENDAS (PDV) ---

@login_required
@user_passes_test(is_manager)
def sale_receipt(request, number):
    sale = get_object_or_404(
        Sale.objects.select_related('client', 'user').prefetch_related('items__product', 'items__variant', 'payments__metodo_pagamento'),
        number=number,
    )
    if not sale.can_print_receipt:
        from django.http import HttpResponseForbidden
        return HttpResponseForbidden('O cupom está disponível apenas para vendas concluídas, sem recebimento integrado pendente.')
    from fiscal.models import NFeConfig
    return render(request, 'services/pos/receipt.html', {
        'sale': sale, 'nfe_config': NFeConfig.load(), 'receipt_back_route': 'sale_list',
    })


@login_required
@user_passes_test(is_manager)
def sale_list(request):
    from fiscal.models import NFeDocument
    sales = Sale.objects.all().select_related('client', 'user').annotate(
        fiscal_pending=Exists(NFeDocument.objects.filter(sale_id=OuterRef('pk'), status=NFeDocument.Status.AUTORIZADO)),
    ).order_by('-created_at')

    q = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    seller_id = request.GET.get('seller', '').strip()

    if q:
        sales = sales.filter(
            Q(number__icontains=q) |
            Q(client__name__icontains=q) |
            Q(user__username__icontains=q) |
            Q(user__first_name__icontains=q) |
            Q(external_po_number__icontains=q)
        )

    if status_filter:
        sales = sales.filter(status=status_filter)

    if date_from:
        try:
            sales = sales.filter(created_at__date__gte=datetime.strptime(date_from, '%Y-%m-%d').date())
        except ValueError:
            pass

    if date_to:
        try:
            sales = sales.filter(created_at__date__lte=datetime.strptime(date_to, '%Y-%m-%d').date())
        except ValueError:
            pass

    if seller_id:
        sales = sales.filter(user_id=seller_id)

    finalized_statuses = [Sale.Status.FINALIZADA, Sale.Status.ATENDIDO, Sale.Status.RECEBIDO]
    kpi_qs = sales.filter(status__in=finalized_statuses)
    total_vendido = kpi_qs.aggregate(total=Sum('total_amount'))['total'] or Decimal('0.00')
    count_vendas = kpi_qs.count()
    ticket_medio = (total_vendido / count_vendas) if count_vendas > 0 else Decimal('0.00')
    count_rascunhos = sales.filter(status=Sale.Status.RASCUNHO).count()

    sellers = User.objects.filter(id__in=Sale.objects.values_list('user_id', flat=True)).distinct()

    paginator = Paginator(sales, 20)
    sales_page = paginator.get_page(request.GET.get('page'))

    context = {
        'sales': sales_page,
        'title': 'Histórico de Vendas',
        'total_vendido': total_vendido,
        'count_vendas': count_vendas,
        'ticket_medio': ticket_medio,
        'count_rascunhos': count_rascunhos,
        'sellers': sellers,
        'all_statuses': Sale.Status.choices,
        'q': q,
        'status_filter': status_filter,
        'date_from': date_from,
        'date_to': date_to,
        'seller_id': seller_id,
    }
    return render(request, 'services/sale_list.html', context)

def _warn_customer_fee_not_charged(request, sale):
    """A tela mostra a taxa, mas ela só é somada quando a cobrança é gerada."""
    from .utils.finance import resolve_customer_fees
    data = getattr(sale, '_pending_installments_data', None)
    if not data or sale.payment_surcharge or getattr(sale, '_waive_customer_fee', False):
        return
    if any(fee for _, fee in resolve_customer_fees(data, sale._pending_charge_config)):
        messages.warning(
            request,
            'A taxa do método de pagamento ainda não foi somada: a cobrança desta venda '
            'só é gerada no status definido nas configurações de venda.',
        )


@login_required
@user_passes_test(is_manager)
def sale_create(request):
    sale_settings = SaleSettings.get()
    displayed_preview = _posted_sale_number_preview(request) if request.method == 'POST' else None
    preview_number = displayed_preview if displayed_preview is not None else _next_sale_number()
    if request.method == 'POST':
        form = SaleForm(request.POST)
        formset = SaleItemFormSet(request.POST)
        
        if form.is_valid() and formset.is_valid():
            try:
                with transaction.atomic():
                    target_status = _sale_target_status(request, form)
                    is_draft = target_status == Sale.Status.RASCUNHO

                    sale = form.save(commit=False)
                    sale.user = request.user
                    # A primeira gravação existe apenas para obter a PK usada pelo
                    # formset. Mantê-la como rascunho evita estoque/cobrança antes
                    # de itens, total e parcelas estarem prontos.
                    sale.status = Sale.Status.RASCUNHO
                    sale.stock_reduced = False
                    _save_new_sale_with_preview(sale, preview_number)

                    formset.instance = sale
                    items = formset.save()

                    total = Decimal('0.00')
                    for item in items:
                        total += item.subtotal
                        if not is_draft:
                            target = item.variant if item.variant else item.product
                            target.reduce_stock(
                                item.quantity,
                                user=request.user,
                                reason=StockMovement.Reason.VENDA_DIRETA,
                                notes=f"Venda Direta: #{sale.number}"
                            )

                    # A taxa do método entra ao gerar a cobrança (create_billing_for_sale).
                    sale.payment_surcharge = Decimal('0.00')
                    sale.total_amount = total - sale.discount + sale.surcharge
                    sale.status = target_status
                    sale.stock_reduced = not is_draft

                    if not is_draft:
                        from .utils.finance import parse_installments_from_post, resolve_charge_config_from_post
                        installments_data = parse_installments_from_post(request)
                        if installments_data:
                            # Anexa antes do save final: o signal handle_sale_creation lê
                            # esses atributos para criar o billing já com as parcelas certas,
                            # evitando criar-e-recriar o billing na mesma transação.
                            sale._pending_installments_data = installments_data
                            sale._pending_charge_config = resolve_charge_config_from_post(request)
                        sale._waive_customer_fee = request.POST.get('waive_customer_fee') == '1'

                    sale.save()
                    _warn_customer_fee_not_charged(request, sale)

                    messages.success(
                        request,
                        f"Venda #{sale.number} salva como {sale.get_status_display()}!",
                    )
                    if displayed_preview is not None and sale.number != displayed_preview:
                        messages.warning(
                            request,
                            f'O número previsto #{displayed_preview} já foi usado. '
                            f'Esta venda foi salva com o número #{sale.number}.'
                        )
                    if is_draft:
                        return redirect('sale_detail', number=sale.number)
                    if request.POST.get('save_and_new') == '1':
                        return redirect('sale_create')
                    return redirect('sale_list')
            except Exception as e:
                import traceback
                print(traceback.format_exc())
                messages.error(request, f"Erro ao processar venda: {str(e)}")
        else:
            import logging
            _log = logging.getLogger(__name__)
            _log.warning("sale_create validation failed — form.errors=%s formset.errors=%s formset.non_form_errors=%s",
                         form.errors.as_json(), [f.errors.as_json() for f in formset], formset.non_form_errors())
            messages.error(request, "Por favor, corrija os erros no formulário.")
    else:
        form = SaleForm(initial={
            'sale_type': sale_settings.default_sale_type,
            'status': sale_settings.default_sale_status,
        })
        formset = SaleItemFormSet(queryset=SaleItem.objects.none())
    
    from integracoes.models import SystemConfig as _SC
    due_days = _SC.load().billing_default_due_days or 1
    default_charge_config = sale_settings.default_charge_config
    if request.method == 'POST':
        selected_charge_config_id = request.POST.get('charge_config_id', '')
    elif default_charge_config and default_charge_config.is_active:
        selected_charge_config_id = str(default_charge_config.pk)
    else:
        selected_charge_config_id = ''

    context = {
        'form': form,
        'formset': formset,
        'title': 'Nova Venda (PDV)',
        'products': attach_available_stock(Product.objects.filter(is_active=True)),
        'clients': Client.objects.all().order_by('name'),
        'repeated_item_behavior': sale_settings.repeated_item_behavior,
        'selected_charge_config_id': selected_charge_config_id,
        'preview_number': preview_number,
        'preview_number_token': signing.dumps(
            {'number': preview_number, 'user_id': request.user.pk},
            salt=SALE_NUMBER_PREVIEW_SALT,
        ),
    }
    context.update(_charge_config_panel_context(PaymentMethod.objects.filter(ativo=True), due_days))
    return render(request, 'services/sale_form.html', context)

@login_required
@user_passes_test(is_manager)
def sale_detail(request, number):
    sale = get_object_or_404(Sale, number=number)
    can_edit = sale.can_be_edited()
    
    if request.method == 'POST':
        if not can_edit:
            messages.error(request, "Esta venda não pode ser editada pois já foi finalizada ou possui parcelas no Contas a Receber.")
            return redirect('sale_detail', number=sale.number)
            
        form = SaleForm(request.POST, instance=sale)
        formset = SaleItemFormSet(request.POST, instance=sale)
        
        if form.is_valid() and formset.is_valid():
            try:
                with transaction.atomic():
                    target_status = _sale_target_status(request, form)
                    is_draft = target_status == Sale.Status.RASCUNHO

                    if sale.stock_reduced:
                        for item in sale.items.all():
                            target = item.variant if item.variant else item.product
                            target.increase_stock(
                                item.quantity,
                                user=request.user,
                                reason=StockMovement.Reason.DEVOLUCAO,
                                notes=f"Estorno para Reedição da Venda: #{sale.number}",
                                # Simétrico ao reduce_stock logo abaixo, que consome
                                # os componentes de produtos compostos.
                                explode_composition=True,
                            )

                    sale = form.save(commit=False)

                    formset.instance = sale
                    items = formset.save()

                    total = Decimal('0.00')
                    for item in sale.items.all():
                        total += item.subtotal
                        if not is_draft:
                            target = item.variant if item.variant else item.product
                            target.reduce_stock(
                                item.quantity,
                                user=request.user,
                                reason=StockMovement.Reason.VENDA_DIRETA,
                                notes=f"Venda Direta (Editada): #{sale.number}"
                            )

                    # A taxa do método entra ao gerar a cobrança (create_billing_for_sale).
                    sale.payment_surcharge = Decimal('0.00')
                    sale.total_amount = total - sale.discount + sale.surcharge
                    sale.status = target_status
                    sale.stock_reduced = not is_draft

                    if not is_draft:
                        from .utils.finance import parse_installments_from_post, resolve_charge_config_from_post
                        installments_data = parse_installments_from_post(request)
                        if installments_data:
                            # Anexa antes do save final: o signal handle_sale_creation lê
                            # esses atributos para criar o billing já com as parcelas certas,
                            # evitando criar-e-recriar o billing na mesma transação.
                            sale._pending_installments_data = installments_data
                            sale._pending_charge_config = resolve_charge_config_from_post(request)
                        sale._waive_customer_fee = request.POST.get('waive_customer_fee') == '1'

                    sale.save()
                    _warn_customer_fee_not_charged(request, sale)

                    messages.success(request, f"Venda #{sale.number} atualizada com sucesso!")
                    return redirect('sale_list')
            except Exception as e:
                import traceback
                print(traceback.format_exc())
                messages.error(request, f"Erro ao atualizar venda: {str(e)}")
        else:
            import logging
            _log = logging.getLogger(__name__)
            _log.warning("sale_detail validation failed — form.errors=%s formset.errors=%s formset.non_form_errors=%s",
                         form.errors.as_json(), [f.errors.as_json() for f in formset], formset.non_form_errors())
            messages.error(request, "Por favor, corrija os erros no formulário.")
    else:
        form = SaleForm(instance=sale)
        formset = SaleItemFormSet(instance=sale)
    
    # Se já tiver billing, carregar as parcelas para o template
    initial_installments = []
    if hasattr(sale, 'billing'):
        for inst in sale.billing.installments.all():
            initial_installments.append({
                'due_date': inst.due_date.isoformat(),
                'amount': inst.base_amount,
                'fee': inst.customer_surcharge,
                'method_id': inst.payment_method_id
            })

    from integracoes.models import SystemConfig as _SC
    due_days = _SC.load().billing_default_due_days or 1

    from fiscal.models import NFeConfig
    nfe_config = NFeConfig.load()
    sale_settings = SaleSettings.get()

    context = {
        'sale': sale,
        'form': form,
        'formset': formset,
        'can_edit': can_edit,
        # Com o estoque já baixado, o saldo não inclui mais os itens desta venda.
        'skip_stock_warning': not can_edit or sale.stock_reduced,
        'is_detail': True,
        'sale_has_receipts': has_receipts(sale),
        'refunds': sale.refunds.prefetch_related('payments').order_by('-created_at'),
        'fiscal_pending': sale.status == Sale.Status.CANCELADO and sale.fiscal_documents.filter(status='AUTORIZADO').exists(),
        'title': f'Venda #{sale.number}',
        'products': attach_available_stock(Product.objects.filter(is_active=True)),
        'clients': Client.objects.all().order_by('name'),
        'repeated_item_behavior': sale_settings.repeated_item_behavior,
        'selected_charge_config_id': (
            request.POST.get('charge_config_id', '') if request.method == 'POST'
            else str(sale.billing.charge_config_id or '') if hasattr(sale, 'billing') else ''
        ),
        'initial_installments': initial_installments,
        'returns': sale.returns.all().prefetch_related('items__sale_item__product') if hasattr(sale, 'returns') else [],
        'nfe_config': nfe_config,
        'documents': sale.fiscal_documents.all().order_by('-created_at'),
    }
    context.update(_charge_config_panel_context(PaymentMethod.objects.filter(ativo=True), due_days))
    return render(request, 'services/sale_form.html', context)

@login_required
@user_passes_test(is_manager)
@require_POST
def sale_cancel(request, number):
    sale = get_object_or_404(Sale, number=number)
    try:
        result = cancel_sale(sale.pk, request.user)
        (messages.success if result.success else messages.error)(request, result.message)
    except Exception:
        logger.exception('Erro ao cancelar venda %s', sale.pk)
        messages.error(request, 'Não foi possível concluir o cancelamento. Tente novamente para reconciliar as cobranças.')
    return redirect('sale_detail', number=sale.number)

@login_required
@user_passes_test(is_manager)
def sale_duplicate(request, number):
    original = get_object_or_404(Sale, number=number)
    with transaction.atomic():
        new_sale = Sale.objects.create(
            client=original.client,
            user=request.user,
            status=Sale.Status.RASCUNHO,
            sale_type=original.sale_type,
            discount=original.discount,
            surcharge=original.surcharge,
            indicador_presenca=original.indicador_presenca,
            modalidade_frete=original.modalidade_frete,
            forma_pagamento_sefaz=original.forma_pagamento_sefaz,
            notes_internal=original.notes_internal,
            notes_customer=original.notes_customer,
            payment_method=original.payment_method,
            commission_rate=original.commission_rate,
            external_po_number=original.external_po_number,
            delivery_name=original.delivery_name,
            delivery_cep=original.delivery_cep,
            delivery_address=original.delivery_address,
            delivery_number=original.delivery_number,
            delivery_complement=original.delivery_complement,
            delivery_neighborhood=original.delivery_neighborhood,
            delivery_city=original.delivery_city,
            delivery_state=original.delivery_state,
            stock_reduced=False,
        )
        for item in original.items.all():
            SaleItem.objects.create(
                sale=new_sale,
                product=item.product,
                variant=item.variant,
                quantity=item.quantity,
                unit_price=item.unit_price,
                discount=item.discount,
            )
        total = sum(i.subtotal for i in new_sale.items.all())
        new_sale.total_amount = total - new_sale.discount + new_sale.surcharge
        new_sale.save()

    messages.success(request, f"Venda #{original.number} duplicada como Rascunho #{new_sale.number}!")
    return redirect('sale_detail', number=new_sale.number)


@login_required
def sale_pdf(request, number):
    sale = get_object_or_404(Sale, number=number)
    from .utils.pdf_generator import SalePDFGenerator
    generator = SalePDFGenerator(sale)
    pdf_content = generator.generate()

    response = HttpResponse(pdf_content, content_type='application/pdf')
    filename = f"Venda_{sale.number}.pdf"
    response['Content-Disposition'] = f'inline; filename="{filename}"'
    return response


@login_required
@user_passes_test(is_manager)
def api_product_stock(request, product_id):
    try:
        product = Product.objects.get(pk=product_id, is_active=True)
        attach_available_stock([product])
        variants = []
        if product.format == Product.Format.COM_VARIACOES:
            variants = list(product.variants.filter(is_active=True).values('id', 'name', 'current_stock', 'min_stock', 'additional_price'))
        return JsonResponse({
            'stock': float(product.available_stock),
            'min_stock': float(product.min_stock),
            'cost': float(product.preco_custo),
            'price': float(product.default_unit_price),
            'has_variants': product.format == Product.Format.COM_VARIACOES,
            'variants': variants,
        })
    except Product.DoesNotExist:
        return JsonResponse({'error': 'Produto não encontrado'}, status=404)


@login_required
@user_passes_test(is_manager)
def sale_export_csv(request):
    sales = Sale.objects.all().select_related('client', 'user').order_by('-created_at')

    q = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    seller_id = request.GET.get('seller', '').strip()

    if q:
        sales = sales.filter(Q(number__icontains=q) | Q(client__name__icontains=q) | Q(user__username__icontains=q))
    if status_filter:
        sales = sales.filter(status=status_filter)
    if date_from:
        try:
            sales = sales.filter(created_at__date__gte=datetime.strptime(date_from, '%Y-%m-%d').date())
        except ValueError:
            pass
    if date_to:
        try:
            sales = sales.filter(created_at__date__lte=datetime.strptime(date_to, '%Y-%m-%d').date())
        except ValueError:
            pass
    if seller_id:
        sales = sales.filter(user_id=seller_id)

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    response['Content-Disposition'] = 'attachment; filename="vendas.csv"'
    writer = csv.writer(response, delimiter=';')
    writer.writerow(['N°', 'Data', 'Cliente', 'Vendedor', 'Total', 'Desconto', 'Acréscimo', 'Taxa do Pagamento', 'Status', 'PO Cliente', 'Prazo Entrega', 'Comissão %'])
    for sale in sales:
        writer.writerow([
            sale.number,
            sale.created_at.strftime('%d/%m/%Y %H:%M'),
            sale.client.display_name if sale.client else 'Consumidor Final',
            sale.user.get_full_name() or sale.user.username,
            format_money_br(sale.total_amount),
            format_money_br(sale.discount),
            format_money_br(sale.surcharge),
            format_money_br(sale.payment_surcharge),
            sale.get_status_display(),
            sale.external_po_number or '',
            sale.delivery_date.strftime('%d/%m/%Y') if sale.delivery_date else '',
            str(sale.commission_rate).replace('.', ','),
        ])
    return response


@login_required
@user_passes_test(is_manager)
def sale_return_create(request, number):
    sale = get_object_or_404(Sale, number=number)
    items_total = sale.items.aggregate(total=Sum('subtotal'))['total'] or Decimal('0.00')
    return_factor = sale.total_amount / items_total if items_total > 0 else Decimal('1')

    if sale.status == Sale.Status.CANCELADO:
        messages.error(request, "Não é possível criar devolução para venda cancelada.")
        return redirect('sale_detail', number=number)

    if request.method == 'POST':
        reason = request.POST.get('reason', '').strip()
        if not reason:
            messages.error(request, "Informe o motivo da devolução.")
            return redirect('sale_return_create', number=number)

        item_ids = request.POST.getlist('item_id[]')
        quantities = request.POST.getlist('quantity[]')
        restocks = request.POST.getlist('restock[]')

        items_to_return = []
        total_refund = Decimal('0.00')

        for item_id, qty_str in zip(item_ids, quantities):
            try:
                qty = Decimal(str(qty_str).replace(',', '.').strip())
                if not qty.is_finite() or qty.as_tuple().exponent < -2 or qty <= 0:
                    continue
                sale_item = sale.items.get(pk=item_id)
                already_returned = SaleReturnItem.objects.filter(
                    sale_item=sale_item,
                    sale_return__status__in=[SaleReturn.Status.PENDENTE, SaleReturn.Status.APROVADA],
                ).aggregate(total=Sum('quantity'))['total'] or Decimal('0')
                available_to_return = sale_item.quantity - already_returned
                if qty > available_to_return:
                    messages.error(request, f"Quantidade de devolução para {sale_item.product.name} excede o saldo disponível ({available_to_return}).")
                    return redirect('sale_return_create', number=number)
                refund = (sale_item.subtotal / sale_item.quantity * qty * return_factor).quantize(Decimal('0.01'))
                items_to_return.append((sale_item, qty, refund, str(item_id) in restocks))
                total_refund += refund
            except (ValueError, InvalidOperation, SaleItem.DoesNotExist):
                continue

        if not items_to_return:
            messages.error(request, "Selecione ao menos um item para devolver.")
            return redirect('sale_return_create', number=number)

        with transaction.atomic():
            sale_return = SaleReturn.objects.create(
                sale=sale,
                user=request.user,
                reason=reason,
                total_refund=total_refund,
                status=SaleReturn.Status.PENDENTE,
            )
            for sale_item, qty, refund, do_restock in items_to_return:
                SaleReturnItem.objects.create(
                    sale_return=sale_return,
                    sale_item=sale_item,
                    quantity=qty,
                    refund_amount=refund,
                    restock=do_restock,
                )

        messages.success(request, "Devolução registrada com sucesso! Aguardando aprovação.")
        return redirect('sale_detail', number=number)

    context = {
        'sale': sale,
        'return_factor': return_factor,
        'title': f'Devolução — Venda #{sale.number}',
    }
    return render(request, 'services/sale_return_form.html', context)


@login_required
@user_passes_test(is_manager)
def sale_return_approve(request, return_id):
    sale_return = get_object_or_404(SaleReturn, pk=return_id)

    if sale_return.status != SaleReturn.Status.PENDENTE:
        messages.warning(request, "Esta devolução já foi processada.")
        return redirect('sale_detail', number=sale_return.sale.number)

    if request.method == 'POST':
        from .sale_refunds import approve_return
        try:
            approve_return(sale_return.pk, request.user)
            messages.success(request, f"Devolução #{sale_return.pk} aprovada; saldo e estorno atualizados. Cobranças abertas do gateway foram canceladas e podem ser geradas novamente para o saldo restante.")
        except Exception as exc:
            logger.exception('Falha ao aprovar devolução %s', sale_return.pk)
            messages.error(request, f'Não foi possível aprovar a devolução: {exc}')

    return redirect('sale_detail', number=sale_return.sale.number)


@login_required
@user_passes_test(is_manager)
def sale_return_cancel(request, return_id):
    sale_return = get_object_or_404(SaleReturn, pk=return_id)

    if sale_return.status != SaleReturn.Status.PENDENTE:
        messages.warning(request, "Esta devolução já foi processada.")
        return redirect('sale_detail', number=sale_return.sale.number)

    if request.method == 'POST':
        sale_return.status = SaleReturn.Status.CANCELADA
        sale_return.save()
        messages.success(request, f"Devolução #{sale_return.pk} cancelada.")

    return redirect('sale_detail', number=sale_return.sale.number)


@login_required
@user_passes_test(is_manager)
def sale_refund_list(request):
    refunds = SaleRefund.objects.select_related('sale', 'sale__client', 'sale_return').prefetch_related('payments').order_by('-created_at')
    state = request.GET.get('status', '').upper()
    if state in ('PENDENTE', 'PARCIAL', 'REALIZADO', 'CONFERIR', 'ABATIDO'):
        refunds = [refund for refund in refunds if refund.status == state]
    return render(request, 'services/finance/sale_refund_list.html', {'refunds': refunds, 'status_filter': state, 'title': 'Estornos de vendas'})


@login_required
@user_passes_test(is_manager)
def sale_refund_detail(request, refund_id):
    refund = get_object_or_404(SaleRefund.objects.select_related('sale', 'sale__client', 'sale_return'), pk=refund_id)
    return render(request, 'services/finance/sale_refund_detail.html', {
        'refund': refund, 'payment_methods': SaleRefundPayment.Method.choices,
        'payments': refund.payments.select_related('created_by').order_by('paid_at', 'pk'),
        'attachments': refund.attachments.order_by('-uploaded_at'),
        'today': local_today(),
        'title': f'Estorno #{refund.pk}',
    })


def _parse_refund_money(raw):
    """Accept Brazilian display currency and plain decimal values from forms."""
    value = re.sub(r'\s+', '', raw or '').removeprefix('R$')
    if not re.fullmatch(r'\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:[,.]\d{1,2})?', value):
        raise ValueError('Valor inválido.')
    if ',' in value:
        value = value.replace('.', '').replace(',', '.')
    elif re.fullmatch(r'\d{1,3}(?:\.\d{3})+', value):
        value = value.replace('.', '')
    return Decimal(value)


@login_required
@user_passes_test(is_manager)
@require_POST
def sale_refund_review(request, refund_id):
    with transaction.atomic():
        refund = get_object_or_404(SaleRefund.objects.select_for_update().select_related('sale_return'), pk=refund_id)
        if not refund.review_required or not refund.sale_return_id:
            messages.error(request, 'Este estorno não precisa de conferência.')
            return redirect('sale_refund_detail', refund_id=refund_id)
        try:
            amount = _parse_refund_money(request.POST.get('due_amount', ''))
            if not amount.is_finite() or amount.as_tuple().exponent < -2 or amount < 0 or amount > refund.sale_return.total_refund:
                raise ValueError
        except (ValueError, ArithmeticError):
            messages.error(request, 'Informe um valor válido, entre zero e o valor da devolução.')
            return redirect('sale_refund_detail', refund_id=refund_id)
        refund.due_amount = amount
        refund.review_required = False
        refund.save(update_fields=['due_amount', 'review_required'])
    messages.success(request, 'Valor do estorno histórico conferido.')
    return redirect('sale_refund_detail', refund_id=refund_id)


@login_required
@user_passes_test(is_manager)
@require_POST
def sale_refund_pay(request, refund_id):
    from .sale_refunds import record_refund_payment
    try:
        amount = _parse_refund_money(request.POST.get('amount', ''))
        method = request.POST.get('method', '')
        raw_paid_at = request.POST.get('paid_at', '')
        if re.fullmatch(r'\d{2}/\d{2}/\d{4}', raw_paid_at):
            paid_at = datetime.strptime(raw_paid_at, '%d/%m/%Y').date()
        else:
            # Compatibilidade com formulários antigos que enviavam a data ISO.
            paid_at = date.fromisoformat(raw_paid_at)
        if (not amount.is_finite() or amount.as_tuple().exponent < -2
                or method not in SaleRefundPayment.Method.values or paid_at > local_today()):
            raise ValueError('Valor ou método inválido.')
        payment = record_refund_payment(
            refund_id, amount=amount, method=method, paid_at=paid_at,
            reference=request.POST.get('reference', '').strip()[:150],
            notes=request.POST.get('notes', '').strip(), user=request.user,
        )
        messages.success(request, f'Estorno de R$ {payment.amount:.2f} registrado.')
    except (ValueError, ArithmeticError):
        messages.error(request, 'Confira o valor, a data e o método do estorno.')
    return redirect('sale_refund_detail', refund_id=refund_id)


@login_required
@user_passes_test(is_manager)
@require_POST
def sale_refund_upload(request, refund_id):
    refund = get_object_or_404(SaleRefund, pk=refund_id)
    files = request.FILES.getlist('files')
    if not files or any(file.size > 20 * 1024 * 1024 for file in files):
        messages.error(request, 'Selecione arquivos de até 20 MB cada.')
        return redirect('sale_refund_detail', refund_id=refund_id)
    for file in files:
        SaleRefundAttachment.objects.create(refund=refund, file=file, original_name=Path(file.name).name[:255], uploaded_by=request.user)
    messages.success(request, f'{len(files)} arquivo(s) anexado(s).')
    return redirect('sale_refund_detail', refund_id=refund_id)


@login_required
@user_passes_test(is_manager)
def sale_refund_attachment(request, attachment_id):
    attachment = get_object_or_404(SaleRefundAttachment, pk=attachment_id)
    return FileResponse(attachment.file.open('rb'), as_attachment=True, filename=attachment.original_name)


@login_required
@user_passes_test(is_manager)
@require_POST
def sale_refund_attachment_delete(request, attachment_id):
    attachment = get_object_or_404(SaleRefundAttachment, pk=attachment_id)
    refund_id = attachment.refund_id
    attachment.file.delete(save=False)
    attachment.delete()
    messages.success(request, 'Arquivo excluído.')
    return redirect('sale_refund_detail', refund_id=refund_id)


@login_required
@user_passes_test(is_manager)
def sale_refund_declaration(request, refund_id):
    refund = get_object_or_404(SaleRefund.objects.select_related('sale', 'sale__client'), pk=refund_id)
    if refund.paid_amount <= 0:
        messages.error(request, 'Registre um pagamento do estorno antes de imprimir a declaração.')
        return redirect('sale_refund_detail', refund_id=refund_id)
    return render(request, 'services/finance/sale_refund_declaration.html', {
        'refund': refund, 'payments': refund.payments.order_by('paid_at', 'pk'),
        'title': f'Declaração de estorno #{refund.pk}',
    })


# --- CRIAÇÃO DE COBRANÇA COM PARCELAMENTO LIVRE ---

def _charge_config_panel_context(payment_methods, due_days):
    """Contexto compartilhado pelo partial _charge_billing_panel.html (usado por OS e Vendas)."""
    from pagamentos.models import BillingChargeConfig
    today = timezone.now().date()
    charge_configs = BillingChargeConfig.objects.filter(is_active=True).order_by('name')
    return {
        'payment_methods': payment_methods,
        'default_due_days': due_days,
        'today_iso': today.strftime('%Y-%m-%d'),
        'charge_configs': charge_configs,
    }


def _billing_create_context(order, task, payment_methods, due_days):
    suggested_value = task.billing_value_net if task else order.balance_due
    ctx = _charge_config_panel_context(payment_methods, due_days)
    ctx.update({
        'order': order,
        'task': task,
        'suggested_value': suggested_value,
        'title': f'Gerar Cobrança — OS #{order.number}',
        'active_menu': 'finance',
    })
    return ctx


def _billing_create_post(request, order, task):
    from .utils.finance import (
        parse_installments_from_post, resolve_charge_config_from_post,
        installment_charge_snapshot, resolve_apply_discount, resolve_customer_fees,
    )

    installments_data = parse_installments_from_post(request)

    if not installments_data:
        messages.error(request, 'Adicione pelo menos uma parcela.')
        return None

    from pagamentos.views import auto_create_charges_for_billing

    charge_config = resolve_charge_config_from_post(request)
    fees = resolve_customer_fees(
        installments_data, charge_config, waive=request.POST.get('waive_customer_fee') == '1',
    )
    total = sum(d['amount'] for d in installments_data) + sum(fee for _, fee in fees)

    billing = Billing.objects.create(
        client=order.client_property.client,
        service_order=order,
        task=task,
        charge_config=charge_config,
        total_amount=total,
        discount=Decimal('0'),
        status=Billing.Status.PENDENTE,
    )

    apply_discount = resolve_apply_discount(charge_config, installment_count=len(installments_data))
    for i, (d, (method, fee)) in enumerate(zip(installments_data, fees), 1):
        snapshot = installment_charge_snapshot(charge_config, d['due_date'], apply_discount)
        Installment.objects.create(
            billing=billing,
            installment_number=i,
            due_date=d['due_date'],
            amount=d['amount'] + fee,
            customer_surcharge=fee,
            payment_method=method,
            status=Installment.Status.PENDENTE,
            **snapshot,
        )

    if charge_config and charge_config.auto_send_to_gateway:
        try:
            auto_create_charges_for_billing(billing)
        except Exception:
            logger.exception('Erro ao disparar cobranças automáticas para billing %s', billing.number)

    parcelas = len(installments_data)
    messages.success(request, f'Cobrança #{billing.number} gerada com {parcelas} parcela{"s" if parcelas > 1 else ""}.')
    return billing


@login_required
@user_passes_test(is_manager)
def billing_create_for_os(request, order_id):
    from django.urls import reverse
    from django.http import HttpResponseRedirect
    order = get_object_or_404(ServiceOrder, pk=order_id)
    payment_methods = PaymentMethod.objects.filter(ativo=True).order_by('descricao')

    url = reverse('service_order_detail', kwargs={'order_id': order.id}) + '#financeiro'
    existing_billing = order.billings.filter(task__isnull=True).exclude(status=Billing.Status.CANCELADO).first()
    if existing_billing:
        messages.warning(request, f'Já existe a cobrança #{existing_billing.number} gerada para esta OS.')
        return HttpResponseRedirect(url)

    if request.method == 'POST':
        billing = _billing_create_post(request, order, task=None)
        if billing:
            return HttpResponseRedirect(url)

    from integracoes.models import SystemConfig as _SC
    cfg = _SC.load()
    due_days = cfg.billing_default_due_days or 1
    ctx = _billing_create_context(order, None, payment_methods, due_days)
    return render(request, 'services/finance/billing_create.html', ctx)


@login_required
@user_passes_test(is_manager)
def billing_create_for_task(request, task_id):
    from django.urls import reverse
    from django.http import HttpResponseRedirect
    task = get_object_or_404(ServiceOrderTask, pk=task_id)
    order = task.service_order
    payment_methods = PaymentMethod.objects.filter(ativo=True).order_by('descricao')

    url = reverse('service_order_detail', kwargs={'order_id': order.id}) + '#financeiro'
    existing_billing = task.billings.exclude(status=Billing.Status.CANCELADO).first()
    if existing_billing:
        messages.warning(request, f'Já existe a cobrança #{existing_billing.number} gerada para esta etapa.')
        return HttpResponseRedirect(url)

    if request.method == 'POST':
        billing = _billing_create_post(request, order, task=task)
        if billing:
            return HttpResponseRedirect(url)

    from integracoes.models import SystemConfig as _SC
    cfg = _SC.load()
    due_days = cfg.billing_default_due_days or 1
    default_due_date = (timezone.now().date() + timezone.timedelta(days=due_days)).strftime('%Y-%m-%d')
    ctx = _billing_create_context(order, task, payment_methods, default_due_date)
    return render(request, 'services/finance/billing_create.html', ctx)


# --- CONTAS A RECEBER (FINANCEIRO CENTRALIZADO) ---

@login_required
@user_passes_test(is_manager)
def billing_list(request):
    """Lista cobranças por data de criação, com período padrão de sete dias."""
    from django.db.models import Q
    billings = (
        Billing.objects.all()
        .select_related('client', 'sale', 'service_order')
        .prefetch_related('installments__payment_method')
        .order_by('-created_at')
    )

    status = request.GET.get('status', '').strip()
    if status:
        billings = billings.filter(status=status)

    q = request.GET.get('q', '').strip()
    if q:
        q_filter = Q(client__name__icontains=q)
        try:
            q_filter |= Q(number=int(q))
        except ValueError:
            pass
        billings = billings.filter(q_filter)

    if 'date_from' not in request.GET and 'date_to' not in request.GET:
        today = local_today()
        date_from = (today - timedelta(days=6)).isoformat()
        date_to = today.isoformat()
    else:
        date_from = request.GET.get('date_from', '').strip()
        date_to = request.GET.get('date_to', '').strip()

    date_error = ''
    try:
        from_date = date.fromisoformat(date_from) if date_from else None
        to_date = date.fromisoformat(date_to) if date_to else None
    except ValueError:
        from_date = to_date = None
        date_error = 'Informe datas válidas no filtro.'

    if not date_error and from_date and to_date and from_date > to_date:
        date_error = 'A data inicial não pode ser posterior à data final.'
    if date_error:
        billings = billings.none()
    else:
        if from_date:
            billings = billings.filter(created_at__date__gte=from_date)
        if to_date:
            billings = billings.filter(created_at__date__lte=to_date)

    context = {
        'billings': billings,
        'q': q,
        'status_filter': status,
        'date_from': date_from,
        'date_to': date_to,
        'date_error': date_error,
        'title': 'Contas a Receber',
        'active_menu': 'finance'
    }
    return render(request, 'services/finance/billing_list.html', context)

@login_required
@user_passes_test(is_manager)
def billing_detail(request, pk):
    """Detalhamento de uma cobrança e suas parcelas."""
    billing = get_object_or_404(Billing, pk=pk)
    installments = billing.installments.all().select_related('payment_method').prefetch_related('gateway_charges')
    payment_methods = PaymentMethod.objects.filter(ativo=True)

    from pagamentos.models import GatewayConfig
    from integracoes.models import ScheduledReminderLog, CollectionLog

    gateway_config = GatewayConfig.load()

    installment_ids = list(billing.installments.values_list('id', flat=True))

    reminder_logs = (
        ScheduledReminderLog.objects
        .filter(installment_id__in=installment_ids)
        .select_related('reminder', 'installment')
        .order_by('-sent_at')
    )
    collection_logs = (
        CollectionLog.objects
        .filter(installment_id__in=installment_ids)
        .select_related('step__sequence', 'installment')
        .order_by('-sent_at')
    )

    # Timeline unificada: cada entrada tem tipo, label, parcela, data, status, notes
    comms_timeline = []
    for log in reminder_logs:
        comms_timeline.append({
            'type': 'reminder',
            'label': log.reminder.name,
            'installment_number': log.installment.installment_number,
            'sent_at': log.sent_at,
            'phone': log.phone,
            'status': log.status,
            'notes': log.notes,
        })
    for log in collection_logs:
        comms_timeline.append({
            'type': 'collection',
            'label': f'{log.step.sequence.name} — Etapa #{log.occurrence_number}',
            'installment_number': log.installment.installment_number,
            'sent_at': log.sent_at,
            'phone': log.phone,
            'status': log.status,
            'notes': log.notes,
        })
    comms_timeline.sort(key=lambda x: x['sent_at'], reverse=True)

    # Taxa do cliente na baixa: mesma cotação usada pelo servidor ao receber.
    from services.payment_fees import receipt_quote
    receipt_quotes = {}
    for inst in installments:
        if inst.status not in (Installment.Status.PAGO, Installment.Status.CANCELADO):
            quote = receipt_quote(inst)
            receipt_quotes[str(inst.pk)] = {
                **quote, 'base': str(quote['base']), 'planned_fee': str(quote['planned_fee']),
                'fixed_charged': list(quote['fixed_charged']),
            }

    context = {
        'billing': billing,
        'installments': installments,
        'payment_methods': payment_methods,
        'gateway_config': gateway_config,
        'comms_timeline': comms_timeline,
        'receipt_quotes': receipt_quotes,
        'title': f'Cobrança #{billing.number}'
    }
    return render(request, 'services/finance/billing_detail.html', context)

@login_required
@user_passes_test(is_manager)
@guard_installment_payment
def installment_pay(request, pk):
    """Dá baixa manual em uma parcela, suportando múltiplos meios de pagamento."""
    installment = get_object_or_404(Installment, pk=pk)
    from services.payment_channels import public_generation_blocked
    from services.payment_fees import apply_receipt_fees, calculate_fee, receipt_quote, terms_for_method
    if public_generation_blocked(installment.billing):
        messages.error(request, 'Conclua este recebimento pelo PDV.')
        return redirect('billing_detail', pk=installment.billing_id)
    
    if request.method == 'POST':
        # Recebe listas de métodos e valores do formulário
        method_ids = request.POST.getlist('payment_method[]')
        amounts = request.POST.getlist('payment_amount[]')
        
        if not method_ids:
            # Fallback para o comportamento antigo (único select)
            method_ids = [request.POST.get('payment_method')]
            amounts = [str(receipt_quote(installment)['base'])]
        
        total_this_time = Decimal('0.00')
        receipts = []
        
        for m_id, amt, dt in zip(method_ids, amounts, request.POST.getlist('payment_date[]')):
            if not m_id or not amt: continue
            
            amt_decimal = Decimal(amt.replace(',', '.'))
            if amt_decimal <= 0: continue
            
            method = get_object_or_404(PaymentMethod, pk=m_id)
            
            pay_date = timezone.now()
            if dt:
                try:
                    pay_date = safe_make_aware(datetime.fromisoformat(dt))
                except ValueError:
                    pass
            receipts.append((method, amt_decimal, pay_date))

        # Os valores vêm sem a taxa do método; a parcela passa a incluir a que se aplica.
        customer_fees_due = apply_receipt_fees(
            installment, [(method, amount) for method, amount, _ in receipts],
            waive=request.POST.get('waive_customer_fee') == '1',
        ) if receipts else []

        for (method, amount, pay_date), customer_fee in zip(receipts, customer_fees_due):
            amt_decimal = amount + customer_fee
            fee_terms = terms_for_method(method)
            fee = calculate_fee(amt_decimal, fee_terms)
            SalePayment.objects.create(
                venda=installment.billing.sale,
                os=installment.billing.service_order,
                installment=installment,
                metodo_pagamento=method,
                valor_bruto=amt_decimal,
                valor_tarifa=fee,
                valor_liquido=amt_decimal - fee,
                fee_terms=fee_terms,
                data_pagamento=pay_date,
                data_previsao=timezone.now().date() # TODO: Usar prazo do método
            )
            total_this_time += amt_decimal
        
        # Atualiza status da Parcela
        total_paid = installment.get_total_paid()
        if total_paid >= installment.amount:
            installment.status = Installment.Status.PAGO
            installment.paid_at = timezone.now()
        elif total_paid > 0:
            installment.status = Installment.Status.PARCIAL
        
        installment.save()
        
        # Atualiza status da Cobrança (Billing)
        billing = installment.billing
        all_installments = billing.installments.all()
        
        # Verifica se todas as parcelas estão pagas
        if not all_installments.exclude(status=Installment.Status.PAGO).exists():
            billing.status = Billing.Status.PAGO
        elif all_installments.filter(status__in=[Installment.Status.PAGO, Installment.Status.PARCIAL]).exists():
            billing.status = Billing.Status.PARCIAL
        else:
            billing.status = Billing.Status.PENDENTE
            
        billing.save()

        # Uma cobrança pelo valor original não deve continuar exigível após baixa parcial.
        failed_charge_ids = _cancel_active_gateway_charges(installment) if total_this_time > 0 else []

        messages.success(request, f"Pagamento de {format_money_br(total_this_time, include_symbol=True)} registrado para a parcela {installment.installment_number}!")
        if failed_charge_ids:
            messages.warning(
                request,
                'Não foi possível confirmar o cancelamento no gateway da(s) cobrança(s) '
                f'{", ".join(failed_charge_ids)}. O recebimento foi registrado; verifique essas cobranças no gateway.'
            )

    return redirect('billing_detail', pk=installment.billing.id)


def _cancel_active_gateway_charges(installment):
    """Cancela cobranças exigíveis e retorna IDs cujo cancelamento não foi confirmado."""
    from pagamentos.gateways.asaas import AsaasGateway
    from pagamentos.models import GatewayCharge

    active_charges = list(installment.gateway_charges.filter(status__in=[
        GatewayCharge.Status.PENDING, GatewayCharge.Status.OVERDUE,
    ]))
    if not active_charges:
        return []

    failed_charge_ids = []
    try:
        gw = AsaasGateway()
    except Exception:
        logger.exception('Erro ao iniciar gateway após baixa manual da parcela %s', installment.pk)
        return [charge.external_id for charge in active_charges]

    for charge in active_charges:
        try:
            if not gw.cancel_charge(charge.external_id):
                failed_charge_ids.append(charge.external_id)
                logger.warning('Gateway não confirmou cancelamento da cobrança %s após baixa manual', charge.external_id)
                continue
            charge.status = GatewayCharge.Status.CANCELLED
            charge.save(update_fields=['status', 'updated_at'])
            logger.info('Cobrança %s cancelada no gateway após baixa manual da parcela %s', charge.external_id, installment.pk)
        except Exception:
            failed_charge_ids.append(charge.external_id)
            logger.exception('Erro ao cancelar cobrança %s no gateway após baixa manual', charge.external_id)
    return failed_charge_ids


def _apply_installment_form_data(installment, post_data):
    """Aplica due_date e payment_method_id de um POST a uma parcela existente,
    recalculando a taxa cobrada do cliente conforme o método."""
    from datetime import date as date_type
    due_date_str = post_data.get('due_date', '').strip()
    payment_method_id = post_data.get('payment_method_id', '').strip()
    if due_date_str:
        try:
            installment.due_date = date_type.fromisoformat(due_date_str)
        except ValueError:
            pass
    installment.save()
    method = installment.payment_method
    if payment_method_id.isdigit():
        method = PaymentMethod.objects.filter(pk=payment_method_id).first() or method
    from services.payment_fees import change_installment_method
    change_installment_method(installment, method, waive=post_data.get('waive_customer_fee') == '1')


@login_required
@user_passes_test(is_manager)
def billing_generate_for_os(request, order_id):
    from .utils.finance import create_billing_for_os
    from django.urls import reverse
    from django.http import HttpResponseRedirect

    order = get_object_or_404(ServiceOrder, pk=order_id)

    if request.method == 'POST':
        billing = create_billing_for_os(order)
        installment = billing.installments.first()
        if installment:
            _apply_installment_form_data(installment, request.POST)
        messages.success(request, f'Conta a receber #{billing.number} gerada com sucesso.')

    url = reverse('service_order_detail', kwargs={'order_id': order.id}) + '#financeiro'
    return HttpResponseRedirect(url)


@login_required
@user_passes_test(is_manager)
def billing_generate_for_task(request, task_id):
    from .utils.finance import create_billing_for_task
    from django.urls import reverse
    from django.http import HttpResponseRedirect

    task = get_object_or_404(ServiceOrderTask, pk=task_id)
    billable_types = [
        ServiceOrderTask.TaskType.EXECUCAO,
        ServiceOrderTask.TaskType.GARANTIA,
        ServiceOrderTask.TaskType.RETORNO,
    ]

    if task.task_type not in billable_types:
        messages.error(request, 'Este tipo de etapa não gera cobrança.')
        url = reverse('service_order_detail', kwargs={'order_id': task.service_order_id}) + '#financeiro'
        return HttpResponseRedirect(url)

    if request.method == 'POST':
        billing = create_billing_for_task(task)
        if billing:
            installment = billing.installments.first()
            if installment:
                _apply_installment_form_data(installment, request.POST)
            messages.success(request, f'Cobrança #{billing.number} gerada para a etapa.')
        else:
            messages.warning(request, 'Nenhum item faturável encontrado nesta etapa.')

    url = reverse('service_order_detail', kwargs={'order_id': task.service_order_id}) + '#financeiro'
    return HttpResponseRedirect(url)


# --- CONTAS A PAGAR (DESPESAS) ---

def _expense_category_filter_ids(category_id):
    try:
        category = FinancialCategory.objects.filter(pk=int(category_id)).first()
    except (TypeError, ValueError):
        return []
    if category is None:
        return []
    if category.parent_id:
        return [category.pk]
    return [category.pk, *category.subcategories.values_list('pk', flat=True)]


@login_required
@user_passes_test(is_manager)
def expense_list(request):
    from datetime import timedelta, date as date_type
    q = request.GET.get('q', '')
    status_filter = request.GET.get('status', '')
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    category_id = request.GET.get('category', '').strip()

    # Atualiza automaticamente parcelas vencidas e não pagas para status ATRASADO
    today_auto = local_today()
    ExpenseInstallment.objects.filter(
        due_date__lt=today_auto,
        status__in=[ExpenseInstallment.Status.PENDENTE, ExpenseInstallment.Status.PARCIAL],
    ).update(status=ExpenseInstallment.Status.ATRASADO)

    installments = ExpenseInstallment.objects.select_related(
        'expense', 'expense__supplier', 'expense__category', 'expense__category__parent',
        'recurrence_rule', 'recurrence_rule__supplier',
        'recurrence_rule__category', 'recurrence_rule__category__parent',
    ).order_by('due_date')

    if q:
        installments = installments.filter(
            Q(expense__description__icontains=q) |
            Q(expense__supplier__name__icontains=q) |
            Q(expense__supplier__display_name__icontains=q) |
            Q(recurrence_rule__description__icontains=q) |
            Q(recurrence_rule__supplier__name__icontains=q) |
            Q(document_ref__icontains=q)
        )

    if status_filter:
        installments = installments.filter(status=status_filter)

    if date_from:
        try:
            installments = installments.filter(due_date__gte=date_type.fromisoformat(date_from))
        except ValueError:
            pass

    if date_to:
        try:
            installments = installments.filter(due_date__lte=date_type.fromisoformat(date_to))
        except ValueError:
            pass

    if category_id:
        category_ids = _expense_category_filter_ids(category_id)
        installments = installments.filter(
            Q(expense__category_id__in=category_ids) |
            Q(recurrence_rule__category_id__in=category_ids)
        )

    today = local_today()

    # Totalizadores para o contexto (antes de paginar)
    overdue_qs = ExpenseInstallment.objects.filter(
        due_date__lt=today,
        status__in=[ExpenseInstallment.Status.PENDENTE, ExpenseInstallment.Status.ATRASADO, ExpenseInstallment.Status.PARCIAL],
    )
    overdue_count = overdue_qs.count()
    overdue_total = sum(inst.amount_remaining for inst in overdue_qs) if overdue_count else Decimal('0')

    paginator = Paginator(installments, 25)
    page = request.GET.get('page')
    installments_page = paginator.get_page(page)

    recurrence_rules = RecurrenceRule.objects.select_related('supplier', 'category').order_by('-created_at')
    bank_accounts = BankAccount.objects.filter(is_active=True).order_by('name')
    categories = sorted(
        FinancialCategory.objects.select_related('parent'),
        key=lambda category: (
            (category.parent.name if category.parent_id else category.name).casefold(),
            category.parent_id is not None,
            category.name.casefold(),
        ),
    )

    context = {
        'installments': installments_page,
        'recurrence_rules': recurrence_rules,
        'bank_accounts': bank_accounts,
        'categories': categories,
        'status_choices': ExpenseInstallment.Status.choices,
        'payment_method_choices': ExpenseInstallment.PaymentMethod.choices,
        'current_status': status_filter,
        'current_q': q,
        'current_date_from': date_from,
        'current_date_to': date_to,
        'current_category': category_id,
        'today': today,
        'warning_date': today + timedelta(days=7),
        'overdue_count': overdue_count,
        'overdue_total': overdue_total,
        'title': 'Contas a Pagar',
        'active_menu': 'finance'
    }
    return render(request, 'services/finance/expense_list.html', context)

@login_required
@user_passes_test(is_manager)
def supplier_quick_create(request):
    """Cadastro rápido de fornecedor no modal da despesa (HTMX).

    Erros voltam com status 200: o HTMX não troca conteúdo em respostas 4xx.
    """
    form = SupplierQuickForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        supplier = form.save()
        response = HttpResponse(status=204)
        response['HX-Trigger'] = json.dumps({
            'supplierCreated': {'id': str(supplier.pk), 'label': str(supplier)},
        })
        return response
    return render(request, 'services/partials/supplier_quick_form.html', {'form': form})


@login_required
@user_passes_test(is_manager)
def expense_create(request):
    if request.method == 'POST':
        form = ExpenseForm(request.POST)
        formset = ExpenseInstallmentFormSet(request.POST, prefix='installments')

        if form.is_valid():
            is_recurrent = form.cleaned_data.get('is_recurrent')

            if is_recurrent:
                with transaction.atomic():
                    rule = RecurrenceRule.objects.create(
                        supplier=form.cleaned_data['supplier'],
                        category=form.cleaned_data.get('category'),
                        description=form.cleaned_data['description'],
                        amount=form.cleaned_data['total_amount'],
                        frequency=form.cleaned_data['frequency'],
                        start_date=form.cleaned_data['issue_date'],
                        end_date=form.cleaned_data.get('end_date'),
                        created_by=request.user,
                    )
                    expense = form.save(commit=False)
                    expense.installments_count = 0
                    expense.recurrence_rule = rule
                    expense.save()
                messages.success(request, "Despesa recorrente criada com sucesso!")
                return redirect('expense_list')

            elif formset.is_valid():
                with transaction.atomic():
                    expense = form.save()
                    instances = formset.save(commit=False)
                    for instance in instances:
                        instance.expense = expense
                        instance.save()
                messages.success(request, "Despesa criada com sucesso!")
                return redirect('expense_list')
            else:
                logger.warning(f"ExpenseInstallmentFormSet errors: {formset.errors}")
        else:
            logger.warning(f"ExpenseForm errors: {form.errors}")
    else:
        form = ExpenseForm()
        formset = ExpenseInstallmentFormSet(queryset=ExpenseInstallment.objects.none(), prefix='installments')

    context = {
        'form': form,
        'formset': formset,
        'title': 'Nova Conta a Pagar',
        'is_edit': False,
        'active_menu': 'finance'
    }
    return render(request, 'services/finance/expense_form.html', context)

@login_required
@user_passes_test(is_manager)
def expense_edit(request, pk):
    expense = get_object_or_404(Expense, pk=pk)
    rule = expense.recurrence_rule

    if request.method == 'POST':
        form = ExpenseForm(request.POST, instance=expense)
        formset = ExpenseInstallmentFormSet(request.POST, instance=expense, prefix='installments')

        if form.is_valid():
            is_recurrent = form.cleaned_data.get('is_recurrent')

            if is_recurrent:
                with transaction.atomic():
                    if rule:
                        rule.supplier = form.cleaned_data['supplier']
                        rule.category = form.cleaned_data.get('category')
                        rule.description = form.cleaned_data['description']
                        rule.amount = form.cleaned_data['total_amount']
                        rule.frequency = form.cleaned_data['frequency']
                        rule.start_date = form.cleaned_data['issue_date']
                        rule.end_date = form.cleaned_data.get('end_date')
                        rule.save()
                    else:
                        rule = RecurrenceRule.objects.create(
                            supplier=form.cleaned_data['supplier'],
                            category=form.cleaned_data.get('category'),
                            description=form.cleaned_data['description'],
                            amount=form.cleaned_data['total_amount'],
                            frequency=form.cleaned_data['frequency'],
                            start_date=form.cleaned_data['issue_date'],
                            end_date=form.cleaned_data.get('end_date'),
                            created_by=request.user,
                        )
                    saved = form.save(commit=False)
                    saved.installments_count = 0
                    saved.recurrence_rule = rule
                    saved.save()
                messages.success(request, "Despesa recorrente atualizada com sucesso!")
                return redirect('expense_list')

            elif formset.is_valid():
                with transaction.atomic():
                    form.save()
                    formset.save()
                messages.success(request, "Despesa atualizada com sucesso!")
                return redirect('expense_list')
            else:
                logger.warning(f"ExpenseInstallmentFormSet errors: {formset.errors}")
    else:
        form = ExpenseForm(instance=expense)
        formset = ExpenseInstallmentFormSet(instance=expense, prefix='installments')

    context = {
        'form': form,
        'formset': formset,
        'title': f'Editar Despesa: {expense.description}',
        'is_edit': True,
        'active_menu': 'finance'
    }
    return render(request, 'services/finance/expense_form.html', context)

@login_required
@user_passes_test(is_manager)
def expense_delete(request, pk):
    expense = get_object_or_404(Expense, pk=pk)
    if request.method == 'POST':
        if expense.recurrence_rule_id:
            messages.error(request, "Não é possível excluir uma despesa vinculada a uma recorrência. Desative a recorrência primeiro na aba Recorrências.")
            return redirect('expense_list')
        if expense.installments.exists():
            messages.error(request, "Não é possível excluir uma despesa que possui parcelas registradas.")
            return redirect('expense_list')
        expense.delete()
        messages.success(request, "Despesa excluída com sucesso!")
        return redirect('expense_list')
    return redirect('expense_list')

@login_required
@user_passes_test(is_manager)
def expense_installment_status_update(request, pk):
    installment = get_object_or_404(ExpenseInstallment, pk=pk)
    if request.method == 'POST':
        new_status = request.POST.get('status')
        valid = {s[0] for s in ExpenseInstallment.Status.choices}
        if new_status in valid:
            installment.status = new_status
            if new_status == ExpenseInstallment.Status.PAGO and not installment.payment_date:
                installment.payment_date = local_today()
            installment.save()
            messages.success(request, f"Parcela marcada como {installment.get_status_display()}.")
    from django.utils.http import url_has_allowed_host_and_scheme
    next_url = request.POST.get('next', '')
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect('expense_list')


@login_required
@user_passes_test(is_manager)
def installment_payment_modal(request, pk, _payment_just_added=False, _discount_just_applied=False):
    installment = get_object_or_404(
        ExpenseInstallment.objects.select_related(
            'expense', 'expense__supplier',
            'recurrence_rule', 'recurrence_rule__supplier',
        ).prefetch_related('payments__bank_account', 'payments__created_by', 'payments__attachments'),
        pk=pk
    )
    bank_accounts = BankAccount.objects.filter(is_active=True).order_by('name')
    context = {
        'installment': installment,
        'bank_accounts': bank_accounts,
        'payment_method_choices': ExpenseInstallment.PaymentMethod.choices,
        'today': local_today(),
        'payment_just_added': _payment_just_added,
        'discount_just_applied': _discount_just_applied,
        'MEDIA_URL': '/media/',
    }
    return render(request, 'services/partials/installment_payment_modal.html', context)


@login_required
@user_passes_test(is_manager)
def installment_payment_add(request, pk):
    from decimal import InvalidOperation
    installment = get_object_or_404(ExpenseInstallment, pk=pk)
    if request.method == 'POST':
        amount_raw = request.POST.get('amount', '').strip().replace(',', '.')
        try:
            amount = Decimal(amount_raw)
            if amount <= 0:
                raise ValueError
        except (ValueError, InvalidOperation):
            messages.error(request, "Valor inválido.")
            if request.headers.get('HX-Request'):
                return installment_payment_modal(request, pk)
            return redirect('expense_list')

        payment_date_str = request.POST.get('payment_date', '')
        try:
            payment_date = datetime.strptime(payment_date_str, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            payment_date = local_today()

        payment_method = request.POST.get('payment_method') or None
        bank_account_id = request.POST.get('bank_account') or None
        notes = request.POST.get('notes', '')

        bank_account = None
        if bank_account_id:
            try:
                bank_account = BankAccount.objects.get(pk=bank_account_id, is_active=True)
            except BankAccount.DoesNotExist:
                pass

        payment_obj = InstallmentPayment.objects.create(
            installment=installment,
            amount=amount,
            payment_date=payment_date,
            payment_method=payment_method,
            bank_account=bank_account,
            notes=notes,
            created_by=request.user,
        )

        # Salva número de documento na parcela se informado
        document_ref = request.POST.get('document_ref', '').strip()
        if document_ref:
            installment.document_ref = document_ref
            installment.save(update_fields=['document_ref'])

        # Salva comprovante de pagamento se enviado
        attachment_file = request.FILES.get('attachment')
        if attachment_file:
            PaymentAttachment.objects.create(
                payment=payment_obj,
                file=attachment_file,
                description=request.POST.get('attachment_description', '').strip(),
            )

        installment.recalculate_status()

        if request.headers.get('HX-Request'):
            return installment_payment_modal(request, pk, _payment_just_added=True)

    if request.headers.get('HX-Request'):
        return installment_payment_modal(request, pk)

    from django.utils.http import url_has_allowed_host_and_scheme
    next_url = request.POST.get('next', '')
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect('expense_list')


@login_required
@user_passes_test(is_manager)
def installment_payment_delete(request, payment_pk):
    payment = get_object_or_404(InstallmentPayment, pk=payment_pk)
    installment = payment.installment
    if request.method == 'POST':
        payment.delete()
        installment.recalculate_status()
        messages.success(request, "Baixa removida com sucesso.")

    if request.headers.get('HX-Request'):
        return installment_payment_modal(request, installment.pk)

    from django.utils.http import url_has_allowed_host_and_scheme
    next_url = request.POST.get('next', '')
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect('expense_list')


@login_required
@user_passes_test(is_manager)
def expense_installments_export(request):
    """Exporta parcelas filtradas como planilha Excel."""
    qs = ExpenseInstallment.objects.select_related(
        'expense', 'expense__supplier', 'expense__category', 'expense__category__parent',
        'recurrence_rule', 'recurrence_rule__supplier',
        'recurrence_rule__category', 'recurrence_rule__category__parent',
    ).order_by('due_date')

    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    category_id = request.GET.get('category', '').strip()

    if q:
        qs = qs.filter(
            Q(expense__supplier__display_name__icontains=q) |
            Q(expense__description__icontains=q) |
            Q(document_ref__icontains=q)
        )
    if status:
        qs = qs.filter(status=status)
    if date_from:
        try:
            from datetime import date as date_type
            qs = qs.filter(due_date__gte=date_type.fromisoformat(date_from))
        except ValueError:
            pass
    if date_to:
        try:
            from datetime import date as date_type
            qs = qs.filter(due_date__lte=date_type.fromisoformat(date_to))
        except ValueError:
            pass
    if category_id:
        category_ids = _expense_category_filter_ids(category_id)
        qs = qs.filter(
            Q(expense__category_id__in=category_ids) |
            Q(recurrence_rule__category_id__in=category_ids)
        )

    wb = Workbook()
    ws = wb.active
    ws.title = "Contas a Pagar"

    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    center = Alignment(horizontal="center", vertical="center")
    thin = Side(style="thin", color="D1D5DB")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    headers = ["Vencimento", "Fornecedor", "Descrição", "Categoria", "Parcela", "Nº Doc.", "Valor (R$)", "Pago (R$)", "Saldo (R$)", "Status"]
    ws.append(headers)
    for col_idx, _ in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = center
        cell.border = border

    col_widths = [14, 28, 32, 20, 10, 16, 14, 14, 14, 12]
    for i, w in enumerate(col_widths, 1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w

    status_labels = dict(ExpenseInstallment.Status.choices)
    for inst in qs:
        supplier = ''
        description = ''
        category = ''
        if inst.recurrence_rule:
            supplier = inst.recurrence_rule.supplier.display_name
            description = inst.recurrence_rule.description
            if inst.recurrence_rule.category:
                category = str(inst.recurrence_rule.category)
        elif inst.expense:
            supplier = inst.expense.supplier.display_name
            description = inst.expense.description
            if inst.expense.category:
                category = str(inst.expense.category)

        row = [
            inst.due_date.strftime('%d/%m/%Y'),
            supplier,
            description,
            category,
            inst.installment_label,
            inst.document_ref or '',
            float(inst.amount),
            float(inst.amount_paid),
            float(inst.amount_remaining),
            status_labels.get(inst.status, inst.status),
        ]
        ws.append(row)
        row_idx = ws.max_row
        for col_idx in range(1, len(headers) + 1):
            ws.cell(row=row_idx, column=col_idx).border = border
        for col_idx in [7, 8, 9]:
            ws.cell(row=row_idx, column=col_idx).number_format = '#,##0.00'

    # Totals row
    total_row = ws.max_row + 1
    ws.cell(row=total_row, column=1, value="TOTAL").font = Font(bold=True)
    ws.cell(row=total_row, column=7, value=sum(float(i.amount) for i in qs)).number_format = '#,##0.00'
    ws.cell(row=total_row, column=8, value=sum(float(i.amount_paid) for i in qs)).number_format = '#,##0.00'
    ws.cell(row=total_row, column=9, value=sum(float(i.amount_remaining) for i in qs)).number_format = '#,##0.00'
    for col_idx in [1, 7, 8, 9]:
        ws.cell(row=total_row, column=col_idx).font = Font(bold=True)

    output = BytesIO()
    wb.save(output)
    output.seek(0)

    from django.utils.timezone import now
    filename = f"contas_a_pagar_{now().strftime('%Y%m%d_%H%M')}.xlsx"
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required
@user_passes_test(is_manager)
def render_expense_installments_preview(request):
    try:
        data = request.POST if request.method == 'POST' else request.GET
        
        total_amount_raw = data.get('total_amount', '0')
        total_amount_raw = total_amount_raw.replace('R$', '').replace(' ', '').replace('\u00a0', '')
        # Com vírgula, trata como entrada pt-BR (ex.: 4.437,70). Sem vírgula,
        # preserva o ponto decimal enviado pelo input type=number (ex.: 4437.70).
        if ',' in total_amount_raw:
            if total_amount_raw.count(',') != 1:
                total_amount_raw = ''
            else:
                total_amount_raw = total_amount_raw.replace('.', '').replace(',', '.')
        try:
            total_amount = Decimal(total_amount_raw)
        except:
            total_amount = Decimal('0')
        
        installments_count_raw = data.get('installments_count', '1')
        try:
            installments_count = int(installments_count_raw)
        except:
            installments_count = 1
        
        frequency = data.get('frequency', '')
        issue_date_str = data.get('issue_date')
        
        logger.info(f"Parsed values: total={total_amount}, count={installments_count}, freq={frequency}, date={issue_date_str}")
        
        issue_date = timezone.now().date()
        if issue_date_str:
            try:
                issue_date = datetime.strptime(issue_date_str, '%Y-%m-%d').date()
            except ValueError:
                pass

        preview_data = []
        if installments_count > 0:
            installment_amounts = split_expense_amount(total_amount, installments_count)
            
            current_date = issue_date
            for i in range(1, installments_count + 1):
                amount = installment_amounts[i - 1]
                    
                preview_data.append({
                    'installment_number': f"{i}/{installments_count}",
                    'amount': amount,
                    'due_date': current_date
                })
                
                if i < installments_count:
                    if frequency == Expense.Frequency.DIARIA:
                        current_date += relativedelta(days=1)
                    elif frequency == Expense.Frequency.SEMANAL:
                        current_date += relativedelta(days=7)
                    elif frequency == Expense.Frequency.QUINZENAL:
                        current_date += relativedelta(days=15)
                    elif frequency == Expense.Frequency.MENSAL:
                        current_date += relativedelta(months=1)
                    elif frequency == Expense.Frequency.ANUAL:
                        current_date += relativedelta(years=1)
                    else:
                        current_date += relativedelta(months=1)

        logger.info(f"Generated preview_data with {len(preview_data)} items")

        # Usar inlineformset_factory para total consistência com o que o save espera
        from django.forms import inlineformset_factory
        from .forms import ExpenseInstallmentForm
        
        DynamicFormSet = inlineformset_factory(
            Expense, ExpenseInstallment,
            form=ExpenseInstallmentForm,
            extra=installments_count,
            can_delete=False
        )
        
        formset = DynamicFormSet(
            queryset=ExpenseInstallment.objects.none(),
            initial=preview_data,
            prefix='installments'
        )
        logger.info(f"Formset initialized with {formset.total_form_count()} forms")
        
    except Exception as e:
        logger.exception(f"Erro no preview de parcelas: {str(e)}")
        # Fallback para o formset padrão definido no forms.py
        from .forms import ExpenseInstallmentFormSet
        formset = ExpenseInstallmentFormSet(queryset=ExpenseInstallment.objects.none(), prefix='installments')
        
    return render(request, 'services/partials/expense_installments_preview.html', {
        'formset': formset
    })


# --- FORECAST API ---

def _fmt_installment_label(num, rule=None, due_date=None):
    if num and '/' in num:
        parts = num.split('/')
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            return f"{parts[0]} de {parts[1]}"
    if rule and due_date:
        end = rule.end_date or (rule.start_date + relativedelta(years=5))
        all_dates = rule.get_due_dates_in_range(rule.start_date, end)
        try:
            pos = all_dates.index(due_date) + 1
            total = len(all_dates)
            return f"{pos} de {total}" if rule.end_date else f"#{pos}"
        except ValueError:
            pass
    return num or '—'


@login_required
@user_passes_test(is_manager)
def expense_forecast_api(request):
    start_str = request.GET.get('start')
    end_str = request.GET.get('end')

    if not start_str or not end_str:
        return JsonResponse({'error': 'Parâmetros start e end são obrigatórios'}, status=400)

    try:
        from datetime import date
        start = date.fromisoformat(start_str)
        end = date.fromisoformat(end_str)
    except ValueError:
        return JsonResponse({'error': 'Formato de data inválido. Use YYYY-MM-DD'}, status=400)

    # 1. Registros reais no período
    real_qs = ExpenseInstallment.objects.filter(
        due_date__range=(start, end)
    ).select_related('expense', 'expense__supplier', 'expense__category', 'recurrence_rule')

    real_data = []
    generated_keys = set()

    for inst in real_qs:
        supplier_name = ''
        description = ''
        if inst.recurrence_rule:
            supplier_name = inst.recurrence_rule.supplier.display_name
            description = inst.recurrence_rule.description
            generated_keys.add((inst.recurrence_rule_id, inst.recurrence_due_date))
        elif inst.expense:
            supplier_name = inst.expense.supplier.display_name
            description = inst.expense.description

        real_data.append({
            'id': inst.id,
            'type': 'real',
            'description': description,
            'supplier': supplier_name,
            'amount': str(inst.amount),
            'due_date': inst.due_date.isoformat(),
            'status': inst.status,
            'installment_number': inst.installment_number,
            'installment_label': _fmt_installment_label(
                inst.installment_number,
                rule=inst.recurrence_rule,
                due_date=inst.recurrence_due_date,
            ),
        })

    # 2. Projeções de regras de recorrência
    rules = RecurrenceRule.objects.filter(is_active=True).select_related('supplier', 'category')
    projected_data = []

    for rule in rules:
        rule_end = rule.end_date or (rule.start_date + relativedelta(years=5))
        all_rule_dates = rule.get_due_dates_in_range(rule.start_date, rule_end)
        due_dates = rule.get_due_dates_in_range(start, end)
        for due_date in due_dates:
            if (rule.id, due_date) not in generated_keys:
                try:
                    pos = all_rule_dates.index(due_date) + 1
                    total = len(all_rule_dates)
                    label = f"{pos} de {total}" if rule.end_date else f"#{pos}"
                except ValueError:
                    label = '—'
                projected_data.append({
                    'id': None,
                    'type': 'projected',
                    'description': rule.description,
                    'supplier': rule.supplier.display_name,
                    'amount': str(rule.amount),
                    'due_date': due_date.isoformat(),
                    'status': 'PREVISTO',
                    'installment_number': label,
                    'installment_label': label,
                    'rule_id': str(rule.id),
                })

    all_entries = sorted(real_data + projected_data, key=lambda x: x['due_date'])
    return JsonResponse({'results': all_entries, 'count': len(all_entries)})


# --- CONFIGURAÇÕES FINANCEIRAS ---

@login_required
@user_passes_test(is_manager)
def finance_settings_view(request):
    obj, _ = FinanceSettings.objects.get_or_create(pk=1)
    form = FinanceSettingsForm(request.POST or None, instance=obj)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Configurações financeiras salvas.')
        return redirect('finance_settings')
    return render(request, 'services/finance/finance_settings.html', {
        'form': form,
        'title': 'Configurações Financeiras',
        'active_menu': 'finance',
    })


@login_required
@user_passes_test(is_manager)
def sale_settings_view(request):
    obj = SaleSettings.get()
    form = SaleSettingsForm(request.POST or None, instance=obj)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Configurações de vendas salvas com sucesso.')
        return redirect('sale_settings')
    return render(request, 'services/sale_settings.html', {
        'form': form,
        'settings': obj,
        'active_menu': 'sales',
    })


# --- RECORRÊNCIAS ---

@login_required
@user_passes_test(is_manager)
def recurrence_rule_toggle(request, pk):
    rule = get_object_or_404(RecurrenceRule, pk=pk)
    if request.method == 'POST':
        rule.is_active = not rule.is_active
        rule.save()
        status = 'ativada' if rule.is_active else 'desativada'
        messages.success(request, f'Recorrência {status} com sucesso.')
    return redirect('expense_list')


@login_required
@user_passes_test(is_manager)
def recurrence_materialize(request, rule_pk):
    """Materializa antecipadamente uma parcela prevista de uma recorrência."""
    if request.method != 'POST':
        return redirect('expense_list')

    rule = get_object_or_404(RecurrenceRule, pk=rule_pk, is_active=True)
    due_date_str = request.POST.get('due_date', '')

    try:
        from datetime import date as date_type
        due_date = date_type.fromisoformat(due_date_str)
    except (ValueError, TypeError):
        messages.error(request, 'Data de vencimento inválida.')
        return redirect('expense_list')

    rule_end = rule.end_date or (rule.start_date + relativedelta(years=5))
    valid_dates = rule.get_due_dates_in_range(rule.start_date, rule_end)
    if due_date not in valid_dates:
        messages.error(request, 'A data informada não é uma ocorrência válida desta recorrência.')
        return redirect('expense_list')

    existing = ExpenseInstallment.objects.filter(
        recurrence_rule=rule,
        recurrence_due_date=due_date,
    ).first()

    if existing:
        messages.info(request, 'Esta parcela já foi gerada anteriormente.')
        if request.headers.get('HX-Request'):
            return installment_payment_modal(request, existing.pk)
        return redirect('expense_list')

    template_expense = rule.expense_templates.first()
    if not template_expense:
        messages.error(request, 'Nenhuma despesa modelo associada a esta recorrência.')
        return redirect('expense_list')

    installment = ExpenseInstallment.objects.create(
        expense=template_expense,
        recurrence_rule=rule,
        recurrence_due_date=due_date,
        installment_number=due_date.strftime('%m/%Y'),
        due_date=due_date,
        amount=rule.amount,
        status=ExpenseInstallment.Status.PENDENTE,
    )

    if request.headers.get('HX-Request'):
        return installment_payment_modal(request, installment.pk)

    messages.success(request, f'Parcela de {rule.description} ({due_date.strftime("%d/%m/%Y")}) gerada com sucesso.')
    return redirect('expense_list')


@login_required
@user_passes_test(is_manager)
def installment_apply_discount(request, pk):
    """Quita uma parcela por desconto/isenção sem registrar pagamento real."""
    if request.method != 'POST':
        return redirect('expense_list')

    installment = get_object_or_404(ExpenseInstallment, pk=pk)

    if installment.amount_remaining <= Decimal('0'):
        if request.headers.get('HX-Request'):
            return installment_payment_modal(request, pk)
        return redirect('expense_list')

    discount_reason = request.POST.get('discount_reason', '').strip()
    if not discount_reason:
        if request.headers.get('HX-Request'):
            return installment_payment_modal(request, pk)
        messages.error(request, 'Informe o motivo do desconto/isenção.')
        return redirect('expense_list')

    from decimal import InvalidOperation
    amount_str = request.POST.get('amount', '').replace(',', '.').strip()
    try:
        amount = Decimal(amount_str) if amount_str else installment.amount_remaining
        if amount <= Decimal('0') or amount > installment.amount_remaining:
            raise ValueError
    except (ValueError, InvalidOperation):
        amount = installment.amount_remaining

    InstallmentPayment.objects.create(
        installment=installment,
        amount=amount,
        payment_date=local_today(),
        is_discount=True,
        discount_reason=discount_reason,
        created_by=request.user,
    )
    installment.recalculate_status()

    if request.headers.get('HX-Request'):
        return installment_payment_modal(request, pk, _discount_just_applied=True)
    return redirect('expense_list')


@login_required
@user_passes_test(is_manager)
def expense_cashflow(request):
    """Página de Fluxo de Caixa: saldo atual das contas + projeção de entradas e saídas."""
    from dateutil.relativedelta import relativedelta
    from django.db.models import Sum
    from decimal import Decimal
    import calendar

    today = local_today()
    months_ahead = 3

    # Período de análise: mês atual + próximos 3 meses
    period_start = today.replace(day=1)
    period_end = (period_start + relativedelta(months=months_ahead + 1)) - relativedelta(days=1)

    # Contas bancárias com saldo atual
    bank_accounts = BankAccount.objects.filter(is_active=True).order_by('name')
    total_bank_balance = Decimal('0')
    for acc in bank_accounts:
        total_bank_balance += acc.current_balance

    # Saídas previstas por mês (parcelas a pagar)
    outflows_qs = ExpenseInstallment.objects.filter(
        due_date__range=(period_start, period_end),
        status__in=[ExpenseInstallment.Status.PENDENTE, ExpenseInstallment.Status.PARCIAL, ExpenseInstallment.Status.ATRASADO],
    ).select_related('expense', 'expense__supplier', 'recurrence_rule', 'recurrence_rule__supplier')

    # Entradas previstas por mês (contas a receber - Installments pendentes)
    try:
        from .models import Installment as BillingInstallment
        inflows_qs = BillingInstallment.objects.filter(
            due_date__range=(period_start, period_end),
            status__in=['PENDENTE', 'PARCIAL', 'ATRASADO'],
        )
        has_billing = True
    except Exception:
        inflows_qs = []
        has_billing = False

    # Monta estrutura mensal
    months = []
    for i in range(months_ahead + 1):
        month_start = period_start + relativedelta(months=i)
        month_end = (month_start + relativedelta(months=1)) - relativedelta(days=1)

        month_outflows = [
            inst for inst in outflows_qs
            if month_start <= inst.due_date <= month_end
        ]
        month_inflows = []
        if has_billing:
            month_inflows = [
                inst for inst in inflows_qs
                if month_start <= inst.due_date <= month_end
            ]

        total_out = sum(inst.amount_remaining for inst in month_outflows)
        total_in = sum(
            (inst.amount - (inst.amount_paid if hasattr(inst, 'amount_paid') else Decimal('0')))
            for inst in month_inflows
        ) if month_inflows else Decimal('0')

        months.append({
            'label': month_start.strftime('%B/%Y'),
            'month_start': month_start,
            'month_end': month_end,
            'outflows': month_outflows[:20],
            'inflows': month_inflows[:20],
            'total_out': total_out,
            'total_in': total_in,
            'net': total_in - total_out,
        })

    # Parcelas atrasadas
    overdue = ExpenseInstallment.objects.filter(
        due_date__lt=today,
        status__in=[ExpenseInstallment.Status.PENDENTE, ExpenseInstallment.Status.PARCIAL, ExpenseInstallment.Status.ATRASADO],
    ).select_related('expense', 'expense__supplier', 'recurrence_rule', 'recurrence_rule__supplier').order_by('due_date')[:15]

    overdue_total = sum(inst.amount_remaining for inst in overdue)

    context = {
        'bank_accounts': bank_accounts,
        'total_bank_balance': total_bank_balance,
        'months': months,
        'today': today,
        'overdue': overdue,
        'overdue_total': overdue_total,
        'has_billing': has_billing,
        'active_menu': 'finance',
        'title': 'Fluxo de Caixa',
    }
    return render(request, 'services/finance/cashflow.html', context)


@login_required
@user_passes_test(is_manager)
def bank_account_list(request):
    accounts = BankAccount.objects.all().order_by('name')
    context = {
        'accounts': accounts,
        'title': 'Contas Bancárias',
        'active_menu': 'finance',
    }
    return render(request, 'services/finance/bank_accounts.html', context)


@login_required
@user_passes_test(is_manager)
def bank_account_create(request):
    from django import forms as dj_forms

    class BankAccountForm(dj_forms.ModelForm):
        class Meta:
            model = BankAccount
            fields = ['name', 'bank', 'account_type', 'initial_balance', 'is_active']

    if request.method == 'POST':
        form = BankAccountForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Conta bancária criada com sucesso.')
            return redirect('bank_account_list')
    else:
        form = BankAccountForm()

    return render(request, 'services/finance/bank_account_form.html', {
        'form': form,
        'title': 'Nova Conta Bancária',
        'is_edit': False,
        'active_menu': 'finance',
    })


@login_required
@user_passes_test(is_manager)
def bank_account_edit(request, pk):
    from django import forms as dj_forms
    account = get_object_or_404(BankAccount, pk=pk)

    class BankAccountForm(dj_forms.ModelForm):
        class Meta:
            model = BankAccount
            fields = ['name', 'bank', 'account_type', 'initial_balance', 'is_active']

    if request.method == 'POST':
        form = BankAccountForm(request.POST, instance=account)
        if form.is_valid():
            form.save()
            messages.success(request, 'Conta bancária atualizada.')
            return redirect('bank_account_list')
    else:
        form = BankAccountForm(instance=account)

    return render(request, 'services/finance/bank_account_form.html', {
        'form': form,
        'title': f'Editar: {account.name}',
        'is_edit': True,
        'active_menu': 'finance',
        'account': account,
    })


@login_required
@user_passes_test(is_manager)
def bank_account_toggle(request, pk):
    account = get_object_or_404(BankAccount, pk=pk)
    if request.method == 'POST':
        account.is_active = not account.is_active
        account.save(update_fields=['is_active'])
        status = 'ativada' if account.is_active else 'desativada'
        messages.success(request, f'Conta "{account.name}" {status}.')
    return redirect('bank_account_list')


@login_required
@user_passes_test(is_manager)
def payment_attachment_delete(request, pk):
    attachment = get_object_or_404(PaymentAttachment, pk=pk)
    installment_pk = attachment.payment.installment_id
    if request.method == 'POST':
        attachment.file.delete(save=False)
        attachment.delete()
        messages.success(request, 'Comprovante removido.')
    if request.headers.get('HX-Request'):
        return installment_payment_modal(request, installment_pk)
    return redirect('expense_list')


# ── PÁGINA PÚBLICA DE VENDA ───────────────────────────────────────────────────

def public_sale_page(request, token):
    from integracoes.models import SystemConfig
    from django.urls import reverse

    sale = get_object_or_404(Sale, public_token=token)
    config = SystemConfig.objects.first()

    items = list(sale.items.select_related('product'))

    billing = getattr(sale, 'billing', None)
    billing_url = None
    is_paid = False
    if billing:
        billing_url = reverse('public_billing_page', args=[billing.public_token])
        is_paid = billing.get_remaining_balance() <= 0

    return render(request, 'services/public/sale_page.html', {
        'sale': sale,
        'config': config,
        'items': items,
        'billing_url': billing_url,
        'is_paid': is_paid,
        'sale_pdf_url': reverse('public_sale_pdf', args=[sale.public_token]),
    })


def public_sale_pdf(request, token):
    from .utils.pdf_generator import SalePDFGenerator

    sale = get_object_or_404(Sale, public_token=token)
    generator = SalePDFGenerator(sale)
    pdf_content = generator.generate()

    response = HttpResponse(pdf_content, content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="Venda_{sale.number}.pdf"'
    return response


# ── PÁGINA PÚBLICA DE PAGAMENTO ──────────────────────────────────────────────

def public_billing_page(request, token):
    from services.payment_channels import public_methods, public_generation_blocked
    from integracoes.models import SystemConfig
    from pagamentos.models import GatewayConfig, GatewayCharge
    from django.conf import settings
    from django.urls import reverse

    billing = get_object_or_404(
        Billing.objects.select_related('charge_config__default_payment_method'),
        public_token=token,
    )
    config = SystemConfig.objects.first()
    gateway_config = GatewayConfig.load()

    allowed_methods = public_methods(gateway_config)
    pos_pending = public_generation_blocked(billing)
    if pos_pending:
        allowed_methods = allowed_methods.none()
    online_methods = list(allowed_methods.filter(integra_gateway=True))
    pix_available = any(m.tipo_provedor == 'PIX' for m in online_methods)
    boleto_available = any(m.tipo_provedor == 'BOLETO' for m in online_methods)
    has_cpf = bool(billing.client and billing.client.document)

    gateway_methods_disabled = not online_methods
    gateway_payment_available = pix_available or boleto_available
    payment_recipient_name = (
        getattr(settings, 'PAYMENT_PROCESSOR_NAME', '') or ''
    ).strip() or 'Gynbots Sistemas'
    active_static_pix_methods = list(
        allowed_methods.filter(
            tipo_provedor='PIX',
            pix_type=PaymentMethod.PixType.STATIC,
        ).order_by('pk')[:2]
    )
    unique_static_pix_method = (
        active_static_pix_methods[0] if len(active_static_pix_methods) == 1 else None
    )
    installments_data = []
    show_processor_notice = False
    for inst in billing.installments.select_related('payment_method').order_by('installment_number'):
        active_charge = inst.gateway_charges.filter(
            status__in=[GatewayCharge.Status.PENDING, GatewayCharge.Status.RECEIVED,
                        GatewayCharge.Status.CONFIRMED, GatewayCharge.Status.OVERDUE]
        ).order_by('-created_at').first()
        is_paid = inst.status == Installment.Status.PAGO
        payment_method = inst.payment_method
        if payment_method is None and billing.charge_config:
            payment_method = billing.charge_config.default_payment_method
        if payment_method is None:
            payment_method = unique_static_pix_method
        static_pix_key = ''
        if (
            gateway_methods_disabled
            and payment_method
            and payment_method.ativo
            and payment_method.public_billing_enabled
            and not pos_pending
            and payment_method.tipo_provedor == 'PIX'
            and payment_method.pix_type == PaymentMethod.PixType.STATIC
        ):
            static_pix_key = payment_method.pix_key.strip()

        show_processor_disclosure = bool(
            active_charge or (not is_paid and gateway_payment_available)
        )
        show_processor_notice = show_processor_notice or show_processor_disclosure
        installments_data.append({
            'installment': inst,
            'active_charge': active_charge,
            'is_paid': is_paid,
            'static_pix_key': static_pix_key,
            'show_processor_disclosure': show_processor_disclosure,
        })

    os_url = None
    if billing.service_order:
        os_url = reverse('public_os_page', args=[billing.service_order.public_token])

    return render(request, 'services/public/billing_page.html', {
        'billing': billing,
        'installments_data': installments_data,
        'config': config,
        'pix_available': pix_available,
        'boleto_available': boleto_available,
        'public_payment_methods': online_methods,
        'pos_pending': pos_pending,
        'has_cpf': has_cpf,
        'os_url': os_url,
        'payment_recipient_name': payment_recipient_name,
        'show_processor_notice': show_processor_notice,
    })


def public_billing_generate_charge(request, token):
    from services.payment_channels import public_methods, public_generation_blocked
    if request.method != 'POST':
        return HttpResponse(status=405)

    from pagamentos.models import GatewayConfig, GatewayCharge
    from pagamentos.gateways.asaas import AsaasGateway
    from pagamentos.gateways.base import ChargeData

    billing = get_object_or_404(Billing, public_token=token)
    method = request.POST.get('method', 'PIX').upper()
    cpf_input = request.POST.get('cpf', '').strip()
    # installment_id from initial button; task_id from charge_result partial retry
    installment_id = request.POST.get('installment_id') or request.POST.get('task_id', '')

    def _error(msg):
        return render(request, 'services/public/partials/charge_result.html', {'error': msg})

    if method not in ('PIX', 'BOLETO'):
        return _error('Método de pagamento inválido.')

    try:
        installment = billing.installments.get(pk=installment_id)
    except (Installment.DoesNotExist, ValueError, TypeError):
        return _error('Parcela não encontrada.')

    gateway_config = GatewayConfig.load()
    if public_generation_blocked(billing):
        return _error('Este pagamento está sendo atendido no caixa.')
    if billing.status in (Billing.Status.PAGO, Billing.Status.CANCELADO) or installment.status in (
        Installment.Status.PAGO, Installment.Status.CANCELADO,
    ):
        return _error('Esta parcela não está disponível para nova cobrança.')
    eligible = public_methods(gateway_config).filter(integra_gateway=True)
    payment_method_id = request.POST.get('payment_method_id', '')
    if payment_method_id:
        if not payment_method_id.isdigit():
            return _error('Método de pagamento inválido.')
        selected_method = eligible.filter(pk=payment_method_id).first()
    else:
        matches = list(eligible.filter(tipo_provedor=method)[:2])
        selected_method = matches[0] if len(matches) == 1 else None
    if not selected_method:
        return _error('Método de pagamento não disponível neste link. Atualize a página.')
    method = selected_method.tipo_provedor
    if not gateway_config.can_generate_charges:
        return _error('Pagamento online não disponível no momento.')
    if method == 'PIX' and not gateway_config.pix_enabled:
        return _error('PIX não está disponível no momento.')
    if method == 'BOLETO' and not gateway_config.boleto_enabled:
        return _error('Boleto não está disponível no momento.')

    existing = installment.gateway_charges.filter(
        status__in=[GatewayCharge.Status.PENDING, GatewayCharge.Status.RECEIVED,
                    GatewayCharge.Status.CONFIRMED, GatewayCharge.Status.OVERDUE]
    ).order_by('-created_at').first()
    if existing:
        return render(request, 'services/public/partials/charge_result.html', {'charge': existing})

    client = billing.client
    if not client:
        return _error('Entre em contato para completar o cadastro do cliente.')
    client_doc = client.document or cpf_input
    client_doc = ''.join(filter(str.isdigit, client_doc))
    if not client_doc:
        return render(request, 'services/public/partials/charge_result.html', {
            'need_cpf': True,
            'method': method,
            'payment_method_id': selected_method.pk,
            'task_id': str(installment.pk),  # partial usa task_id como identificador DOM
            'generate_url': request.path,
        })

    client_email = client.emails.values_list('email', flat=True).first() or ''

    from integracoes.models import SystemConfig
    company = SystemConfig.load().company_name
    description = f'{billing.origem} — {company}' if company else billing.origem

    try:
        with transaction.atomic():
            # Trava a parcela e refaz a checagem dentro da transação — evita que o cliente
            # (nesta página pública) e o staff (pelo admin) gerem 2 cobranças quase ao mesmo
            # tempo para a mesma parcela.
            locked_installment = lock_open_installment(installment.pk)
            existing = locked_installment.gateway_charges.filter(
                status__in=[GatewayCharge.Status.PENDING, GatewayCharge.Status.RECEIVED,
                            GatewayCharge.Status.CONFIRMED, GatewayCharge.Status.OVERDUE]
            ).order_by('-created_at').first()
            if existing:
                return render(request, 'services/public/partials/charge_result.html', {'charge': existing})

            from pagamentos.views import _installment_charge_kwargs

            gw = AsaasGateway()
            charge_kwargs = _installment_charge_kwargs(locked_installment)

            charge_data = ChargeData(
                customer_name=client.name,
                customer_document=client_doc,
                customer_email=client_email,
                description=description,
                amount=installment.amount,
                due_date=installment.due_date,
                method=method,
                external_reference=str(installment.pk),
                **charge_kwargs,
            )
            result = gw.create_charge(charge_data, wallet_id=gateway_config.wallet_id)

            charge = GatewayCharge.objects.create(
                installment=installment,
                payment_method=selected_method,
                config=gateway_config,
                external_id=result.external_id,
                method=method,
                status=result.status,
                amount=result.amount,
                due_date=result.due_date,
                pix_qrcode=result.pix_qrcode,
                pix_copy_paste=result.pix_copy_paste,
                pix_expiration_date=result.pix_expiration_date,
                boleto_url=result.boleto_url,
                boleto_barcode=result.boleto_barcode,
                invoice_url=result.invoice_url,
                invoice_number=result.invoice_number,
                discount_type=charge_kwargs.get('discount_type') or '',
                discount_value=charge_kwargs.get('discount_value') or Decimal('0'),
                discount_due_days=charge_kwargs.get('discount_due_days') or 0,
            )
        return render(request, 'services/public/partials/charge_result.html', {'charge': charge})

    except Exception as exc:
        logger.exception('Erro ao gerar cobrança pública para billing #%s', billing.number)
        return _error(f'Não foi possível gerar a cobrança: {exc}')

