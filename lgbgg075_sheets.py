"""Native worked calculation and account-row extension for LGBGG075."""
from gspread.utils import rowcol_to_a1


def col(n):
    return rowcol_to_a1(1, n)[:-1]


def build(report):
    factors = report['factors']
    n, first = len(factors), 19
    last = first + n - 1
    exposure_row, header_row, cov_first = last + 5, last + 6, last + 7
    cov_last = cov_first + n - 1
    mask_first = cov_last + 3
    end_col = col(n + 1)
    masks = {group: mask_first + i for i, group in enumerate(report['product_order'])}
    rows = [
        ['LGBGG075 — EURIBOR, SONIA and ESTR VaR'],
        [f"Positions: {report['timestamp_ist']}"],
        ['One-day delta-normal VaR in USD. Rolling-slot log returns; roll pairs use the same dated contract.'],
        ['Metric', 'USD / value'],
        ['Portfolio volatility', f'=SQRT(SUM(K{first}:K{last}))'],
        ['VaR 95%', '=-1.645*B5'],
        ['VaR 99%', '=-2.326*B5'],
        ['Aligned daily returns', report['quality']['observations']],
        ['Return sample', report['quality']['sample_first_change'] + ' to ' + report['quality']['sample_last_change']],
        ['FX treatment', 'Fixed current EUR/GBP conversion to USD; FX-rate changes are not modelled.'],
        [],
        ['Product', 'Volatility USD/day', 'VaR 95% USD', 'VaR 99% USD'],
    ]
    for i, group in enumerate(report['product_order'], 13):
        rows.append([group, f'=SQRT(SUMIF($A${first}:$A${last},A{i},$L${first}:$L${last}))',
                     f'=-1.645*B{i}', f'=-2.326*B{i}'])
    rows.extend([[], ['Sensitivity = reference price × local point value ÷ local currency units per USD. Exposure = positions × sensitivity.'],
                 ['Product', 'Contract month', 'Current generic', 'Positions', 'Reference price',
                  'Local currency/price-point', 'Currency', 'Currency units/USD', 'USD sensitivity / contract',
                  'USD exposure', 'Portfolio variance contribution', 'Product variance contribution']])
    for i, f in enumerate(factors):
        r, cr = first + i, cov_first + i
        rows.append([f['product'], f['series'], f['generic_ric'], f['quantity'], f['reference_price'],
                     f['local_point_value'], f['currency'], f['units_per_usd'], f'=E{r}*F{r}/H{r}',
                     f'=D{r}*I{r}',
                     f'=J{r}*SUMPRODUCT($B${exposure_row}:${end_col}${exposure_row},B{cr}:{end_col}{cr})',
                     f'=J{r}*SUMPRODUCT($B${masks[f["product"]]}:${end_col}${masks[f["product"]]},B{cr}:{end_col}{cr})'])
    while len(rows) < exposure_row - 1:
        rows.append([])
    rows.append(['USD exposures', *[f'=J{first+i}' for i in range(n)]])
    labels = [f['generic_ric'] for f in factors]
    rows.append(['Log-return covariance', *labels])
    for label, values in zip(labels, report['log_covariance']):
        rows.append([label, *values])
    while len(rows) < mask_first - 1:
        rows.append([])
    for group in report['product_order']:
        rows.append([group + ' USD exposures', *[f'=J{first+i}' if f['product'] == group else 0
                                                for i, f in enumerate(factors)]])
    rows.extend([[], ['Product P&L correlation', *report['product_order']]])
    for label, values in zip(report['product_order'], report['product_correlation']):
        rows.append([label, *values])
    source = report['history_source']
    rows.extend([[], ['History', f"{source['database']}.{source['table']}"],
                 ['EURIBOR / SONIA run', source['base_run_id']], ['ESTR run', source['estr_run_id']],
                 ['Price fields', 'ESTR: SETTLE. EURIBOR and SONIA: TRDPRC_1.'],
                 ['History eligibility', '17 May 2023 onward. Latest 252 complete aligned daily returns. No additional gap filling during VaR.'],
                 ['ESTR mapping', 'Exchange-rule reconstruction; direct vendor generic roll dates could not be independently verified.'],
                 ['Reference prices', '; '.join(f"{g}: {min(f['reference_date'] for f in factors if f['product']==g)}" for g in report['product_order'])],
                 ['FX dates', '; '.join(f"{k}: {v['rate_date']}" for k, v in report['fx'].items())]])
    return rows, {'first': first, 'last': last, 'cov_first': cov_first, 'cov_last': cov_last, 'width': max(n + 1, 12)}


def extend(data, report):
    """Keep the FF/SOFR subtotal distinct from the full three-product account."""
    rows, _ = build(report)
    data['LGBGG075 Calculation'] = rows
    accounts = data['Accounts']
    accounts[0][6:9] = ['Included products VaR 95%', 'Included products VaR 99%', 'Included products volatility']
    accounts[0].extend([f'{group} VaR {level}%' for group in ('EURIBOR', 'SONIA', 'ESTR') for level in (95, 99)])
    for row in accounts[1:]:
        if row[1] == 'LGBGG075':
            row[:] = [report['account_id'], 'LGBGG075', 0, 0, 0, 0,
                      "='LGBGG075 Calculation'!B6", "='LGBGG075 Calculation'!B7", "='LGBGG075 Calculation'!B5",
                      report['diversification95'], 0, 0, 'n.a.',
                      'EURIBOR + SONIA + ESTR; USD; ' + str(report['quality']['observations']) + ' returns',
                      *[report['standalone'][g][f'var{level}'] for g in ('EURIBOR', 'SONIA', 'ESTR') for level in (95, 99)]]
        else:
            row.extend(['n.a.'] * 6)
    data['Summary'][0] = ['SELECTED ACCOUNTS — ONE-DAY VaR (USD)']
    data['Summary'][6][0] = 'FF/SOFR subtotal (other four accounts)'
    data['Summary'][7] = ['LGBGG075: EURIBOR + SONIA + ESTR', "='LGBGG075 Calculation'!B5",
                          "='LGBGG075 Calculation'!B6", "='LGBGG075 Calculation'!B7", '', 'Full futures account']
    data['Methodology'].extend([
        ['LGBGG075 scope', 'Full current futures account: EURIBOR, SONIA and ESTR. Other account rows remain FF/SOFR-only.'],
        ['LGBGG075 calculation', report['method']],
        ['LGBGG075 sample', f"{report['quality']['observations']} aligned returns, {report['quality']['sample_first_change']} to {report['quality']['sample_last_change']}"],
        ['LGBGG075 details', 'Positions, price-scaled exposures, covariance, product correlations and native VaR formulas are in LGBGG075 Calculation.'],
        ['FF/SOFR tabs', 'Account Breakdown, Positions, Risk Factors, Covariance and Correlation Matrix retain the FF/SOFR scope.'],
    ])
