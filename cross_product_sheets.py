"""Publish the joint report only to the explicitly configured separate sheet."""

from datetime import date
import math

import gspread
from google.oauth2.service_account import Credentials
import numpy as np

from var_config import GOOGLE_CREDENTIALS_FILE, GOOGLE_SHEET_ID


_CACHE = {}
USD = '$#,##0.00;($#,##0.00);"-"'
USD2 = '$#,##0.00;($#,##0.00);"-"'
NAVY = {"red": 0.08, "green": 0.17, "blue": 0.28}
WHITE = {"red": 1, "green": 1, "blue": 1}


def sheet_date(text):
    return (date.fromisoformat(text) - date(1899, 12, 30)).days


def clean(value):
    if value is None:
        return "n.a."
    if isinstance(value, float) and not math.isfinite(value):
        return "n.a."
    return value


def tables(report):
    a, q = report["aggregate"], report["quality"]
    summary = [
        ["FED FUNDS + SOFR 3M | ONE-DAY VaR"],
        [f"Positions: {report['timestamp_ist']} | {q['observations']} observations | History through {q['sample_last_change']}"],
        [],
        ["Portfolio", "Volatility / day", "VaR 95% (USD)", "VaR 99% (USD)", "Net $ / price bp", "Estimate"],
        ["Fed Funds", a["ff_volatility"], a["ff_var95"], a["ff_var99"], a["ff_price_bpv"], "Standalone"],
        ["SOFR 3 Months", a["sofr_volatility"], a["sofr_var95"], a["sofr_var99"], a["sofr_price_bpv"], "Standalone"],
        ["Combined portfolio", a["combined_volatility"], a["combined_var95"], a["combined_var99"],
         a["ff_price_bpv"] + a["sofr_price_bpv"], "Includes cross-product covariance"],
        [],
        ["Accounts", q["accounts"], "Risk factors", q["risk_factors"]],
        ["FF / SOFR P&L correlation", a["product_pnl_correlation"]],
        ["Diversification benefit @95%", a["diversification95"]],
        [f"Cleaned-data estimate. Historical sample is {q['history_age_calendar_days']} calendar days behind current positions."],
        ["Dollar VaR: $/bp converted once to $/price-point. FF 41.67 x 100 = 4167 | SOFR 25 x 100 = 2500."],
    ]
    source=q.get('history_source',{})
    summary[11]=[f"Uses {q['observations']} complete joint observations (target 252). Missing paired prices excluded; history is {q['history_age_calendar_days']} calendar days behind positions."]
    summary += [[f"History source: {source.get('database','')}.{source.get('table','')} | run {source.get('run_id','')}"]]
    accounts = [["Account ID", "Account name", "FF VaR 95%", "FF VaR 99%", "SOFR VaR 95%", "SOFR VaR 99%", "Combined VaR 95%",
                 "Combined VaR 99%", "Combined volatility", "Diversification @95%", "FF net $/bp", "SOFR net $/bp", "FF/SOFR P&L corr.", "Coverage"]]
    by_name={row['account_name']:row for row in report['accounts']}
    requested=report.get('requested_account_names') or list(by_name)
    for name in requested:
        row=by_name.get(name)
        if row is None:
            account_id=report.get('account_registry',{}).get(name,'')
            accounts.append([account_id,name,*([None]*11),'No FF/SOFR positions; other products excluded' if account_id else 'Account not found'])
            continue
        accounts.append([row[key] for key in ["account_id", "account_name", "ff_var95", "ff_var99", "sofr_var95", "sofr_var99",
            "combined_var95", "combined_var99", "combined_volatility", "diversification95",
            "ff_price_bpv", "sofr_price_bpv", "product_pnl_correlation"]]+['FF/SOFR positions only'])
    if report.get('requested_account_names'):
        summary[8]=['Accounts with FF/SOFR positions',q['accounts'],'Requested accounts',len(requested),'Risk factors',q['risk_factors']]
        summary[1][0]+=' | Selected accounts only; other products excluded'
    from cross_product_breakdown import build
    detail, _ = build(report)
    positions = [["Account ID", "Account name", "Product", "Actual contract month", "Current generic",
                  "Positions", "$ / bp per contract", "Net $ / price bp"]]
    for p in report["positions"]:
        positions.append([p["account_id"], p["account_name"], p["product"], p["series"],
                          p["generic_ric"], p["quantity"], p["price_bpv"], p["quantity"] * p["price_bpv"]])
    factors = [["Product", "Current generic", "Current contract month", "$ / bp per contract", "Positions", "One-contract daily P&L volatility", "Reference close", "Close date", "Historical source generic"]]
    for f in report["factors"]:
        factors.append([f["product"], f["generic_ric"], f["series"], f["price_bpv"], f["net_position"], f["one_contract_daily_volatility"], f["reference_price"], f["reference_date"], f["reference_ric"]])
    labels = [f["generic_ric"] for f in report["factors"]]
    cov = np.asarray(report["log_covariance"])
    covariance = [["Log returns squared", *labels]] + [[label, *row.tolist()] for label, row in zip(labels, cov)]
    std = np.sqrt(np.maximum(np.diag(cov), 0))
    correlation = [["Daily log price returns", *labels]]
    for i, label in enumerate(labels):
        correlation.append([label, *[float(cov[i,j] / (std[i]*std[j])) if std[i] and std[j] else None for j in range(len(labels))]])
    methodology = [["Parameter / source", "Definition / value"],
        ["Scope", report["scope"]], ["Model", report["method"]],
        ["Log price return", "LN(close today / same dated contract close on previous weekday); decimal units"],
        ["Approximate dollar P&L", "Positions x reference close x 100 x $/bp x log return"],
        ["Reference close", "Latest saved close for the held physical expiry, using its historical generic slot; price and date shown in Risk Factors"],
        ["Fed Funds $ per bp", 41.67], ["SOFR 3 Months $ per bp", 25.0],
        ["Dollar-unit conversion", "Convert $/bp to $/price-point once: 41.67 x 100 = 4167 FF; 25 x 100 = 2500 SOFR. No further scaling after volatility or VaR."],
        ["Covariance", "Sample covariance (n-1 denominator) of aligned daily log price returns"],
        ["Portfolio volatility", "sqrt(d-transpose x log-return covariance x d); d = contracts x reference close x 100 x $/bp"],
        ["VaR 95%", "-1.645 x volatility"], ["VaR 99%", "-2.326 x volatility"],
        ["Joint calculation", "Both products use the same dates and joint covariance; standalone VaRs are not added"],
        ["Roll treatment", "Compare the same physical expiry on both dates; previous generic slot may differ"],
        ["Contract identity mapping", "Historical expiry dates stored with the new Refinitiv observations; both prices must refer to the same dated contract"],
        ["Sampling", "Latest complete joint observations; missing paired prices excluded; no extra price filling during VaR calculation"],
        ["Cross-sheet comparison", "Fed Funds-only uses its own complete sample; joint FF/SOFR uses dates available for both, so standalone FF values can differ between sheets"],
        ["Historical price source", f"{source.get('database','')}.{source.get('table','')} | run {source.get('run_id','')}"],
        ["Source observations", str(source.get('counts',{}))],
        ["Price field", "Unadjusted daily TRDPRC_1; provider actuals plus explicitly marked spread estimates"],
        ["Positions source", "stellarrisk.positions_current; current futures, nondeleted and nonaggregator; verified STS aliases included"],
        ["Cleaning basis", "Fresh provider observations and supported same-expiry neighbouring spreads; legacy forward/backfills are excluded"],
        ["Worked example", "Account Breakdown links log-return covariance and uses price-scaled dollar exposures; it reconciles to the same dollar risk model"],
        ["Fed Funds contract reference", "https://www.cmegroup.com/education/articles-and-reports/using-fed-fund-futures-to-trade-the-fomc-decisions"],
        ["SOFR contract reference", "https://www.cmegroup.com/education/articles-and-reports/understanding-sofr-futures"],
        ["Log-return reference", "MSCI RiskMetrics Technical Document: https://www.msci.com/documents/10199/5915b101-4206-4ba0-aee2-3449d5c7e95a"]]
    data = {"Summary": summary, "Accounts": accounts, **detail, "Positions": positions, "Risk Factors": factors,
            "Covariance": covariance, "Correlation Matrix": correlation, "Methodology": methodology}
    if report.get('lgbgg075'):
        from lgbgg075_sheets import extend
        extend(data,report['lgbgg075'])
    return {title: [[clean(value) for value in row] for row in values] for title, values in data.items()}



def connect(sheet_id):
    if not sheet_id or sheet_id == GOOGLE_SHEET_ID:
        raise ValueError("A separate spreadsheet ID is required; the existing Fed Funds destination is protected")
    if sheet_id not in _CACHE:
        credentials = Credentials.from_service_account_file(GOOGLE_CREDENTIALS_FILE,
            scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"])
        _CACHE[sheet_id] = {"sheet": gspread.authorize(credentials).open_by_key(sheet_id), "formatted": False}
    return _CACHE[sheet_id]


def publish(report, sheet_id):
    cache = connect(sheet_id)
    sheet, data = cache["sheet"], tables(report)
    metadata = sheet.fetch_sheet_metadata()
    existing = {item["properties"]["title"]: item["properties"] for item in metadata["sheets"]}
    from cross_product_breakdown import build, style_requests
    _, layout = build(report)
    shape = (layout['account']['account_id'], layout['n'], len(data['Account Breakdown']),
             len(report.get('lgbgg075',{}).get('factors',[])))
    if cache.get('shape') != shape:
        cache['formatted'] = False
    requests = []
    # Clear old layout merges before writing: a previously merged footer may
    # otherwise swallow covariance cells when the account gains a position.
    if not cache['formatted'] and 'Account Breakdown' in existing:
        requests.append({'unmergeCells': {'range': {'sheetId': existing['Account Breakdown']['sheetId']}}})
    if not cache['formatted'] and 'LGBGG075 Calculation' in existing:
        requests.append({'unmergeCells': {'range': {'sheetId': existing['LGBGG075 Calculation']['sheetId']}}})
    if "Summary" not in existing and "Sheet1" in existing:
        starter = sheet.worksheet("Sheet1")
        if not any(value for row in starter.get("A1:Z10") for value in row):
            props = existing.pop("Sheet1")
            props["title"] = "Summary"
            existing["Summary"] = props
            requests.append({"updateSheetProperties": {"properties": {"sheetId": props["sheetId"], "title": "Summary"}, "fields": "title"}})
    for title in ("Calibration", "Quality", "Calculation Inputs"):
        if title in existing:
            requests.append({"deleteSheet": {"sheetId": existing[title]["sheetId"]}})
    next_id = max(props["sheetId"] for props in existing.values()) + 1
    for title, values in data.items():
        rows, cols = max(100, len(values) + 10), max(10, max(len(row) for row in values))
        if title not in existing:
            props = {"sheetId": next_id, "title": title, "gridProperties": {"rowCount": rows, "columnCount": cols}}
            next_id += 1
            existing[title] = props
            requests.append({"addSheet": {"properties": props}})
        else:
            props = existing[title]
            requests.append({"updateSheetProperties": {"properties": {"sheetId": props["sheetId"],
                "gridProperties": {"rowCount": max(rows, props["gridProperties"]["rowCount"]),
                                   "columnCount": max(cols, props["gridProperties"]["columnCount"])}},
                "fields": "gridProperties.rowCount,gridProperties.columnCount"}})
    if requests:
        sheet.batch_update({"requests": requests})
    from pathlib import Path
    import json
    backup=Path(__file__).resolve().parent/'reports/cross_product/before_database_switch.json'
    if not backup.exists():
        backup.parent.mkdir(parents=True,exist_ok=True)
        backup.write_text(json.dumps({w.title:w.get(value_render_option='FORMULA') for w in sheet.worksheets()},indent=2),encoding='utf-8')
    sheet.values_batch_clear({"ranges": [f"'{title}'!A:AZ" for title in data]})
    from gspread.utils import rowcol_to_a1
    formula_cells = []
    raw_data = []
    for title, values in data.items():
        raw_rows = []
        for r, row in enumerate(values, 1):
            raw_row = []
            for c, value in enumerate(row, 1):
                if isinstance(value, str) and value.startswith("="):
                    formula_cells.append({"range": f"'{title}'!{rowcol_to_a1(r,c)}", "values": [[value]]})
                    raw_row.append("")
                else:
                    raw_row.append(value)
            raw_rows.append(raw_row)
        raw_data.append({"range": f"'{title}'!A1", "values": raw_rows})
    sheet.values_batch_update({"valueInputOption": "RAW", "data": raw_data})
    sheet.values_batch_update({"valueInputOption": "USER_ENTERED", "data": formula_cells})
    if not cache["formatted"]:
        style = []
        for title, values in data.items():
            sid = existing[title]["sheetId"]
            width = max(len(row) for row in values)
            header = 3 if title == "Summary" else 0
            style += [
                {"updateSheetProperties": {"properties": {"sheetId": sid, "gridProperties": {
                    "frozenRowCount": header + 1, "frozenColumnCount": 1 if title in ("Calibration", "Covariance", "Correlation Matrix") else 0,
                    "hideGridlines": True}}, "fields": "gridProperties.frozenRowCount,gridProperties.frozenColumnCount,gridProperties.hideGridlines"}},
                {"repeatCell": {"range": {"sheetId": sid}, "cell": {"userEnteredFormat": {
                    "textFormat": {"fontFamily": "Arial", "fontSize": 10}, "verticalAlignment": "MIDDLE"}}, "fields": "userEnteredFormat"}},
                {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": header, "endRowIndex": header + 1,
                    "endColumnIndex": width}, "cell": {"userEnteredFormat": {"backgroundColor": NAVY,
                    "textFormat": {"foregroundColor": WHITE, "bold": True}, "wrapStrategy": "WRAP"}}, "fields": "userEnteredFormat"}},
                {"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "ROWS", "startIndex": header, "endIndex": header + 1},
                    "properties": {"pixelSize": 42}, "fields": "pixelSize"}},
                {"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "COLUMNS", "endIndex": width},
                    "properties": {"pixelSize": 145}, "fields": "pixelSize"}},
            ]
            if title in ("Methodology", "Quality"):
                style += [
                    {"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "COLUMNS", "endIndex": 1}, "properties": {"pixelSize": 280}, "fields": "pixelSize"}},
                    {"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": 1, "endIndex": 2}, "properties": {"pixelSize": 800}, "fields": "pixelSize"}},
                    {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 1, "endRowIndex": len(values), "endColumnIndex": 2}, "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP"}}, "fields": "userEnteredFormat.wrapStrategy"}},
                    {"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "ROWS", "startIndex": 1, "endIndex": len(values)}, "properties": {"pixelSize": 38}, "fields": "pixelSize"}},
                ]
            numeric_start = {"Summary": 1, "Accounts": 2, "Positions": 6, "Risk Factors": 3, "Calibration": 2,
                             "Covariance": 1, "Correlation Matrix": 1}.get(title)
            if numeric_start is not None:
                end_col = {"Summary": 5, "Accounts": 12, "Risk Factors": 7}.get(title, width)
                pattern = "0.000" if title == "Correlation Matrix" else "0.0000000000" if title == "Covariance" else USD2 if title in ("Positions", "Risk Factors", "Calibration") else USD
                style.append({"repeatCell": {"range": {"sheetId": sid, "startRowIndex": header + 1,
                    "endRowIndex": 7 if title == "Summary" else len(values), "startColumnIndex": numeric_start, "endColumnIndex": end_col},
                    "cell": {"userEnteredFormat": {"numberFormat": {"type": "NUMBER", "pattern": pattern}}}, "fields": "userEnteredFormat.numberFormat"}})
            if title == "Calibration":
                style.append({"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 1, "endRowIndex": len(values), "endColumnIndex": 2},
                    "cell": {"userEnteredFormat": {"numberFormat": {"type": "DATE", "pattern": "dd-mmm-yyyy"}}}, "fields": "userEnteredFormat.numberFormat"}})
            if title == "Accounts":
                if report.get('lgbgg075'):
                    style.append({'repeatCell':{'range':{'sheetId':sid,'startRowIndex':1,'startColumnIndex':14,'endColumnIndex':20},'cell':{'userEnteredFormat':{'numberFormat':{'type':'NUMBER','pattern':USD}}},'fields':'userEnteredFormat.numberFormat'}})
                style.append({"updateDimensionProperties":{"range":{"sheetId":sid,"dimension":"COLUMNS","startIndex":13,"endIndex":14},"properties":{"pixelSize":350},"fields":"pixelSize"}})
                style.append({"repeatCell":{"range":{"sheetId":sid,"startColumnIndex":13,"endColumnIndex":14},"cell":{"userEnteredFormat":{"wrapStrategy":"WRAP"}},"fields":"userEnteredFormat.wrapStrategy"}})
                style.append({"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 1, "startColumnIndex": 12, "endColumnIndex": 13},
                    "cell": {"userEnteredFormat": {"numberFormat": {"type": "NUMBER", "pattern": "0.000"}}}, "fields": "userEnteredFormat.numberFormat"}})
            if title == "Risk Factors":
                style.append({"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 1, "startColumnIndex": 4, "endColumnIndex": 5},
                    "cell": {"userEnteredFormat": {"numberFormat": {"type": "NUMBER", "pattern": "#,##0"}}}, "fields": "userEnteredFormat.numberFormat"}})
        sid = existing["Summary"]["sheetId"]
        for row in [0, 1, 11, 12]:
            style.append({"mergeCells": {"range": {"sheetId": sid, "startRowIndex": row, "endRowIndex": row + 1, "endColumnIndex": 6}, "mergeType": "MERGE_ALL"}})
        style += [
            {"repeatCell": {"range": {"sheetId": sid, "endRowIndex": 2, "endColumnIndex": 6}, "cell": {"userEnteredFormat": {"backgroundColor": NAVY, "textFormat": {"foregroundColor": WHITE, "bold": True, "fontSize": 12}}}, "fields": "userEnteredFormat"}},
            {"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "COLUMNS", "endIndex": 1}, "properties": {"pixelSize": 240}, "fields": "pixelSize"}},
            {"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": 5, "endIndex": 6}, "properties": {"pixelSize": 270}, "fields": "pixelSize"}},
            {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 6, "endRowIndex": 7, "endColumnIndex": 6}, "cell": {"userEnteredFormat": {"backgroundColor": {"red": 0.86, "green": 0.94, "blue": 0.96}, "textFormat": {"bold": True}}}, "fields": "userEnteredFormat.backgroundColor,userEnteredFormat.textFormat"}},
            {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 9, "endRowIndex": 10, "startColumnIndex": 1, "endColumnIndex": 2}, "cell": {"userEnteredFormat": {"numberFormat": {"type": "NUMBER", "pattern": "0.000"}}}, "fields": "userEnteredFormat.numberFormat"}},
            {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 10, "endRowIndex": 11, "startColumnIndex": 1, "endColumnIndex": 2}, "cell": {"userEnteredFormat": {"numberFormat": {"type": "NUMBER", "pattern": USD}}}, "fields": "userEnteredFormat.numberFormat"}},
        ]
        chart_exists = any(item.get("charts") for item in metadata["sheets"] if item["properties"]["title"] in ("Summary", "Sheet1"))
        if chart_exists:
            for item in metadata["sheets"]:
                if item["properties"]["title"] == "Summary":
                    for chart in item.get("charts", []):
                        spec = dict(chart["spec"])
                        spec["title"] = "One-day VaR | USD"
                        style.append({"updateChartSpec": {"chartId": chart["chartId"], "spec": spec}})
        if not chart_exists:
            style.append({"addChart": {"chart": {"spec": {"title": "One-day VaR — USD (negative = loss)", "basicChart": {
                "chartType": "COLUMN", "legendPosition": "BOTTOM_LEGEND", "headerCount": 1,
                "domains": [{"domain": {"sourceRange": {"sources": [{"sheetId": sid, "startRowIndex": 3, "endRowIndex": 7, "endColumnIndex": 1}]}}}],
                "series": [{"series": {"sourceRange": {"sources": [{"sheetId": sid, "startRowIndex": 3, "endRowIndex": 7, "startColumnIndex": col, "endColumnIndex": col + 1}]}}, "targetAxis": "LEFT_AXIS"} for col in (2, 3)]}},
                "position": {"overlayPosition": {"anchorCell": {"sheetId": sid, "rowIndex": 14, "columnIndex": 0}, "widthPixels": 1000, "heightPixels": 320}}}}})
        style.append({"updateDimensionProperties": {"range": {"sheetId": existing["Methodology"]["sheetId"], "dimension": "ROWS", "startIndex": 2, "endIndex": 3}, "properties": {"pixelSize": 76}, "fields": "pixelSize"}})
        style += style_requests(data, layout, existing)
        if report.get('lgbgg075'):
            from lgbgg075_sheets import build as build_lgbgg075
            _,gg_layout=build_lgbgg075(report['lgbgg075'])
            gg_sid=existing['LGBGG075 Calculation']['sheetId']
            for start,end in [(3,4),(11,12),(17,18),(gg_layout['cov_first']-2,gg_layout['cov_first']-1)]:
                style.append({'repeatCell':{'range':{'sheetId':gg_sid,'startRowIndex':start,'endRowIndex':end},'cell':{'userEnteredFormat':{'backgroundColor':NAVY,'textFormat':{'foregroundColor':WHITE,'bold':True}}},'fields':'userEnteredFormat.backgroundColor,userEnteredFormat.textFormat'}})
            style.extend([
                {'repeatCell':{'range':{'sheetId':gg_sid,'startRowIndex':4,'endRowIndex':7,'startColumnIndex':1,'endColumnIndex':2},'cell':{'userEnteredFormat':{'numberFormat':{'type':'NUMBER','pattern':USD2}}},'fields':'userEnteredFormat.numberFormat'}},
                {'repeatCell':{'range':{'sheetId':gg_sid,'startRowIndex':12,'endRowIndex':15,'startColumnIndex':1,'endColumnIndex':4},'cell':{'userEnteredFormat':{'numberFormat':{'type':'NUMBER','pattern':USD2}}},'fields':'userEnteredFormat.numberFormat'}},
                {'repeatCell':{'range':{'sheetId':gg_sid,'startRowIndex':gg_layout['cov_first']-1,'endRowIndex':gg_layout['cov_last'],'startColumnIndex':1,'endColumnIndex':gg_layout['width']},'cell':{'userEnteredFormat':{'numberFormat':{'type':'NUMBER','pattern':'0.0000000000'}}},'fields':'userEnteredFormat.numberFormat'}},
                {'repeatCell':{'range':{'sheetId':gg_sid,'startRowIndex':18,'endRowIndex':gg_layout['last'],'startColumnIndex':8,'endColumnIndex':12},'cell':{'userEnteredFormat':{'numberFormat':{'type':'NUMBER','pattern':USD2}}},'fields':'userEnteredFormat.numberFormat'}},
                {'updateDimensionProperties':{'range':{'sheetId':gg_sid,'dimension':'COLUMNS','endIndex':1},'properties':{'pixelSize':270},'fields':'pixelSize'}},
                {'repeatCell':{'range':{'sheetId':existing['Summary']['sheetId'],'startRowIndex':7,'endRowIndex':8,'startColumnIndex':1,'endColumnIndex':4},'cell':{'userEnteredFormat':{'numberFormat':{'type':'NUMBER','pattern':USD}}},'fields':'userEnteredFormat.numberFormat'}},
            ])
            for r in [0,1,2,9,16]:
                style.append({'mergeCells':{'range':{'sheetId':gg_sid,'startRowIndex':r,'endRowIndex':r+1,'endColumnIndex':12},'mergeType':'MERGE_ALL'}})
            style.append({'repeatCell':{'range':{'sheetId':gg_sid,'endRowIndex':18,'endColumnIndex':12},'cell':{'userEnteredFormat':{'wrapStrategy':'WRAP'}},'fields':'userEnteredFormat.wrapStrategy'}})
        sheet.batch_update({"requests": style})
        cache["shape"] = shape
        cache["formatted"] = True
    # Currency display is part of each publication, not the cached layout.
    # Keep numeric values/formulas so Sheets can still calculate and sort them.
    money_ranges = [
        ('Accounts',1,len(data['Accounts']),2,12),
        ('Summary',4,7,1,5),
        ('Summary',10,11,1,2),
        ('Account Breakdown',layout['v95']-1,layout['v99'],1,4),
    ]
    if report.get('lgbgg075'):
        money_ranges += [
            ('Accounts',1,len(data['Accounts']),14,20),
            ('Summary',7,8,1,4),
            ('LGBGG075 Calculation',4,7,1,2),
            ('LGBGG075 Calculation',12,15,1,4),
        ]
    sheet.batch_update({'requests':[
        {'repeatCell':{'range':{'sheetId':existing[title]['sheetId'],
            'startRowIndex':first,'endRowIndex':last,'startColumnIndex':left,'endColumnIndex':right},
            'cell':{'userEnteredFormat':{'numberFormat':{'type':'CURRENCY','pattern':USD2}}},
            'fields':'userEnteredFormat.numberFormat'}}
        for title,first,last,left,right in money_ranges
    ]})
    # Check a numeric result and the $25.00 unit after the write, using raw values.
    values = sheet.worksheet("Summary").get("C7:D7", value_render_option="UNFORMATTED_VALUE")
    expected = report["aggregate"]
    if not values or not np.allclose(values[0], [expected["combined_var95"], expected["combined_var99"]], rtol=1e-10):
        raise ValueError("Published aggregate VaR does not match the calculated result")
    actual = sheet.worksheet("Account Breakdown").get(f"B{layout['v95']}:D{layout['v99']}", value_render_option="UNFORMATTED_VALUE")
    account = layout['account']
    expected_detail = [[account[k] for k in keys] for keys in
        [("ff_var95", "sofr_var95", "combined_var95"), ("ff_var99", "sofr_var99", "combined_var99")]]
    if not np.allclose(np.array(actual, dtype=float), expected_detail, rtol=1e-9, atol=1e-7):
        raise ValueError("Native worked-example formulas do not match the risk engine")
    if report.get('lgbgg075'):
        gg=report['lgbgg075']
        values=sheet.worksheet('LGBGG075 Calculation').get('B5:B7',value_render_option='UNFORMATTED_VALUE')
        expected_gg=[gg[k] for k in ('combined_volatility','combined_var95','combined_var99')]
        if not np.allclose(np.array(values,dtype=float).ravel(),expected_gg,rtol=1e-9,atol=1e-6):
            raise ValueError('LGBGG075 native formulas do not match risk engine')
        product_values=sheet.worksheet('LGBGG075 Calculation').get('B13:D15',value_render_option='UNFORMATTED_VALUE')
        product_expected=[[gg['standalone'][g][k] for k in ('volatility','var95','var99')] for g in gg['product_order']]
        if not np.allclose(np.array(product_values,dtype=float),product_expected,rtol=1e-9,atol=1e-6):
            raise ValueError('LGBGG075 product formulas do not match risk engine')
        account_values=sheet.worksheet('Accounts').get('A2:T20',value_render_option='UNFORMATTED_VALUE')
        gg_rows=[r for r in account_values if len(r)>1 and r[1]=='LGBGG075']
        if len(gg_rows)!=1 or not np.allclose(gg_rows[0][6:9],
                [gg['combined_var95'],gg['combined_var99'],gg['combined_volatility']],rtol=1e-9,atol=1e-6):
            raise ValueError('LGBGG075 account row does not match risk engine')
    return sheet.url
