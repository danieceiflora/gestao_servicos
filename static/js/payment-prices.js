/* Painel "Preços por pagamento" — somente consulta, nada é gravado.
   Em /produtos o servidor calcula (HTMX); no carrinho, CustomerFee faz a prévia. */
(() => {
    const dialog = document.getElementById('payment-prices-dialog');
    const body = document.getElementById('payment-prices-body');
    const copyButton = document.getElementById('payment-prices-copy');
    const rowTemplate = document.getElementById('payment-price-row-template');
    const brl = value => value.toLocaleString('pt-BR', {style: 'currency', currency: 'BRL'}).replace(/\u00a0/g, ' ');

    function message(text) {
        const p = document.createElement('p');
        p.className = 'text-sm text-slate-500';
        p.textContent = text;
        body.replaceChildren(p);
        refreshCopy();
    }

    function refreshCopy() {
        copyButton.textContent = 'Copiar';
        copyButton.disabled = !body.querySelector('[data-price-row]');
    }

    function row(name, total, fee) {
        const node = rowTemplate.content.firstElementChild.cloneNode(true);
        node.querySelector('[data-price-name]').textContent = name;
        node.querySelector('[data-price-total]').textContent = brl(total);
        node.querySelector('[data-price-fee]').textContent = fee ? `Inclui taxa de ${brl(fee)}` : '';
        return node;
    }

    // Total do carrinho sem taxa, já com desconto e acréscimo.
    function openCart(total) {
        const base = Math.round((Number(total) || 0) * 100) / 100;
        dialog.showModal();
        if (base <= 0) return message('Adicione itens para ver os preços.');
        const options = [...dialog.querySelectorAll('[data-price-method]')].map(({value, dataset}) => ({
            name: dataset.name,
            fee: window.CustomerFee.calculate([{id: value, percent: dataset.percent, fixed: dataset.fixed, base}])[0],
        }));
        if (!options.length) return message('Nenhum método de pagamento ativo.');
        const result = document.createElement('div');
        result.className = 'space-y-2';
        result.dataset.copyTitle = 'Total do orçamento';
        const free = options.filter(option => !option.fee).map(option => option.name);
        if (free.length) result.append(row(free.join(', '), base, 0));
        options.filter(option => option.fee).forEach(({name, fee}) => result.append(row(name, base + fee, fee)));
        body.replaceChildren(result);
        refreshCopy();
    }

    function openProduct() {
        message('Carregando…');
        dialog.showModal();
    }

    async function copyText(text) {
        try {
            await navigator.clipboard.writeText(text);
            return true;
        } catch {
            // Sem HTTPS não há clipboard; o campo precisa estar dentro do dialog para receber foco.
            const area = document.createElement('textarea');
            area.value = text;
            dialog.append(area);
            area.select();
            const copied = document.execCommand('copy');
            area.remove();
            return copied;
        }
    }

    copyButton.addEventListener('click', async () => {
        const lines = [...body.querySelectorAll('[data-price-row]')].map(node =>
            `${node.querySelector('[data-price-name]').textContent.trim()}: ${node.querySelector('[data-price-total]').textContent.trim()}`);
        const title = body.querySelector('[data-copy-title]')?.dataset.copyTitle;
        const copied = await copyText([title, ...lines].filter(Boolean).join('\n'));
        copyButton.textContent = copied ? 'Copiado!' : 'Não foi possível copiar';
    });
    dialog.querySelector('[data-close-payment-prices]').addEventListener('click', () => dialog.close());
    dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
    document.body.addEventListener('htmx:afterSettle', () => { if (dialog.open) refreshCopy(); });
    ['htmx:responseError', 'htmx:sendError'].forEach(name => document.body.addEventListener(name, event => {
        if (dialog.contains(event.detail.target)) message('Não foi possível carregar os preços. Feche e tente novamente.');
    }));

    window.PaymentPrices = {openCart, openProduct};
})();
