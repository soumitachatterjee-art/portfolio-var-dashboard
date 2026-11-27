"""Shared contract-date rules and provider expiry metadata.

No CLI, price fetching, cleaning or database writes. ESTR retains the selected
inclusive-last-trading-day convention; provider generic roll timing may differ.
"""
from datetime import date, datetime, timedelta
from functools import lru_cache
import hashlib
from pathlib import Path
from pandas.tseries.holiday import GoodFriday, USFederalHolidayCalendar

LAUNCH = date(2023, 3, 27)

class ReferenceCalendar(USFederalHolidayCalendar):
    rules = USFederalHolidayCalendar.rules + [GoodFriday]


@lru_cache(maxsize=None)
def holidays(year):
    return {item.date() for item in ReferenceCalendar().holidays(
        start=f"{year}-01-01", end=f"{year}-12-31")}


def business_day(day):
    return day.weekday() < 5 and day not in holidays(day.year)


def add_months(year, month, count):
    absolute = year * 12 + month - 1 + count
    return absolute // 12, absolute % 12 + 1


@lru_cache(maxsize=None)
def contract_dates(year, month):
    """Contract name denotes the reference-quarter START; expiry is 3 months later."""
    y, m = add_months(year, month, 3)
    first = date(y, m, 1)
    third_wednesday = first + timedelta(days=(2 - first.weekday()) % 7 + 14)
    settlement = third_wednesday
    while not business_day(settlement):
        settlement += timedelta(days=1)
    last_trade = third_wednesday - timedelta(days=1)
    while not business_day(last_trade):
        last_trade -= timedelta(days=1)
    return last_trade, settlement


def shift_month(month, offset):
    n = month.year * 12 + month.month - 1 + offset
    y, m = divmod(n, 12)
    return date(y, m + 1, 1)


def third_wednesday(month):
    return month + timedelta(days=(2 - month.weekday()) % 7 + 14)


def estr_contract_dates(month):
    """Six-year quarterly listing, six-month serial listing, inclusive LTD."""
    first = third_wednesday(shift_month(month, -72 if month.month % 3 == 0 else -6))
    last = third_wednesday(shift_month(month, 3)) - timedelta(days=1)
    return max(LAUNCH, first), last


def calendar(end):
    month = date(2023, 3, 1)
    result = []
    while month <= shift_month(end.replace(day=1), 75):
        first, last = estr_contract_dates(month)
        if first <= end:
            result.append({'contract_month': month.strftime('%Y-%m'),
                           'first_trade_date': first.isoformat(), 'expiry_date': last.isoformat()})
        month = shift_month(month, 1)
    return result


def map_day(day, contracts, references):
    if day < LAUNCH:
        return []
    active = [c for c in contracts if c['first_trade_date'] <= day.isoformat() <= c['expiry_date']]
    active.sort(key=lambda c: c['contract_month'])
    return [dict(c, trade_date=day.isoformat(), generic_ric=f'EON3c{i}', generic_number=i,
                 actual_ric=references.get(c['contract_month'], {}).get('ric', ''),
                 reference_status='verified_identity' if c['contract_month'] in references else 'missing_reference',
                 mapping_method='exchange_rule_reconstruction')
            for i, c in enumerate(active, 1)]


def validate_references(payload):
    if payload.get('errors'):
        raise ValueError('Resolve reference fetch errors before building a mapping')
    by_month = {}
    for item in payload['contracts'].values():
        month = date.fromisoformat(item['contract_month'] + '-01')
        if month < date(2023, 3, 1):
            raise ValueError('Pre-launch contract identity')
        if estr_contract_dates(month)[1].isoformat() != item['expiry_date']:
            raise ValueError(f"Expiry disagrees with exchange rule: {item['ric']}")
        path = Path(item['reference_path'])
        if hashlib.sha256(path.read_bytes()).hexdigest() != item['reference_sha256']:
            raise ValueError(f"Reference hash mismatch: {item['ric']}")
        if item['contract_month'] in by_month:
            raise ValueError('Duplicate physical contract month')
        by_month[item['contract_month']] = item
    return by_month



class ProviderExpiryMap:
    """Exact-date historical expiry metadata; never infer missing identities."""
    def __init__(self,data,prefix):
        from datetime import date
        self.identities={};self.provider_prices={}
        if any(not isinstance(c,(list,tuple)) or len(c)!=2 for c in data['columns']):
            self.unavailable_reason='Provider response has no explicitly identified historical expiry fields'
            return
        columns=[tuple(c) for c in data['columns']]
        indices={c:i for i,c in enumerate(columns)}
        rics=sorted({ric for ric,field in columns if field=='EXPIR_DATE'
                     and ric.startswith(prefix) and ric[len(prefix):].isdigit()},
                    key=lambda ric:int(ric[len(prefix):]))
        for stamp,values in zip(data['index'],data['data']):
            day=date.fromisoformat(stamp[:10])
            for ric in rics:
                value=values[indices[ric,'EXPIR_DATE']]
                if value is None:continue
                text=str(int(value)) if isinstance(value,(float,int)) else str(value)
                try:
                    expiry=date.fromisoformat(text[:10]) if '-' in text else datetime.strptime(text,'%Y%m%d').date()
                except ValueError:continue
                if expiry<day:continue
                self.identities[day,ric]=(f'LSEG:{prefix[:-1]}:{expiry.isoformat()}',expiry)
                if (ric,'TRDPRC_1') in indices:
                    price=values[indices[ric,'TRDPRC_1']]
                    if price is not None:self.provider_prices[day,ric]=float(price)

    def lookup(self,day,ric):
        return self.identities.get((day,ric))
