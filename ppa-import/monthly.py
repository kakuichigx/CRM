"""Update the private PPA database from the monthly sheet, using Google ADC."""
import datetime as dt
import json
import math
import os
import re
import unicodedata
import uuid
from collections import defaultdict
from urllib.parse import quote

import google.auth
from google.auth.transport.requests import AuthorizedSession

SHEET = os.environ['CRM_PPA_SHEET_ID']
FOLDER = os.environ['CRM_PPA_PDF_FOLDER_ID']
def state_url():
    return 'https://gxcrm-90c50-default-rtdb.asia-southeast1.firebasedatabase.app/ppa_recovery_v1/state.json'
DRIVE = 'https://www.googleapis.com/drive/v3/files'
SHEETS = 'https://sheets.googleapis.com/v4/spreadsheets/' + SHEET
SKIP = {'マルハン上小田井駅前店','マルハン東根店'}
FIELDS = {'month':'対象月','name':'店舗名','kw':'設備容量(kw)','kwh':'月間発電量(kwh)',
          'amount':'参考金額(円)','tariff':'ppa単価(円/kwh)','start':'契約開始',
          'end':'契約終了','file':'ファイル名','id':'ファイルid'}

def norm(value):
    return re.sub(r'\s+','',unicodedata.normalize('NFKC',str(value))).lower()

def date_value(value, month=False):
    if value is None or value == '': return None
    if isinstance(value,(float,int)):
        result = dt.date(1899,12,30) + dt.timedelta(days=int(value))
    else:
        parts = re.fullmatch(r'(\d{4})[-/年](\d{1,2})(?:[-/月](\d{1,2})日?)?月?',norm(value))
        if not parts: raise ValueError('日付または対象月の形式を確認すること')
        result = dt.date(int(parts[1]),int(parts[2]),int(parts[3] or 1))
    return result.isoformat()[:7] if month else result.isoformat()

def number(value):
    if value is None or value == '': return None
    result=float(norm(value).replace(',',''))
    if not math.isfinite(result) or result < 0: raise ValueError('負数または不正な数値')
    return result

def get(session,url,params):
    result=session.get(url,params=params,timeout=60)
    result.raise_for_status()
    return result.json()

def collect(session):
    modified=lambda: get(session,f'{DRIVE}/{SHEET}',{'fields':'modifiedTime','supportsAllDrives':'true'})['modifiedTime']
    before=modified()
    ids=set()
    params={'q':f"'{FOLDER}' in parents and trashed=false and mimeType='application/pdf'",
            'fields':'nextPageToken,files(id)','pageSize':1000,'supportsAllDrives':'true','includeItemsFromAllDrives':'true'}
    # Also confirm that the folder itself is visible to this account.
    get(session,f'{DRIVE}/{FOLDER}',{'fields':'id','supportsAllDrives':'true'})
    while True:
        page=get(session,DRIVE,params)
        ids.update(f['id'] for f in page.get('files',[]))
        if not page.get('nextPageToken'): break
        params['pageToken']=page['nextPageToken']
    tabs=get(session,SHEETS,{'fields':'sheets.properties.title'})
    groups=defaultdict(dict)
    for sheet in tabs['sheets']:
        title=sheet['properties']['title']
        if not re.fullmatch(r'\d{4}年\d{1,2}月',title): continue
        rng=quote(f"'{title}'!A1:O1000",safe='')
        grid=get(session,SHEETS+'/values/'+rng,{'valueRenderOption':'UNFORMATTED_VALUE'}).get('values',[])
        if not grid: continue
        for offset,head in enumerate(grid):
            labels=[norm(c) for c in head]
            if all(v in labels for v in FIELDS.values()): break
        else: raise ValueError(f'{title} の見出しを確認すること')
        columns={k:labels.index(v) for k,v in FIELDS.items()}
        for raw in grid[offset+1:]:
            row={k:raw[i] if i<len(raw) and raw[i]!='' else None for k,i in columns.items()}
            name=str(row['name'] or '').strip()
            if not name or name in SKIP: continue
            m=date_value(row['month'],True)
            if not m: raise ValueError(f'{title} の対象月が空欄')
            row.update({k:number(row[k]) for k in ('kw','kwh','amount','tariff')})
            row.update({k:date_value(row[k]) for k in ('start','end')})
            if name in groups[m] and groups[m][name] != row: raise ValueError(f'{m} の重複店舗行')
            groups[m][name]=row
    if before!=modified(): raise RuntimeError('読込中にシートが変更されたため、再実行が必要')
    return before,ids,groups

def merge(sites,modified,ids,groups):
    by_name={s['name']:s for s in sites}
    known_ids={r.get('sourceFileId') for s in sites for r in s.get('readings',[])} | {s.get('sourceFileId') for s in sites}
    months={r['timestamp'][:7] for s in sites for r in s.get('readings',[]) if r.get('timestamp')}
    last=max((s.get('sourceModifiedTime') or '' for s in sites),default='')
    for month,rows in sorted(groups.items()):
        if month in months and modified<=last and not any(r['id'] in ids-known_ids for r in rows.values()): continue
        for name,r in rows.items():
            s=by_name.get(name)
            if s is None:
                s={'id':'drive-'+str(uuid.uuid4()),'name':name,'customer':'マルハン北日本','type':'屋根',
                   'location':'','dc':0,'ac':None,'term':0,'start':None,'ppa':[],'investment':0,
                   'subsidy':0,'annualCost':0,'surplus':0,'pcsYear':0,'pcsCost':0,'annualGeneration':0,
                   'selfRate':1,'degradation':0,'plan':[],'readings':[],'ppaTariffOverrideYenPerKwh':14.8}
                sites.append(s); by_name[name]=s
            if r['kw'] is not None: s['dc']=r['kw']
            if r['start'] and not s.get('start'): s.update(start=r['start'],term=20)
            if r['end']: s['contractEnd']=r['end']
            if not s.get('ppa'): s['ppa']=[{'start':s.get('start') or month+'-01','price':14.8}]
            readings=s.setdefault('readings',[])
            existing=[a for a in readings if a['timestamp'][:7]==month]
            managed=all(a.get('sourceKind')=='monthly_sheet' for a in existing)
            legacy=(len(existing)==1 and not existing[0].get('sourceKind') and
                    s.get('sourceMonth')==month and '月間発電量' in (s.get('sourceFile') or '') and
                    existing[0]['timestamp']==month+'-01')
            if managed or legacy:
                s['readings']=[a for a in readings if a['timestamp'][:7]!=month]
                if r['kwh'] is not None:
                    s['readings'].append({'timestamp':month+'-01','self':r['kwh'],'sur':0,'sourceKind':'monthly_sheet',
                         'sourceFile':r['file'],'sourceFileId':r['id'],'sourceReferenceAmount':r['amount']})
                s['readings'].sort(key=lambda a:a['timestamp'])
            if month >= (s.get('sourceMonth') or ''):
                s.update(sourceMonth=month,sourceFile=r['file'],sourceFileId=r['id'],sourceReferenceAmount=r['amount'])
            s['sourceModifiedTime']=modified

def main():
    db=state_url()
    credentials,_=google.auth.default(scopes=['https://www.googleapis.com/auth/drive.readonly',
       'https://www.googleapis.com/auth/spreadsheets.readonly','https://www.googleapis.com/auth/firebase.database',
       'https://www.googleapis.com/auth/userinfo.email'])
    session=AuthorizedSession(credentials)
    current=session.get(db,headers={'X-Firebase-ETag':'true'},timeout=60)
    current.raise_for_status()
    state=current.json()
    if not isinstance(state,dict) or not isinstance(state.get('version'),int): raise RuntimeError('移行済みの共有DBが必要')
    sites=json.loads(state['json']); previous=json.dumps(sites,sort_keys=True)
    merge(sites,*collect(session))
    if previous==json.dumps(sites,sort_keys=True): return
    version=state['version']+1
    new={'version':version,'json':json.dumps(sites,ensure_ascii=False,separators=(',',':'))}
    reply=session.put(db,headers={'if-match':current.headers['ETag']},json=new,timeout=90)
    reply.raise_for_status()
    after=get(session,db,{})
    if after != new: raise RuntimeError('書込後にデータが変更されたため再照合が必要')
    print(f'月次実績を更新。共有DBのバージョン {version}')

if __name__=='__main__': main()
