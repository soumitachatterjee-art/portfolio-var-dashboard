"""Read-only check of both existing Sheets after the database-source switch."""
import json
from pathlib import Path
import gspread
from google.oauth2.service_account import Credentials
from var_config import GOOGLE_CREDENTIALS_FILE,GOOGLE_SHEET_ID


def main():
    root=Path(__file__).resolve().parent
    expected_run=json.loads((root/'historical_var.local.json').read_text())['history_run_id']
    cross=json.loads((root/'cross_product_var.local.json').read_text())['google_sheet_id']
    client=gspread.authorize(Credentials.from_service_account_file(GOOGLE_CREDENTIALS_FILE,
        scopes=['https://www.googleapis.com/auth/spreadsheets']))
    errors={'#REF!','#VALUE!','#DIV/0!','#NUM!','#NAME?','#ERROR!','#N/A'}
    results=[]
    for key in (GOOGLE_SHEET_ID,cross):
        sheet=client.open_by_key(key)
        ranges=[f"'{w.title}'!A1:AZ{max(250,w.row_count)}" for w in sheet.worksheets()]
        data=sheet.values_batch_get(ranges,params={'valueRenderOption':'UNFORMATTED_VALUE'})
        values=[v for block in data['valueRanges'] for row in block.get('values',[]) for v in row]
        found=[v for v in values if isinstance(v,str) and v in errors]
        if found:raise ValueError(f'{sheet.title}: formula errors {found}')
        if not any('daily_closes_refinitiv' in str(v) for v in values):raise ValueError('New history source not shown')
        if not any(expected_run in str(v) for v in values):raise ValueError('Wrong history run in published sheet')
        results.append({'sheet':sheet.title,'url':sheet.url,'formula_errors':[],
                        'history_table':'daily_closes_refinitiv','history_run_id':expected_run})
    output=root/'reports/cross_product/writer_verification.json'
    output.write_text(json.dumps(results,indent=2),encoding='utf-8')
    print(json.dumps(results,indent=2))


if __name__=='__main__':main()
