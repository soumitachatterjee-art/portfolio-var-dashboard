"""Live Fed Funds-only report using the same verified database history as joint VaR."""
import argparse,hashlib,json,time
from pathlib import Path
import numpy as np
from cross_product_var import ROOT,load_reference,load_positions,calculate,now_ist
from var_history import load_history
from var_config import GOOGLE_SHEET_ID,GOOGLE_SHEET_TAB,GOOGLE_CREDENTIALS_FILE

OUTPUT=ROOT/'reports/fed_funds'
CONFIG={'lookback_observations':252,'minimum_observations':60}


def tables(report,reference):
    q=report['quality'];source=q['history_source'];factors=report['factors']
    data={GOOGLE_SHEET_TAB:[['Account ID','Account Name','Positions (net)','Total DV01 ($/bp)',
                            'Portfolio Volatility ($/day)','VaR @ 95%','VaR @ 99%','Timestamp']]}
    for account in report['accounts']:
        positions=[p for p in report['positions'] if p['account_id']==account['account_id']]
        data[GOOGLE_SHEET_TAB].append([account['account_id'],account['account_name'],sum(p['quantity'] for p in positions),
            account['ff_price_bpv'],account['combined_volatility'],account['combined_var95'],account['combined_var99'],report['timestamp_ist']])
    covariance=np.asarray(report['log_covariance']);std=np.sqrt(np.maximum(np.diag(covariance),0))
    labels=[f['generic_ric'] for f in factors]
    data['Correlation Matrix']=[['Daily log returns',*labels]]+[[label,*[float(covariance[i,j]/(std[i]*std[j])) if std[i] and std[j] else 'n.a.' for j in range(len(labels))]] for i,label in enumerate(labels)]
    data['Volatility']=[['Contract','Daily log-return std dev','One-contract P&L volatility ($/day)','Reference close','Close date']]
    for i,f in enumerate(factors):data['Volatility'].append([f['generic_ric'],float(std[i]),f['one_contract_daily_volatility'],f['reference_price'],f['reference_date']])
    data['C-Slot Mapping']=[['Current generic','Product series','Actual expiry']]
    expiry={r['Instrument']:r['EXPIR_DATE'][:10] for r in reference['provider_rows']}
    for series,ric in reference['mapping']['FF'].items():data['C-Slot Mapping'].append([ric,series,expiry[ric]])
    data['Notes']=[['Parameter','Value'],['Historical database',source['database']],['Historical table',source['table']],
        ['Historical run',source['run_id']],['Price field','Unadjusted daily TRDPRC_1'],['Observation types',str(source['counts'])],
        ['Historical prices','Provider actuals plus marked spread estimates; old forward/backfills are excluded'],
        ['Observations',q['observations']],['Requested observations',252],['First sampled return',q['sample_first_change']],
        ['Latest sampled return',q['sample_last_change']],['Gaps','Missing consecutive-weekday same-expiry prices are excluded; no additional filling'],
        ['Roll handling','Stored provider expiry dates match the same physical contract across rolling slots'],
        ['Log return','LN(today price / previous-weekday price of the same dated contract)'],
        ['Exposure d ($)','Positions x reference close x 4167 (price-point value)'],
        ['Units','41.67 $/bp x 100 = 4167 $/price-point, converted once; no further VaR scaling'],
        ['Variance','d transpose x sample log-return covariance x d'],['Volatility','Square root of variance'],
        ['VaR 95%','-1.645 x volatility'],['VaR 99%','-2.326 x volatility'],
        ['Positions source','stellarrisk.positions_current; open_position; futures, nondeleted, nonaggregator'],
        ['Cross-sheet comparison','FF-only uses its own complete sample; the joint report uses dates available for both products, so standalone FF values can differ'],
        ['Spreadsheet scope','Fed Funds only; other account products are excluded'],['Positions timestamp',report['timestamp_ist']]]
    selected=next((a for a in report['accounts'] if a['account_name']=='LGBGG210'),report['accounts'][0])
    positions=[p for p in report['positions'] if p['account_id']==selected['account_id']]
    indices=[next(i for i,f in enumerate(factors) if f['generic_ric']==p['generic_ric']) for p in positions]
    detail=[[f"ACCOUNT {selected['account_name']} | FED FUNDS VaR"],
            [f"Database: {source['table']} | {q['observations']} observations | through {q['sample_last_change']}"],
            ['STEP 1: POSITIONS AND EXPOSURES'],
            ['Contract month','Current generic','Positions','$/bp','Reference close','Exposure d ($)','Covariance x d','Variance contribution']]
    n=len(positions);metric=6+n
    # Covariance is deliberately below the worked calculation, linked by formulas.
    cov_header=metric+13;cov_first=cov_header+1
    from gspread.utils import rowcol_to_a1
    for i,(p,index) in enumerate(zip(positions,indices)):
        r=i+5;f=factors[index];col=rowcol_to_a1(1,i+2).rstrip('0123456789')
        detail.append([p['series'],p['generic_ric'],p['quantity'],p['price_bpv'],f['reference_price'],
                       f'=C{r}*D{r}*100*E{r}',f'=SUMPRODUCT({col}{cov_first}:{col}{cov_first+n-1},$F$5:$F${n+4})',f'=F{r}*G{r}'])
    detail += [[],['SUMMARY METRICS','Value','Formula / explanation'],
               ['Net DV01 ($/bp)',f'=SUMPRODUCT(C5:C{n+4},D5:D{n+4})','Positions x 41.67'],
               ['Portfolio variance',f'=SUM(H5:H{n+4})','d transpose x covariance x d'],
               ['Portfolio volatility',f'=SQRT(B{metric+2})','Square root of variance'],
               ['Z-score 95%',1.645],['Z-score 99%',2.326],
               ['VaR 95%',f'=-B{metric+4}*B{metric+3}'],['VaR 99%',f'=-B{metric+5}*B{metric+3}'],
               ['Source run',source['run_id']],['Reference closes','Latest saved price for each held physical expiry'],
               ['Interpretation','One-day modelled loss thresholds; estimates depend on the available historical sample'],
               [],['STEP 2: LOG-RETURN COVARIANCE'],['Current generic',*[p['generic_ric'] for p in positions]]]
    # Resolve locations from the actual layout, avoiding assumptions about row counts.
    actual_header=len(detail)
    if actual_header!=cov_header:raise ValueError('Worked-example row layout mismatch')
    for index,p in zip(indices,positions):detail.append([p['generic_ric'],*[float(covariance[index,j]) for j in indices]])
    data['LGBGG210 Breakdown']=detail
    return data,{'selected':selected,'var95_row':metric+6,'var99_row':metric+7,'position_count':n,'cov_header':cov_header}


def publish(report,reference):
    import gspread
    from google.oauth2.service_account import Credentials
    client=gspread.authorize(Credentials.from_service_account_file(GOOGLE_CREDENTIALS_FILE,scopes=['https://www.googleapis.com/auth/spreadsheets']))
    sheet=client.open_by_key(GOOGLE_SHEET_ID);data,layout=tables(report,reference)
    OUTPUT.mkdir(parents=True,exist_ok=True)
    stamp=now_ist().strftime('%Y%m%dT%H%M%S')
    backup=OUTPUT/'before_database_switch.json'
    if not backup.exists():
        backup.write_text(json.dumps({w.title:w.get(value_render_option='FORMULA') for w in sheet.worksheets()},indent=2),encoding='utf-8')
    existing={w.title:w for w in sheet.worksheets()};requests=[]
    for title,rows in data.items():
        width=max(len(r) for r in rows)
        if title not in existing:existing[title]=sheet.add_worksheet(title,rows=max(100,len(rows)+10),cols=max(10,width))
        w=existing[title]
        if w.row_count<len(rows)+2 or w.col_count<width:w.resize(rows=max(w.row_count,len(rows)+2),cols=max(w.col_count,width))
        requests.append({'unmergeCells':{'range':{'sheetId':w.id}}})
    sheet.batch_update({'requests':requests})
    sheet.values_batch_clear({'ranges':[f"'{title}'!A:AZ" for title in data]})
    from gspread.utils import rowcol_to_a1
    formulas=[];values=[]
    for title,rows in data.items():
        raw=[]
        for r,row in enumerate(rows,1):
            cells=[]
            for col,value in enumerate(row,1):
                if isinstance(value,str) and value.startswith('='):
                    formulas.append({'range':f"'{title}'!{rowcol_to_a1(r,col)}",'values':[[value]]});cells.append('')
                else:cells.append(value)
            raw.append(cells)
        values.append({'range':f"'{title}'!A1",'values':raw})
    sheet.values_batch_update({'valueInputOption':'RAW','data':values})
    sheet.values_batch_update({'valueInputOption':'USER_ENTERED','data':formulas})
    navy={'red':.08,'green':.17,'blue':.28};white={'red':1,'green':1,'blue':1};style=[]
    for title,rows in data.items():
        w=existing[title];width=max(len(r) for r in rows);detail=title=='LGBGG210 Breakdown'
        style += [{'repeatCell':{'range':{'sheetId':w.id},'cell':{'userEnteredFormat':{'textFormat':{'fontFamily':'Arial','fontSize':10},'verticalAlignment':'MIDDLE','wrapStrategy':'WRAP'}},'fields':'userEnteredFormat'}},
                  {'updateSheetProperties':{'properties':{'sheetId':w.id,'gridProperties':{'frozenRowCount':4 if detail else 1,'hideGridlines':True}},'fields':'gridProperties.frozenRowCount,gridProperties.hideGridlines'}},
                  {'updateDimensionProperties':{'range':{'sheetId':w.id,'dimension':'COLUMNS','endIndex':width},'properties':{'pixelSize':150},'fields':'pixelSize'}}]
        headers=[1,3,4,layout['cov_header']-1,layout['cov_header']] if detail else [1]
        for r in headers:style.append({'repeatCell':{'range':{'sheetId':w.id,'startRowIndex':r-1,'endRowIndex':r,'endColumnIndex':width},'cell':{'userEnteredFormat':{'backgroundColor':navy,'textFormat':{'bold':True,'foregroundColor':white}}},'fields':'userEnteredFormat.backgroundColor,userEnteredFormat.textFormat'}})
        if title=='Correlation Matrix':
            style.append({'repeatCell':{'range':{'sheetId':w.id,'startRowIndex':1,'startColumnIndex':1},'cell':{'userEnteredFormat':{'numberFormat':{'type':'NUMBER','pattern':'0.000'}}},'fields':'userEnteredFormat.numberFormat'}})
        if title==GOOGLE_SHEET_TAB:
            style.append({'repeatCell':{'range':{'sheetId':w.id,'startRowIndex':1,'startColumnIndex':3,'endColumnIndex':7},'cell':{'userEnteredFormat':{'numberFormat':{'type':'NUMBER','pattern':'$#,##0.00;($#,##0.00);"-"'}}},'fields':'userEnteredFormat.numberFormat'}})
        if title=='Notes':style.append({'updateDimensionProperties':{'range':{'sheetId':w.id,'dimension':'COLUMNS','startIndex':1,'endIndex':2},'properties':{'pixelSize':850},'fields':'pixelSize'}})
    sheet.batch_update({'requests':style})
    actual=existing[GOOGLE_SHEET_TAB].get('F2:G'+str(len(data[GOOGLE_SHEET_TAB])),value_render_option='UNFORMATTED_VALUE')
    expected=[[a['combined_var95'],a['combined_var99']] for a in report['accounts']]
    if not np.allclose(np.array(actual,dtype=float),expected,rtol=1e-9,atol=1e-6):raise ValueError('Published account VaR differs from calculated values')
    detail=existing['LGBGG210 Breakdown'].get(f"B{layout['var95_row']}:B{layout['var99_row']}",value_render_option='UNFORMATTED_VALUE')
    if not np.allclose(np.asarray(detail,dtype=float).ravel(),[layout['selected']['combined_var95'],layout['selected']['combined_var99']],rtol=1e-9,atol=1e-6):raise ValueError('Worked-example formulas failed reconciliation')
    return sheet.url


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--once',action='store_true');parser.add_argument('--dry-run',action='store_true')
    args=parser.parse_args();history=None;loaded=last_publish=0;last_hash=None
    OUTPUT.mkdir(parents=True,exist_ok=True)
    while True:
        try:
            reference=load_reference();positions=load_positions(reference,groups={'FF'})
            current=time.monotonic();key=hashlib.sha256(json.dumps(positions,sort_keys=True).encode()).hexdigest()
            if history is None or current-loaded>=3600:history=load_history(groups=('FF',));loaded=current;last_hash=None
            if last_hash!=key or current-last_publish>=60:
                report=calculate(positions,history,CONFIG)
                # Validate the worked layout before touching Sheets.
                tables(report,reference)
                (OUTPUT/'latest.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
                if not args.dry_run:print('Published '+publish(report,reference),flush=True)
                print(json.dumps({'timestamp':report['timestamp_ist'],'accounts':len(report['accounts']),'quality':report['quality'],'aggregate':report['aggregate']},indent=2),flush=True)
                last_hash=key;last_publish=current
            if args.once or args.dry_run:break
            time.sleep(30)
        except KeyboardInterrupt:break
        except Exception as exc:
            if args.once or args.dry_run:raise
            print(f'[{now_ist().isoformat()}] ERROR {type(exc).__name__}: {exc}',flush=True);time.sleep(30)


if __name__=='__main__':main()
