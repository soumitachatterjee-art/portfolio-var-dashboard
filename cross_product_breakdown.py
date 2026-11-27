"""Formula-driven worked example for a current dual-product account."""
from gspread.utils import rowcol_to_a1


def build(report):
    grouped = {}
    for p in report['positions']:
        grouped.setdefault(p['account_id'], []).append(p)
    eligible = [a for a in report['accounts'] if {p['product'] for p in grouped[a['account_id']]} == {'FF', 'SOFR3'}]
    if report.get('requested_account_names'):
        eligible=[a for a in eligible if a['account_name'] in report['requested_account_names']]
    if not eligible:
        raise ValueError('No account currently holds both products for the worked example')
    preferred='LGBEE200' if report.get('requested_account_names') else 'LGBGG210'
    account = next((a for a in eligible if a['account_name'] == preferred), min(eligible, key=lambda a: len(grouped[a['account_id']])))
    positions = sorted(grouped[account['account_id']], key=lambda p: (p['product'], p['generic_ric']))
    n = len(positions)
    nf = sum(p['product'] == 'FF' for p in positions)
    indices = [next(i for i, f in enumerate(report['factors']) if (f['product'], f['generic_ric']) == (p['product'], p['generic_ric'])) for p in positions]
    factors = [report['factors'][i] for i in indices]
    detail = [
        [f"ACCOUNT {account['account_name']} ({account['account_id']}) | INTER-PRODUCT VaR"],
        [f"Positions: {report['timestamp_ist']} | History through {report['quality']['sample_last_change']} | {len(report['observations'])} observations"],
        ['STEP 1: POSITIONS AND EXPOSURES'],
        ['Product', 'Contract month', 'Current generic', 'Positions', '$/bp per contract', 'Log-return exposure d ($)', 'FF covariance x d', 'SOFR covariance x d', 'Variance contribution ($ squared)', 'Reference close', 'Close date'],
    ]
    for i, p in enumerate(positions):
        r = i+5
        detail.append([p['product'], p['series'], p['generic_ric'], p['quantity'], p['price_bpv'], f'=D{r}*E{r}*100*J{r}',
                       '', '', f'=F{r}*SUM(G{r}:H{r})', factors[i]['reference_price'], factors[i]['reference_date']])
    detail += [[], ['STEP 3: COMBINE THE TWO PRODUCTS'],
               ['Metric', 'Fed Funds', 'SOFR 3 Months', 'Combined', 'Formula / explanation']]
    metric_row = len(detail)+1
    dv, variance, cross, cross2, vol, z95, z99, v95, v99, div, corr = range(metric_row, metric_row+11)
    detail += [
        ['Net exposure ($/bp)', f'=SUMPRODUCT(D5:D{4+nf},E5:E{4+nf})', f'=SUMPRODUCT(D{5+nf}:D{4+n},E{5+nf}:E{4+n})', f'=SUM(B{dv}:C{dv})', 'Contracts x the product-specific $/bp'],
        ['Portfolio variance ($ squared)', f'=SUMPRODUCT(F5:F{4+nf},G5:G{4+nf})', f'=SUMPRODUCT(F{5+nf}:F{4+n},H{5+nf}:H{4+n})', f'=SUM(B{variance}:C{variance})+D{cross2}', 'Combined = FF variance + SOFR variance + 2 x cross covariance'],
        ['FF / SOFR P&L covariance ($ squared)', '', '', f'=SUMPRODUCT(F5:F{4+nf},H5:H{4+nf})', 'Negative covariance reduces combined variance'],
        ['Cross-product term ($ squared)', '', '', f'=2*D{cross}', '2 x covariance of the two product P&Ls'],
        ['Volatility ($/day)', f'=SQRT(B{variance})', f'=SQRT(C{variance})', f'=SQRT(D{variance})', 'Square root of portfolio variance'],
        ['Z-score @95%', 1.645, '', '', 'Standard Normal 95% one-sided quantile (rounded)'],
        ['Z-score @99%', 2.326, '', '', 'Standard Normal 99% one-sided quantile (rounded)'],
        ['VaR @95% ($)', f'=-$B${z95}*B{vol}', f'=-$B${z95}*C{vol}', f'=-$B${z95}*D{vol}', '-1.645 x volatility'],
        ['VaR @99% ($)', f'=-$B${z99}*B{vol}', f'=-$B${z99}*C{vol}', f'=-$B${z99}*D{vol}', '-2.326 x volatility'],
        ['Diversification benefit @95% ($)', '', '', f'=ABS(B{v95})+ABS(C{v95})-ABS(D{v95})', 'Standalone loss magnitudes less combined loss magnitude'],
        ['FF / SOFR P&L correlation', '', '', f'=IF(OR(B{vol}=0,C{vol}=0),"n.a.",D{cross}/(B{vol}*C{vol}))', 'Cross covariance / (FF volatility x SOFR volatility)'],
        [], ['INTERPRETATION'],
        [f'="95% one-day modelled loss threshold: "&TEXT(ABS(D{v95}),"$#,##0.00")&" (model tail probability shown by confidence level)."'],
        [f'="99% one-day modelled loss threshold: "&TEXT(ABS(D{v99}),"$#,##0.00")&" (model tail probability shown by confidence level)."'],
        ['Dollar units: $/bp is converted once to $/price-point. SOFR 25 x 100 = 2500; Fed Funds 41.67 x 100 = 4167. No further scaling is applied.'],
        ['Log return = LN(today close / previous same-expiry close). Exposure d = contracts x reference close x 100 x $/bp; variance = d-transpose x log-return covariance x d.'],
        ['Step 2 is below: log-return covariance links to the full Covariance tab. Columns G/H show each covariance block times exposure.'],
    ]
    main_end = len(detail)
    detail += [[], ['STEP 2: LOG-RETURN COVARIANCE (decimal returns squared)'],
               ['Current generic', *[p['generic_ric'] for p in positions]]]
    cov_header = len(detail)
    cov_first = cov_header + 1
    for i, p in enumerate(positions):
        formulas = []
        for j in range(n):
            source = rowcol_to_a1(indices[i]+2, indices[j]+2)
            formulas.append(f"='Covariance'!{source}")
        detail.append([p['generic_ric'], *formulas])
        cov_col = rowcol_to_a1(1, i+2).rstrip('0123456789')
        detail[i+4][6] = f'=SUMPRODUCT({cov_col}{cov_first}:{cov_col}{cov_first+nf-1},$F$5:$F${4+nf})'
        detail[i+4][7] = f'=SUMPRODUCT({cov_col}{cov_first+nf}:{cov_col}{cov_first+n-1},$F${5+nf}:$F${4+n})'
    detail += [[], ['Source: Covariance tab contains sample covariance of same-contract log price returns. Reference closes are the latest saved prices for the held expiries; dollar P&L uses a first-order log-return approximation.']]
    return {'Account Breakdown': detail}, {
        'account': account, 'n': n, 'nf': nf, 'main_end': main_end,
        'cov_header': cov_header, 'cov_first': cov_first,
        'metric_row': metric_row, 'variance': variance, 'vol': vol, 'v95': v95, 'v99': v99,
        'z95': z95, 'z99': z99, 'corr': corr}



def style_requests(data, layout, sheets):
    navy = {'red': .08, 'green': .17, 'blue': .28}
    white = {'red': 1, 'green': 1, 'blue': 1}
    requests = []
    for title in ('Account Breakdown',):
        sid = sheets[title]['sheetId']
        width = max(11, layout['n']+1)
        def cell(r1, r2, c1, c2, fmt):
            requests.append({'repeatCell': {'range': {'sheetId':sid, 'startRowIndex':r1-1,'endRowIndex':r2,'startColumnIndex':c1-1,'endColumnIndex':c2}, 'cell': {'userEnteredFormat':fmt}, 'fields':','.join('userEnteredFormat.'+k for k in fmt)}})
        def height(r1,r2,pixels):
            requests.append({'updateDimensionProperties':{'range':{'sheetId':sid,'dimension':'ROWS','startIndex':r1-1,'endIndex':r2},'properties':{'pixelSize':pixels},'fields':'pixelSize'}})
        requests.append({'unmergeCells': {'range': {'sheetId':sid}}})
        cell(1,len(data[title]),1,width,{'wrapStrategy':'WRAP'})
        height(1,len(data[title]),30)
        requests.append({'updateSheetProperties':{'properties':{'sheetId':sid,'gridProperties':{'frozenRowCount':4}},'fields':'gridProperties.frozenRowCount'}})
        for r in (1,2,3):
            requests.append({'mergeCells':{'range':{'sheetId':sid,'startRowIndex':r-1,'endRowIndex':r,'endColumnIndex':width},'mergeType':'MERGE_ALL'}})
        cell(1,1,1,width,{'backgroundColor':navy,'textFormat':{'bold':True,'foregroundColor':white,'fontSize':14}})
        height(1,1,40)
        cell(3,4,1,width,{'backgroundColor':navy,'textFormat':{'bold':True,'foregroundColor':white}})
        height(4,4,48)
        if title == 'Account Breakdown':
            for col,pixels in enumerate((310,150,150,150,300,180,160,160,190,150,150)):
                requests.append({'updateDimensionProperties':{'range':{'sheetId':sid,'dimension':'COLUMNS','startIndex':col,'endIndex':col+1},'properties':{'pixelSize':pixels},'fields':'pixelSize'}})
            cell(5,4+layout['n'],4,4,{'numberFormat':{'type':'NUMBER','pattern':'#,##0'}})
            cell(5,4+layout['n'],5,6,{'numberFormat':{'type':'NUMBER','pattern':'$#,##0.00;($#,##0.00);"-"'}})
            cell(5,4+layout['n'],7,9,{'numberFormat':{'type':'NUMBER','pattern':'#,##0.0000;(#,##0.0000);"-"'}})
            cell(layout['metric_row'],layout['corr'],2,4,{'numberFormat':{'type':'NUMBER','pattern':'$#,##0.00;($#,##0.00);"-"'}})
            cell(layout['variance'],layout['variance']+2,2,4,{'numberFormat':{'type':'NUMBER','pattern':'#,##0.0000;(#,##0.0000);"-"'}})
            for r in (layout['z95'],layout['z99'],layout['corr']):
                cell(r,r,2,4,{'numberFormat':{'type':'NUMBER','pattern':'0.000'}})
            for r in (layout['metric_row']-2,layout['metric_row']-1):
                cell(r,r,1,9,{'backgroundColor':navy,'textFormat':{'bold':True,'foregroundColor':white}})
            for r in (layout['v95'],layout['v99']):
                cell(r,r,1,5,{'backgroundColor':{'red':.86,'green':.94,'blue':.96},'textFormat':{'bold':True}})
            for r in range(layout['corr']+2, layout['main_end']+1):
                requests.append({'mergeCells':{'range':{'sheetId':sid,'startRowIndex':r-1,'endRowIndex':r,'endColumnIndex':width},'mergeType':'MERGE_ALL'}})
        cell(5,4+layout['n'],10,10,{'numberFormat':{'type':'NUMBER','pattern':'0.0000'}})
        h = layout['cov_header']
        requests.append({'mergeCells':{'range':{'sheetId':sid,'startRowIndex':h-2,'endRowIndex':h-1,'endColumnIndex':width},'mergeType':'MERGE_ALL'}})
        cell(h-1,h,1,width,{'backgroundColor':navy,'textFormat':{'bold':True,'foregroundColor':white}})
        cell(layout['cov_first'],layout['cov_first']+layout['n']-1,2,layout['n']+1,{'numberFormat':{'type':'NUMBER','pattern':'0.0000000000'}})
        last = len(data[title])
        requests.append({'mergeCells':{'range':{'sheetId':sid,'startRowIndex':last-1,'endRowIndex':last,'endColumnIndex':width},'mergeType':'MERGE_ALL'}})
        height(last,last,44)
    return requests
