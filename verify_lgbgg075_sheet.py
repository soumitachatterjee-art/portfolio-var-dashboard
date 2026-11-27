"""Read back LGBGG075's published values and native formulas."""
import json
from pathlib import Path
import numpy as np
from cross_product_sheets import connect

ROOT=Path(__file__).resolve().parent


def main():
    config=json.loads((ROOT/'cross_product_var.local.json').read_text(encoding='utf-8-sig'))
    report=json.loads((ROOT/'reports/cross_product/latest.json').read_text())['lgbgg075']
    sheet=connect(config['google_sheet_id'])['sheet']
    detail=sheet.worksheet('LGBGG075 Calculation')
    metrics=detail.get('B5:B7',value_render_option='UNFORMATTED_VALUE')
    expected=[report[k] for k in ('combined_volatility','combined_var95','combined_var99')]
    assert np.allclose(np.array(metrics,dtype=float).ravel(),expected,rtol=1e-9,atol=1e-6)
    products=detail.get('B13:D15',value_render_option='UNFORMATTED_VALUE')
    assert np.allclose(products,[[report['standalone'][g][k] for k in ('volatility','var95','var99')]
                                 for g in report['product_order']],rtol=1e-9,atol=1e-6)
    account_rows=sheet.worksheet('Accounts').get('A2:T20',value_render_option='UNFORMATTED_VALUE')
    names=[r[1] for r in account_rows if len(r)>1]
    assert names==config['account_names']
    gg=next(r for r in account_rows if r[1]=='LGBGG075')
    assert np.allclose(gg[6:9],[expected[1],expected[2],expected[0]],rtol=1e-9,atol=1e-6)
    assert np.allclose(gg[14:20],[report['standalone'][g][f'var{level}']
                                for g in ('EURIBOR','SONIA','ESTR') for level in (95,99)],rtol=1e-9)
    values=detail.get('A1:AZ180',value_render_option='UNFORMATTED_VALUE')
    errors=[v for row in values for v in row if isinstance(v,str) and v.startswith(('#REF!','#DIV/0!','#VALUE!','#N/A','#ERROR!','#NUM!','#NAME?'))]
    assert not errors,errors
    formulas=detail.get('B5:B7',value_render_option='FORMULA')
    assert all(r[0].startswith('=') for r in formulas)
    result={'status':'passed','account':'LGBGG075','sheet_url':sheet.url,
            'positions_timestamp_ist':report['timestamp_ist'],
            'var95':report['combined_var95'],'var99':report['combined_var99'],
            'observations':report['quality']['observations'],
            'account_names':names,'native_formula_errors':errors}
    (ROOT/'reports/selected_accounts/lgbgg075_sheet_verification.json').write_text(json.dumps(result,indent=2))
    print(json.dumps(result,indent=2))


if __name__=='__main__':main()
