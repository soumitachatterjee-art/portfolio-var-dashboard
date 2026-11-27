"""Read a SQL dump without executing any SQL; inspect relevant source tables."""
from pathlib import Path
from collections import Counter,defaultdict
from datetime import date
from decimal import Decimal
import re,json,gzip,hashlib,csv,argparse,zipfile,io

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--source',type=Path,default=Path(r'C:\Users\Axxela\Downloads\Dump20261015.sql'))
parser.add_argument('--output',type=Path,default=Path('reports/historical/original_dump_comparison'))
args=parser.parse_args()
PATH=args.source
NAMES={'daily_closes','manual_price_carry_forwards','final_cleanup_log',
       'expiry_recovery_log','settlement_recovery_log','daily_closes_dhb_backup_20261013'}
OUT=args.output;OUT.mkdir(parents=True,exist_ok=True)
TARGETS={'FUT-01-41','FUT-9C-CM'}
TABLE=re.compile(r'INSERT INTO `([^`]+)` VALUES ')
ROW=re.compile(r"\((?:'(?:\\.|''|[^'\\])*'|[^'()])*\)")
TOKEN=re.compile(r"'(?:\\.|''|[^'\\])*'|NULL|[-+0-9.eE]+")
tables=defaultdict(list);schemas={};table=None

def decode(value):
    if value=='NULL':return None
    if value.startswith("'"):
        return re.sub(r"\\(.)",lambda m:{'n':'\n','r':'\r','t':'\t','0':'\0'}.get(m[1],m[1]),value[1:-1].replace("''","'"))
    return value

archive=None
if zipfile.is_zipfile(PATH):
    archive=zipfile.ZipFile(PATH)
    members=[n for n in archive.namelist() if n.lower().endswith('.sql')]
    if len(members)!=1:raise ValueError('Expected exactly one SQL file in archive')
    stream=io.TextIOWrapper(archive.open(members[0]),encoding='utf-8')
else:stream=PATH.open(encoding='utf-8')
with stream:
    for line in stream:
        match=re.match(r'CREATE TABLE `([^`]+)`',line)
        if match:table=match[1];schemas[table]=[]
        if table and line.startswith('  `'):schemas[table].append(line.split('`')[1])
        if line.startswith(') ENGINE'):table=None
        insert=TABLE.match(line)
        if not insert or not any(code in line for code in TARGETS):continue
        name=insert[1]
        for item in ROW.finditer(line,insert.end()):
            raw=item[0]
            if not any("'"+code+"'" in raw for code in TARGETS):continue
            values=[decode(v) for v in TOKEN.findall(raw)]
            if len(values)!=len(schemas[name]):raise ValueError('Unexpected field count: '+name)
            tables[name].append(dict(zip(schemas[name],values)))
if archive:archive.close()
summary={name:dict(Counter(r['ctr_code'] for r in rows)) for name,rows in tables.items()}
print('Target rows in dump:',json.dumps(summary,indent=2),flush=True)
with gzip.open(OUT/'extracted_dump_rows.json.gz','wt',encoding='utf-8') as f:json.dump(tables,f)
import mysql.connector
config=json.loads(Path('historical_db.local.json').read_text(encoding='utf-8-sig'))
conn=mysql.connector.connect(**config,connection_timeout=10);c=conn.cursor(dictionary=True)
c.execute('SELECT trade_date,ctr_code,generic_ric,close_value FROM daily_closes WHERE ctr_code IN (%s,%s)',tuple(sorted(TARGETS)))
current={(r['ctr_code'],r['trade_date'].isoformat(),r['generic_ric']):r['close_value'] for r in c};c.close();conn.close()
baseline={(r['ctr_code'],r['trade_date'],r['generic_ric']):Decimal(r['close_value']) if r['close_value'] is not None else None for r in tables['daily_closes']}
counts=defaultdict(Counter);differences=[]
for key in sorted(set(baseline)|set(current)):
    old,new=baseline.get(key),current.get(key)
    state='current_only' if key not in baseline else 'dump_only' if key not in current else 'unchanged' if old==new else 'changed'
    counts[key[0]][state]+=1
    if state!='unchanged':differences.append({'product':key[0],'date':key[1],'ric':key[2],'dump_close':str(old) if old is not None else '', 'current_close':str(new) if new is not None else '', 'status':state})
if differences:
    with (OUT/'differences.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=list(differences[0]));writer.writeheader();writer.writerows(differences)
result={'dump_path':str(PATH),'dump_sha256':hashlib.sha256(PATH.read_bytes()).hexdigest(),
        'dump_table_target_counts':summary,'comparison':dict(counts),
        'dump_daily_date_ranges':{code:{'first':min(r['trade_date'] for r in tables['daily_closes'] if r['ctr_code']==code),'last':max(r['trade_date'] for r in tables['daily_closes'] if r['ctr_code']==code)} for code in TARGETS},
        'database_changed':False}
result['nonnull_dump_prices']={code:sum(r['ctr_code']==code and r['close_value'] is not None for r in tables['daily_closes']) for code in TARGETS}
result['nonnull_price_conflicts']={code:sum(k[0]==code and value is not None and k in current and current[k]!=value for k,value in baseline.items()) for code in TARGETS}
prior=Path('reports/historical/original_dump_comparison/extracted_dump_rows.json.gz')
if prior.exists() and prior.resolve()!=(OUT/'extracted_dump_rows.json.gz').resolve():
    with gzip.open(prior,'rt',encoding='utf-8') as f:other=json.load(f)
    other_prices={(r['ctr_code'],r['trade_date'],r['generic_ric']):Decimal(r['close_value']) if r['close_value'] is not None else None for r in other['daily_closes']}
    comparison=defaultdict(Counter)
    for key in set(baseline)|set(other_prices):
        state='only_oct15' if key not in baseline else 'only_supplied_dump' if key not in other_prices else 'unchanged' if baseline[key]==other_prices[key] else 'changed'
        comparison[key[0]][state]+=1
    result['comparison_with_oct15_dump']=dict(comparison)
(OUT/'summary.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
print(json.dumps(result,indent=2))
