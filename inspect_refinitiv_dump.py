"""Inspect instrument-table SQL exports without executing SQL."""
from pathlib import Path
import re,json,csv,hashlib,gzip
from collections import Counter
from datetime import date
from decimal import Decimal
PATH=Path(r'C:\Users\Axxela\Downloads\Dump20261123.sql')
TARGETS={'ffc1','srac1','s1rc1','feic1','son3c1','sonc1','mpcsdc1','eon3c1','crac1','silc1','szzfc1','nkc1'}
schemas={};samples={};table=None;counts={};catalog=[];prices={};metadata={}
ROW=re.compile(r"\((?:'(?:\\.|''|[^'\\])*'|[^'()])*\)")
TOKEN=re.compile(r"'(?:\\.|''|[^'\\])*'|NULL|[-+0-9.eE]+")
def decode(value):
    if value.startswith("'"):
        return re.sub(r'\\(.)',lambda m:{'n':'\n','r':'\r','t':'\t','0':'\0'}.get(m[1],m[1]),value[1:-1].replace("''","'"))
    return None if value=='NULL' else value
with PATH.open(encoding='utf-8') as stream:
    for line in stream:
        match=re.match(r'CREATE TABLE `([^`]+)`',line)
        if match:
            table=match[1]
            catalog.append(table)
            if table in TARGETS:schemas[table]=[]
        if table in TARGETS and line.startswith('  `'):schemas[table].append(line.rstrip())
        if line.startswith(') ENGINE'):table=None
        insert=re.match(r'INSERT INTO `([^`]+)` VALUES ',line)
        if insert and insert[1] in TARGETS:
            name=insert[1];counts[name]=counts.get(name,0)+1
            samples.setdefault(name,line[insert.end():insert.end()+650])
            for item in ROW.finditer(line,insert.end()):
                values=[decode(v) for v in TOKEN.findall(item[0])]
                if len(values)!=6:raise ValueError('Unexpected source row shape: '+name)
                day=values[0];price=Decimal(values[1]);date.fromisoformat(day)
                key=name,day
                if key in prices:raise ValueError('Duplicate instrument/date')
                prices[key]=price
                metadata[key]={'source_field':values[2],'adjustment_policy':json.loads(values[3]),'fetched_at_utc':values[4],'run_id':values[5]}
OUT=Path('reports/historical/refinitiv_nov23');OUT.mkdir(parents=True,exist_ok=True)
code_map={'ffc1':('FUT-01-41','FFc1'),'srac1':('FUT-9C-CM','SRAc1')}
import mysql.connector
config=json.loads(Path('historical_db.local.json').read_text(encoding='utf-8-sig'))
conn=mysql.connector.connect(**config,connection_timeout=10);cursor=conn.cursor()
cursor.execute('SELECT ctr_code,generic_ric,trade_date,close_value FROM daily_closes WHERE generic_ric IN (%s,%s)',('FFc1','SRAc1'))
current={(r[1].lower(),r[2].isoformat()):r[3] for r in cursor};cursor.close();conn.close()
comparison={};changes=[]
for table in code_map:
    tally=Counter()
    for key,value in prices.items():
        if key[0]!=table:continue
        state='new_date' if key not in current else 'matching' if current[key]==value else 'different'
        tally[state]+=1
        if state!='matching':changes.append({'ric':code_map[table][1],'date':key[1],'dump_close':str(value),'mysql_close':str(current[key]) if key in current else '', 'state':state})
    comparison[table]=dict(tally)
inventory={}
for table in sorted(TARGETS):
    keys=sorted(k for k in prices if k[0]==table)
    inventory[table]={'table_present':table in catalog,'observations':len(keys),
       'first_date':keys[0][1] if keys else None,'last_date':keys[-1][1] if keys else None,
       'source_fields':dict(Counter(metadata[k]['source_field'] for k in keys))}
result={'source':str(PATH),'sha256':hashlib.sha256(PATH.read_bytes()).hexdigest(),
 'tables':len(catalog),'selected_instruments':inventory,
 'fed_funds_tables':[n for n in catalog if re.fullmatch(r'ffc\d+',n)],
 'sofr3_tables':[n for n in catalog if re.fullmatch(r'srac\d+',n)],
 'comparison_with_mysql':comparison,'database_changed':False}
(OUT/'summary.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
(OUT/'catalog.json').write_text(json.dumps(catalog,indent=2),encoding='utf-8')
with gzip.open(OUT/'observations.json.gz','wt',encoding='utf-8') as f:
    json.dump([{'table':k[0],'date':k[1],'close':str(value),**metadata[k]} for k,value in sorted(prices.items())],f)
if changes:
    with (OUT/'ff_sofr_comparison.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=list(changes[0]));writer.writeheader();writer.writerows(changes)
print(json.dumps(result,indent=2))
