/* Taxa cobrada do cliente por método de pagamento — apenas exibição.
   Espelha services/payment_fees.customer_fees; o servidor sempre recalcula. */
(() => {
    const toCents = value => Math.round((Number(value) || 0) * 100);
    // Percentual com 2 casas: conta em inteiros, arredondando meio centavo para cima.
    const percentOf = (cents, percent) => Math.floor((cents * toCents(percent) + 5000) / 10000);

    // parts: [{id, percent, fixed, base}] -> [taxa em reais]. O fixo entra uma vez por método.
    function calculate(parts, {charged = [], waive = false} = {}) {
        const seen = new Set(charged.map(String));
        return parts.map(({id, percent, fixed, base}) => {
            const cents = toCents(base);
            if (waive || !id || cents <= 0) return 0;
            let fee = percentOf(cents, percent);
            if (!seen.has(String(id)) && toCents(percent) + toCents(fixed) > 0) {
                fee += toCents(fixed);
                seen.add(String(id));
            }
            return fee / 100;
        });
    }

    // Espelha apply_receipt_fees: quem paga com o método previsto usa a taxa já gravada.
    function receipt(quote, parts, {waive = false} = {}) {
        if (!quote.adjustable) return parts.map(() => 0);
        const base = toCents(quote.base), planned = toCents(quote.planned_fee);
        let open = base, left = planned;
        const fees = calculate(parts, {charged: quote.fixed_charged, waive});
        return parts.map((part, index) => {
            const value = toCents(part.base);
            let fee = fees[index];
            if (quote.planned_method && String(part.id) === String(quote.planned_method)) {
                const share = value >= open ? left : Math.min(Math.floor((2 * planned * value + base) / (2 * base)), left);
                left -= share;
                fee = waive ? 0 : share / 100;
            }
            open -= value;
            return fee;
        });
    }

    // Lê a taxa publicada em data-fee-percent/data-fee-fixed na opção escolhida.
    function fromOption(option, base) {
        return {
            id: option?.value || '', base,
            percent: option?.dataset.feePercent || 0, fixed: option?.dataset.feeFixed || 0,
        };
    }

    window.CustomerFee = {calculate, receipt, fromOption};
})();
