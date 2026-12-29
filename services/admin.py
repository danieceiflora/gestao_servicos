from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from core.formatting import format_money_br
from .models import (
    User, Client, ClientPhone, ClientEmail, Property,
    ProfessionalRole, Professional, WorkSchedule, WorkScheduleDay,
    ServiceOrder, ServiceItem, ServiceMedia, ServiceOrderTeam,
    ServiceOrderTask, Product, ProductCategory, ServiceCategory, Service,
    ServiceChecklistItem, TaskChecklistResponse, ChecklistTemplate,
    ChecklistResponseMedia, Sale, SaleItem, Supplier, PaymentMethod, SalePayment,
    FinancialCategory, BankAccount, Expense, ExpenseInstallment, ExpenseAttachment,
    RecurrenceRule, FinanceSettings, Billing, Installment,
    PurchaseInvoice, PurchaseInvoiceItem, CashRegister, CashSession, CashMovement, CashClosingCount,
)
from .utils.bom import refresh_composite_costs

admin.site.register(CashRegister)
admin.site.register(CashSession)
admin.site.register(CashMovement)
admin.site.register(CashClosingCount)


@admin.register(PaymentMethod)
class PaymentMethodAdmin(admin.ModelAdmin):
    list_display = ['descricao', 'tipo_provedor', 'tarifa_porcentagem', 'tarifa_fixa', 'ativo']
    list_filter = ['tipo_provedor', 'ativo']
    search_fields = ['descricao']


@admin.register(SalePayment)
class SalePaymentAdmin(admin.ModelAdmin):
    list_display = ['id', 'metodo_pagamento', 'valor_bruto', 'data_pagamento', 'venda', 'os']
    list_filter = ['metodo_pagamento', 'data_pagamento']
    readonly_fields = ['data_pagamento']


@admin.register(ProductCategory)
class ProductCategoryAdmin(admin.ModelAdmin):
    list_display = ['name']
    search_fields = ['name']


@admin.register(ServiceCategory)
class ServiceCategoryAdmin(admin.ModelAdmin):
    list_display = ['name']
    search_fields = ['name']


class ServiceChecklistItemInline(admin.TabularInline):
    model = ServiceChecklistItem
    extra = 1
    fields = ['name', 'description', 'evidence_type', 'is_required', 'is_active', 'order']


@admin.register(ChecklistTemplate)
class ChecklistTemplateAdmin(admin.ModelAdmin):
    list_display = ['name', 'is_active', 'created_at']
    list_filter = ['is_active']
    search_fields = ['name', 'description']
    inlines = [ServiceChecklistItemInline]


@admin.register(Service)
class ServiceAdmin(admin.ModelAdmin):
    list_display = ['name', 'category', 'checklist_template', 'base_price', 'is_active']
    list_filter = ['is_active', 'category', 'checklist_template']
    search_fields = ['name', 'description']
    inlines = [ServiceChecklistItemInline]


class ChecklistResponseMediaInline(admin.TabularInline):
    model = ChecklistResponseMedia
    extra = 0


@admin.register(TaskChecklistResponse)
class TaskChecklistResponseAdmin(admin.ModelAdmin):
    list_display = ['item', 'task', 'completed', 'updated_at']
    list_filter = ['completed', 'item__service', 'item__template']
    search_fields = ['task__service_order__number', 'item__name']
    inlines = [ChecklistResponseMediaInline]


@admin.register(Supplier)
class SupplierAdmin(admin.ModelAdmin):
    list_display = ['display_name', 'document', 'is_active', 'created_at']
    list_filter = ['client_type', 'is_active']
    search_fields = ['name', 'trade_name', 'cpf', 'cnpj']


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ['name', 'code', 'supplier', 'unit_type', 'default_unit_price', 'is_active']
    list_filter = ['is_active', 'unit_type', 'supplier']
    search_fields = ['name', 'code']

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        refresh_composite_costs([obj.pk])

class PurchaseInvoiceItemInline(admin.TabularInline):
    model = PurchaseInvoiceItem
    extra = 0


@admin.register(PurchaseInvoice)
class PurchaseInvoiceAdmin(admin.ModelAdmin):
    list_display = ['__str__', 'supplier', 'issue_date', 'status', 'total_value']
    list_filter = ['status', 'supplier']
    search_fields = ['number', 'access_key', 'supplier__name', 'supplier__trade_name']
    inlines = [PurchaseInvoiceItemInline]


@admin.register(User)
class CustomUserAdmin(UserAdmin):
    fieldsets = UserAdmin.fieldsets + (
        ('Informações Adicionais', {'fields': ('role', 'cpf', 'phone')}),
    )
    list_display = ['username', 'email', 'role', 'is_staff']

class ClientPhoneInline(admin.TabularInline):
    model = ClientPhone
    extra = 1

class ClientEmailInline(admin.TabularInline):
    model = ClientEmail
    extra = 1

@admin.register(Client)
class ClientAdmin(admin.ModelAdmin):
    list_display = ['name', 'cpf', 'created_at']
    search_fields = ['name', 'cpf']
    inlines = [ClientPhoneInline, ClientEmailInline]

@admin.register(Property)
class PropertyAdmin(admin.ModelAdmin):
    list_display = ['address', 'number', 'neighborhood', 'city', 'client']
    list_filter = ['classification', 'city']
    search_fields = ['address', 'client__name']

@admin.register(ProfessionalRole)
class ProfessionalRoleAdmin(admin.ModelAdmin):
    list_display = ['name', 'commission_rate_display']

    def commission_rate_display(self, obj):
        return f"{obj.commission_rate}%"
    commission_rate_display.short_description = "Comissão"

class WorkScheduleDayInline(admin.TabularInline):
    model = WorkScheduleDay
    extra = 7

@admin.register(WorkSchedule)
class WorkScheduleAdmin(admin.ModelAdmin):
    list_display = ['name']
    search_fields = ['name']
    inlines = [WorkScheduleDayInline]

@admin.register(Professional)
class ProfessionalAdmin(admin.ModelAdmin):
    list_display = ['name', 'cpf', 'phone', 'base_salary_display', 'work_schedule', 'is_active']
    list_filter = ['is_active', 'roles', 'work_schedule']
    search_fields = ['name', 'cpf', 'city']
    filter_horizontal = ['roles']
    fieldsets = (
        ('Dados Básicos', {
            'fields': ('user', 'name', 'cpf', 'phone', 'email', 'is_active')
        }),
        ('Endereço', {
            'fields': (('cep', 'state'), 'address', ('number', 'complement'), 'neighborhood', 'city')
        }),
        ('Financeiro e Escala', {
            'fields': ('base_salary', 'roles', 'work_schedule')
        }),
    )

    def base_salary_display(self, obj):
        return format_money_br(obj.base_salary, include_symbol=True)
    base_salary_display.short_description = "Salário Base"

class ServiceItemInline(admin.TabularInline):
    model = ServiceItem
    extra = 1

class ServiceMediaInline(admin.TabularInline):
    model = ServiceMedia
    extra = 0

class ServiceOrderTeamInline(admin.TabularInline):
    model = ServiceOrderTeam
    extra = 1
    autocomplete_fields = ['professional']

class ServiceOrderTaskInline(admin.TabularInline):
    model = ServiceOrderTask
    extra = 1
    show_change_link = True
    fields = ['task_type', 'status', 'scheduled_at']

@admin.register(ServiceOrderTask)
class ServiceOrderTaskAdmin(admin.ModelAdmin):
    list_display = ['task_type', 'service_order', 'status', 'scheduled_at']
    list_filter = ['task_type', 'status']
    inlines = [ServiceOrderTeamInline, ServiceMediaInline]

@admin.register(ServiceOrder)
class ServiceOrderAdmin(admin.ModelAdmin):
    list_display = ['id_short', 'client_name', 'service_type', 'status', 'is_recurrent', 'total_value_display', 'created_at']
    list_filter = ['service_type', 'status', 'is_recurrent', 'created_at']
    search_fields = ['number', 'client_property__client__name']
    inlines = [ServiceOrderTaskInline, ServiceItemInline]

    def id_short(self, obj):
        return f"#{obj.number}"
    id_short.short_description = "ID"

    def client_name(self, obj):
        return obj.client_property.client.name
    client_name.short_description = "Cliente"

    def total_value_display(self, obj):
        return format_money_br(obj.total_value, include_symbol=True)
    total_value_display.short_description = "Valor Total"


class SaleItemInline(admin.TabularInline):
    model = SaleItem
    extra = 1

@admin.register(Sale)
class SaleAdmin(admin.ModelAdmin):
    list_display = ['uuid_short', 'client', 'user', 'status', 'total_amount', 'created_at']
    list_filter = ['status', 'payment_method', 'created_at']
    search_fields = ['uuid', 'client__name', 'user__username']
    inlines = [SaleItemInline]

    def uuid_short(self, obj):
        return str(obj.uuid.hex)[:8]
    uuid_short.short_description = "ID"

class FinancialSubcategoryInline(admin.TabularInline):
    model = FinancialCategory
    fk_name = 'parent'
    fields = ['name']
    extra = 1
    verbose_name = 'Subcategoria'
    verbose_name_plural = 'Subcategorias'


@admin.register(FinancialCategory)
class FinancialCategoryAdmin(admin.ModelAdmin):
    list_display = ['name', 'parent', 'category_type']
    list_filter = ['category_type', 'parent']
    list_select_related = ['parent']
    search_fields = ['name', 'parent__name']
    inlines = [FinancialSubcategoryInline]

    def get_inline_instances(self, request, obj=None):
        if obj is None or obj.parent_id:
            return []
        return super().get_inline_instances(request, obj)

    def get_readonly_fields(self, request, obj=None):
        if obj is not None and obj.parent_id:
            return ['category_type']
        return super().get_readonly_fields(request, obj)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'parent':
            kwargs['queryset'] = FinancialCategory.objects.filter(parent__isnull=True).order_by('name')
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(BankAccount)
class BankAccountAdmin(admin.ModelAdmin):
    list_display = ['name', 'initial_balance']
    search_fields = ['name']


class ExpenseInstallmentInline(admin.TabularInline):
    model = ExpenseInstallment
    extra = 1

class ExpenseAttachmentInline(admin.TabularInline):
    model = ExpenseAttachment
    extra = 1

@admin.register(Expense)
class ExpenseAdmin(admin.ModelAdmin):
    list_display = ['description', 'supplier', 'category', 'total_amount', 'issue_date', 'is_recurrent']
    list_filter = ['is_recurrent', 'category', 'issue_date']
    search_fields = ['description', 'supplier__name']
    inlines = [ExpenseInstallmentInline, ExpenseAttachmentInline]

@admin.register(ExpenseInstallment)
class ExpenseInstallmentAdmin(admin.ModelAdmin):
    list_display = ['expense', 'installment_number', 'amount', 'due_date', 'status', 'payment_date']
    list_filter = ['status', 'due_date', 'payment_method']
    search_fields = ['expense__description']


@admin.register(RecurrenceRule)
class RecurrenceRuleAdmin(admin.ModelAdmin):
    list_display = ['description', 'supplier', 'amount', 'frequency', 'start_date', 'end_date', 'is_active']
    list_filter = ['frequency', 'is_active']
    search_fields = ['description', 'supplier__name']
    readonly_fields = ['created_at', 'updated_at']


@admin.register(FinanceSettings)
class FinanceSettingsAdmin(admin.ModelAdmin):
    list_display = ['days_before_generation', 'updated_at']


# --- Contas a Receber ---

class InstallmentInline(admin.TabularInline):
    model = Installment
    extra = 0
    fields = ['installment_number', 'due_date', 'amount', 'payment_method', 'status', 'paid_at']
    readonly_fields = ['paid_at']
    show_change_link = True


@admin.register(Billing)
class BillingAdmin(admin.ModelAdmin):
    list_display = ['number', 'client', 'total_amount', 'discount', 'status', 'created_at']
    list_filter = ['status', 'created_at']
    search_fields = ['number', 'client__name', 'client__cpf']
    readonly_fields = ['created_at', 'updated_at']
    inlines = [InstallmentInline]
    fieldsets = (
        ('Cobrança', {
            'fields': ('client', 'sale', 'service_order', 'total_amount', 'discount', 'status'),
        }),
        ('Datas', {
            'fields': ('created_at', 'updated_at'),
        }),
    )


@admin.register(Installment)
class InstallmentAdmin(admin.ModelAdmin):
    list_display = ['billing', 'installment_number', 'due_date', 'amount', 'status', 'payment_method', 'paid_at']
    list_filter = ['status', 'due_date', 'payment_method']
    search_fields = ['billing__number', 'billing__client__name']
    readonly_fields = ['paid_at']
    autocomplete_fields = ['billing']
