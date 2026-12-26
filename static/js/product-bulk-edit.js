// Edição em massa de produtos: seleção, ações em lote e grade tipo planilha.
// O servidor valida e calcula tudo; aqui só há interação.
(function () {
    'use strict';

    const root = document.getElementById('bulk-edit');
    if (!root) return;
    const config = JSON.parse(document.getElementById('bulk-config').textContent);
    const $ = selector => root.querySelector(selector);
    const $$ = selector => Array.from(root.querySelectorAll(selector));
    const csrf = $('[name=csrfmiddlewaretoken]').value;
    const dialog = $('[data-dialog]');
    const errorBox = $('[data-errors]');
    const plural = (n, one, many) => `${n.toLocaleString('pt-BR')} ${n === 1 ? one : many}`;
    let leaving = false;
    let busy = false;

    // --- Seleção ---------------------------------------------------------
    const checks = $$('[data-check]');
    const checkPage = $('[data-check-page]');
    let allMatching = false;

    const selectedIds = () => checks.filter(c => c.checked).map(c => c.value);

    function renderSelection() {
        const onPage = selectedIds().length;
        const pageFull = checks.length > 0 && onPage === checks.length;
        const count = allMatching ? config.total : onPage;
        checkPage.checked = pageFull;
        checkPage.indeterminate = onPage > 0 && !pageFull;
        $('[data-selection-count]').textContent = count
            ? plural(count, 'produto selecionado', 'produtos selecionados')
            : 'Nenhum produto selecionado';
        $('[data-select-all]').classList.toggle('hidden', allMatching || !pageFull || config.total <= checks.length);
        $('[data-clear-selection]').classList.toggle('hidden', !count);
        $('[data-action-submit]').disabled = !count;
    }

    checks.forEach(c => c.addEventListener('change', () => { allMatching = false; renderSelection(); }));
    checkPage.addEventListener('change', () => {
        allMatching = false;
        checks.forEach(c => { c.checked = checkPage.checked; });
        renderSelection();
    });
    $('[data-select-all]').addEventListener('click', () => { allMatching = true; renderSelection(); });
    $('[data-clear-selection]').addEventListener('click', () => {
        allMatching = false;
        checks.forEach(c => { c.checked = false; });
        renderSelection();
    });

    // --- Ação em lote ----------------------------------------------------
    const fieldSelect = $('#a-field');
    const opSelect = $('#a-op');
    const valueInput = $('#a-value');
    const optionSelect = $('#a-option');

    function renderAction() {
        const field = config.fields[fieldSelect.value];
        const ops = ['set'];
        if (field.price) {
            ops.push(...config.priceOps.filter(op => op !== 'markup' || fieldSelect.value === 'default_unit_price'));
        }
        if (field.nullable) ops.push('clear');
        opSelect.replaceChildren(...ops.map(op => new Option(config.ops[op], op)));
        if (field.price) opSelect.value = 'inc_pct';
        optionSelect.replaceChildren(...(field.options || []).map(([v, l]) => new Option(l, v)));
        valueInput.value = '';
        renderOperation();
    }

    function renderOperation() {
        const field = config.fields[fieldSelect.value];
        const useOptions = Boolean(field.options);
        $('[data-value-wrap]').classList.toggle('hidden', opSelect.value === 'clear');
        $('[data-rounding-wrap]').classList.toggle('hidden', !config.priceOps.includes(opSelect.value));
        valueInput.classList.toggle('hidden', useOptions);
        optionSelect.classList.toggle('hidden', !useOptions);
    }

    fieldSelect.addEventListener('change', renderAction);
    opSelect.addEventListener('change', renderOperation);

    $('[data-action-form]').addEventListener('submit', event => {
        event.preventDefault();
        if (dirtyCells().length) {
            showErrors({ message: 'Há células alteradas na grade. Salve ou descarte antes de aplicar uma ação em lote.' });
            return;
        }
        const field = config.fields[fieldSelect.value];
        preview({
            mode: 'action',
            ids: allMatching ? [] : selectedIds(),
            all: allMatching,
            expected: config.total,
            query: config.query,
            action: {
                field: fieldSelect.value,
                op: opSelect.value,
                value: field.options ? optionSelect.value : valueInput.value,
                rounding: $('#a-rounding').value,
            },
        });
    });

    // --- Grade -----------------------------------------------------------
    const rows = $$('[data-row]');
    const cells = $$('[data-cell]');
    const columns = visibleColumns();

    function visibleColumns() {
        const names = [];
        cells.forEach(c => { if (!names.includes(c.dataset.cell)) names.push(c.dataset.cell); });
        return Object.keys(config.fields).filter(name => names.includes(name));
    }

    const cellAt = (rowIndex, name) => rows[rowIndex] && rows[rowIndex].querySelector(`[data-cell="${name}"]`);
    const isDirty = cell => cell.value !== cell.dataset.initial;
    const dirtyCells = () => cells.filter(isDirty);

    // Os selects chegam só com a opção atual; 50 linhas x centenas de
    // fornecedores deixariam a página pesada.
    function fillOptions(select) {
        if (select.dataset.filled) return;
        select.dataset.filled = '1';
        const field = config.fields[select.dataset.cell];
        const current = select.value;
        const known = new Set(field.options.map(([v]) => v));
        const options = field.options.map(([v, l]) => new Option(l, v));
        if (field.nullable) options.unshift(new Option('—', ''));
        else if (!known.has(current)) options.unshift(select.options[0]);
        select.replaceChildren(...options);
        select.value = current;
    }

    function refreshCell(cell) {
        cell.classList.toggle('is-dirty', isDirty(cell));
        cell.classList.remove('is-invalid');
        cell.removeAttribute('aria-invalid');
        cell.removeAttribute('title');
    }

    function renderDirty() {
        const count = dirtyCells().length;
        $('[data-dirty-bar]').classList.toggle('hidden', !count);
        $('[data-dirty-count]').textContent = plural(count, 'célula alterada', 'células alteradas');
    }

    function markInvalid(cell, message) {
        cell.classList.add('is-invalid');
        cell.setAttribute('aria-invalid', 'true');
        cell.title = message;
    }

    function pasteInto(cell, text) {
        if (cell.tagName !== 'SELECT') { cell.value = text; refreshCell(cell); return true; }
        fillOptions(cell);
        const wanted = text.toLocaleLowerCase('pt-BR');
        const match = Array.from(cell.options).find(o =>
            (wanted === '' ? o.value === '' : o.text.trim().toLocaleLowerCase('pt-BR') === wanted));
        if (!match) {
            refreshCell(cell);
            markInvalid(cell, `"${text}" não é uma opção deste campo.`);
            return false;
        }
        cell.value = match.value;
        refreshCell(cell);
        return true;
    }

    const grid = $('[data-grid]');
    grid.addEventListener('pointerdown', e => { if (e.target.matches('select[data-cell]')) fillOptions(e.target); });
    grid.addEventListener('focusin', e => {
        if (e.target.matches('select[data-cell]')) fillOptions(e.target);
        else if (e.target.matches('input[data-cell]')) e.target.select();
    });
    grid.addEventListener('input', e => {
        if (e.target.matches('[data-cell]')) { refreshCell(e.target); renderDirty(); }
    });

    grid.addEventListener('keydown', e => {
        const cell = e.target;
        if (!cell.matches('[data-cell]') || e.isComposing) return;
        const isInput = cell.tagName === 'INPUT';
        let step = 0;
        if (e.key === 'Enter') step = e.shiftKey ? -1 : 1;
        else if (isInput && e.key === 'ArrowDown') step = 1;
        else if (isInput && e.key === 'ArrowUp') step = -1;
        else if (e.key === 'Escape' && isDirty(cell)) {
            e.preventDefault();
            cell.value = cell.dataset.initial;
            refreshCell(cell);
            renderDirty();
            return;
        }
        if (!step) return;
        e.preventDefault();
        // Pula linhas em que a célula é somente leitura.
        for (let i = rows.indexOf(cell.closest('[data-row]')) + step; i >= 0 && i < rows.length; i += step) {
            const next = cellAt(i, cell.dataset.cell);
            if (next) { next.focus(); break; }
        }
    });

    grid.addEventListener('paste', e => {
        const start = e.target;
        if (!start.matches('[data-cell]')) return;
        const text = e.clipboardData.getData('text/plain').replace(/\r\n?/g, '\n').replace(/\n$/, '');
        const isBlock = /[\n\t]/.test(text);
        if (!isBlock && start.tagName === 'INPUT') return; // colagem comum
        e.preventDefault();
        const lines = text.split('\n').map(line => line.split('\t'));
        const firstRow = rows.indexOf(start.closest('[data-row]'));
        const firstColumn = columns.indexOf(start.dataset.cell);
        let ignored = 0, unmatched = 0;
        lines.forEach((values, r) => values.forEach((value, c) => {
            const cell = cellAt(firstRow + r, columns[firstColumn + c]);
            if (!cell) ignored += 1;
            else if (!pasteInto(cell, value.trim())) unmatched += 1;
        }));
        renderDirty();
        const notes = [];
        if (ignored) notes.push(plural(ignored, 'valor ficou de fora: não havia célula editável', 'valores ficaram de fora: não havia célula editável'));
        if (unmatched) notes.push(plural(unmatched, 'valor não corresponde a nenhuma opção', 'valores não correspondem a nenhuma opção'));
        if (notes.length) window.showToast(notes.join('. ') + '.', 'warning');
    });

    $('[data-discard]').addEventListener('click', () => {
        cells.forEach(cell => {
            if (isDirty(cell)) cell.value = cell.dataset.initial;
            refreshCell(cell);
        });
        renderDirty();
        hideErrors();
    });

    $('[data-review]').addEventListener('click', () => preview({
        mode: 'grid',
        cells: dirtyCells().map(cell => ({
            id: cell.closest('[data-row]').dataset.row,
            field: cell.dataset.cell,
            old: cell.dataset.old,
            new: cell.value,
        })),
    }));

    window.addEventListener('beforeunload', e => {
        if (!leaving && dirtyCells().length) e.preventDefault();
    });

    // --- Servidor --------------------------------------------------------
    function hideErrors() {
        errorBox.classList.add('hidden');
        errorBox.replaceChildren();
    }

    function showErrors(data) {
        const title = document.createElement('p');
        title.className = 'font-semibold';
        title.textContent = data.message;
        errorBox.replaceChildren(title);
        const errors = data.errors || [];
        if (errors.length) {
            const list = document.createElement('ul');
            list.className = 'mt-2 list-disc space-y-1 pl-5';
            errors.forEach(error => {
                const item = document.createElement('li');
                item.textContent = `${error.product} — ${error.label}: ${error.message}`;
                list.append(item);
                const row = rows.find(r => r.dataset.row === error.product_id);
                const cell = row && row.querySelector(`[data-cell="${error.field}"]`);
                if (cell) markInvalid(cell, error.message);
            });
            errorBox.append(list);
        }
        errorBox.classList.remove('hidden');
        errorBox.focus({ preventScroll: true });
        errorBox.scrollIntoView({ block: 'center' });
    }

    async function post(url, payload) {
        if (busy) return null;
        busy = true;
        root.setAttribute('aria-busy', 'true');
        try {
            const response = await fetch(url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf },
                body: JSON.stringify(payload || {}),
            });
            const isJson = (response.headers.get('content-type') || '').includes('application/json');
            if (!isJson) return { ok: false, data: { message: 'Não foi possível concluir. Sua sessão pode ter expirado; entre novamente em outra aba e repita.' } };
            return { ok: response.ok, data: await response.json() };
        } catch (error) {
            return { ok: false, data: { message: 'Sem conexão com o servidor. Suas alterações continuam na tela; tente de novo.' } };
        } finally {
            busy = false;
            root.removeAttribute('aria-busy');
        }
    }

    async function preview(payload) {
        hideErrors();
        const result = await post(root.dataset.previewUrl, payload);
        if (!result) return;
        if (!result.ok) { showErrors(result.data); return; }
        dialog.innerHTML = result.data.html;
        dialog.showModal();
    }

    dialog.addEventListener('click', async event => {
        if (event.target.closest('[data-bulk-close]')) { dialog.close(); return; }
        const button = event.target.closest('[data-bulk-apply]');
        if (!button) return;
        button.disabled = true;
        button.textContent = 'Salvando…';
        const result = await post(button.dataset.bulkApply);
        if (result && result.ok) {
            leaving = true;
            window.location.reload();
            return;
        }
        dialog.close();
        if (result) showErrors(result.data);
    });

    renderAction();
    renderSelection();
    renderDirty();
})();
