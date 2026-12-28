// Cadastro rápido de fornecedor: o HTMX carrega e envia o formulário; aqui
// ficam a abertura do modal, PF/PJ, máscaras e a seleção do fornecedor.
(function () {
    const dialog = document.getElementById('supplier-quick-dialog');
    if (!dialog) return;
    const select = document.getElementById(dialog.dataset.supplierSelect);

    const masks = {
        cpf: (d) => d.slice(0, 11)
            .replace(/(\d{3})(\d)/, '$1.$2')
            .replace(/(\d{3})(\d)/, '$1.$2')
            .replace(/(\d{3})(\d{1,2})$/, '$1-$2'),
        cnpj: (d) => d.slice(0, 14)
            .replace(/(\d{2})(\d)/, '$1.$2')
            .replace(/(\d{3})(\d)/, '$1.$2')
            .replace(/(\d{3})(\d)/, '$1/$2')
            .replace(/(\d{4})(\d{1,2})$/, '$1-$2'),
        phone: (d) => d.slice(0, 11)
            .replace(/(\d{2})(\d)/, '($1) $2')
            .replace(d.length > 10 ? /(\d{5})(\d)/ : /(\d{4})(\d)/, '$1-$2'),
    };

    function toggleType() {
        const checked = dialog.querySelector('input[name="client_type"]:checked');
        dialog.querySelectorAll('[data-supplier-type]').forEach((el) => {
            el.hidden = !checked || el.dataset.supplierType !== checked.value;
        });
    }

    function selectSupplier(id, label) {
        let option = Array.from(select.options).find((o) => o.value === id);
        if (!option) {
            option = new Option(label, id);
            select.add(option);
        }
        select.value = id;
        select.dispatchEvent(new Event('change', { bubbles: true }));
        dialog.close();
        select.focus();
    }

    dialog.addEventListener('htmx:afterSwap', () => {
        toggleType();
        if (!dialog.open) dialog.showModal();
        const invalid = Array.from(dialog.querySelectorAll('p.text-red-600'))
            .map((p) => p.parentElement.querySelector('input.ui-input')).find(Boolean);
        (invalid || dialog.querySelector('input[name="name"]'))?.focus();
    });

    dialog.addEventListener('change', (e) => {
        if (e.target.name === 'client_type') toggleType();
    });

    dialog.addEventListener('input', (e) => {
        const mask = masks[e.target.name];
        if (mask) e.target.value = mask(e.target.value.replace(/\D/g, ''));
    });

    dialog.addEventListener('click', (e) => {
        const use = e.target.closest('[data-supplier-id]');
        if (use) selectSupplier(use.dataset.supplierId, use.dataset.supplierLabel);
    });

    document.body.addEventListener('supplierCreated', (e) => {
        selectSupplier(e.detail.id, e.detail.label);
        window.showToast?.('Fornecedor cadastrado e selecionado.', 'success');
    });

    ['htmx:responseError', 'htmx:sendError'].forEach((name) => {
        document.body.addEventListener(name, (e) => {
            if (e.detail.target === dialog) {
                window.showToast?.('Não foi possível concluir. Tente novamente.', 'error');
            }
        });
    });
})();
