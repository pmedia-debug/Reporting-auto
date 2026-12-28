import argparse, json, os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import gspread, yaml
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

HERE=os.path.dirname(os.path.abspath(__file__))
CFG=yaml.safe_load(open(os.path.join(HERE,"config.yaml"),encoding="utf-8"))
LABELS=[
"Impressions - GSC (non blog)","Clicks - GSC (non blog)","CTR - GSC (non blog)",
'"Health Insurance" - Impressions (Overall)','"Health Insurance" - Clicks','"Health Insurance" - CTR',
"TATA AIG Health Insurance - Impressions (Overall)","TATA AIG Health Insurance - Clicks","TATA AIG Health Insurance - CTR",
"COVID/CORONA IMPRESSIONS (health insurance only)","COVID/CORONA Clicks","COVID/CORONA CTR",
"Rich Snippet Impressions (without AMP)","Rich Snippet Clicks (without AMP)","Rich Snippet CTR (without AMP)",
"AMP Impressions - GSC","AMP Clicks - GSC","CTR - GSC (AMP)",
"Mobile Impressions - GSC","Mobile Clicks - GSC","CTR - GSC (Mobile)",
"Desktop Impressions - GSC","Desktop Clicks - GSC","CTR - GSC (Desktop)",
"Brand Impressions - GSC","Brand Clicks - GSC","CTR - GSC (Brand)",
"Non Brand Impressions - GSC","Non Brand Clicks - GSC","CTR - GSC (Non Brand)",
"Blog Impressions GSC","Blog Clicks GSC","CTR - GSC (Blog)"]

def connect():
    raw=os.environ.get(CFG["credentials_env"])
    sid=os.environ.get(CFG["spreadsheet_id_env"])
    if not raw or not sid: raise RuntimeError("Missing GOOGLE_CREDENTIALS_JSON or TATA_AIG_SHEET_ID secret")
    cred=Credentials.from_service_account_info(json.loads(raw),scopes=[
      "https://www.googleapis.com/auth/webmasters.readonly",
      "https://www.googleapis.com/auth/spreadsheets"])
    return build("searchconsole","v1",credentials=cred,cache_discovery=False),gspread.authorize(cred).open_by_key(sid)

def f(dim,op,exp): return {"dimension":dim,"operator":op,"expression":exp}
def rows(api,start,end,filters=None):
    body={"startDate":start.isoformat(),"endDate":end.isoformat(),"dimensions":["date"],
          "rowLimit":25000,"aggregationType":"AUTO","dataState":"final"}
    if filters: body["dimensionFilterGroups"]=[{"groupType":"and","filters":filters}]
    return api.searchanalytics().query(siteUrl=CFG["site_url"],body=body).execute().get("rows",[])
def calc(rs):
    c=sum(float(x.get("clicks",0)) for x in rs); i=sum(float(x.get("impressions",0)) for x in rs)
    return [i,c,c/i if i else 0]
def metric(api,s,e,filters=None): return calc(rows(api,s,e,filters))
def build_metrics(api,s,e):
    p=[f("page","includingRegex",CFG["support_page_regex"])]
    b=[f("page","includingRegex",CFG["blog_page_regex"])]
    out=metric(api,s,e,p+[f("page","excludingRegex",CFG["blog_page_regex"])])
    for q in [CFG["exact_queries"]["health_insurance"],CFG["exact_queries"]["tata_aig_health_insurance"]]:
        out+=metric(api,s,e,[f("query","equals",q)])
    out+=metric(api,s,e,p+[f("query","includingRegex",CFG["covid_query_regex"])])
    rich=[]
    for a in CFG["rich_snippet_appearances"]:
        rich+=rows(api,s,e,p+[f("searchAppearance","equals",a)])
    out+=calc(rich)
    out+=["","",""] # AMP rows deliberately blank
    for d in ["MOBILE","DESKTOP"]: out+=metric(api,s,e,p+[f("device","equals",d)])
    out+=metric(api,s,e,p+[f("query","includingRegex",CFG["brand_query_regex"])])
    out+=metric(api,s,e,p+[f("query","excludingRegex",CFG["brand_query_regex"])])
    out+=metric(api,s,e,b)
    if len(out)!=33: raise RuntimeError(f"Expected 33 metrics, got {len(out)}")
    return out

def col(n):
    s=""
    while n: n,r=divmod(n-1,26); s=chr(65+r)+s
    return s
def write(spreadsheet,mode,header,values,dry):
    cfg=CFG[mode]; ws=spreadsheet.worksheet(cfg["worksheet"])
    start=cfg["metric_start_row"]; labelcol=col(cfg["metric_label_column"])
    old=ws.get(f"{labelcol}{start}:{labelcol}{start+32}")
    old=[x[0] if x else "" for x in old]
    if any(old) and old!=LABELS: raise RuntimeError("Column B metric labels differ from configured Health metric order; stopped without writing.")
    if not any(old): ws.update(range_name=f"{labelcol}{start}:{labelcol}{start+32}",values=[[x] for x in LABELS],value_input_option="USER_ENTERED")
    headers=ws.row_values(cfg["date_header_row"]); target=next((i for i,x in enumerate(headers,1) if x==header),None)
    if target is None: target=max(cfg["first_data_column"],len(headers)+1)
    if dry:
        print(f"DRY RUN: {cfg['worksheet']} / {header} / column {col(target)}")
        for k,v in zip(LABELS,values): print(f"{k}: {v}")
        return
    ws.update_cell(cfg["date_header_row"],target,header)
    ws.update(range_name=f"{col(target)}{start}:{col(target)}{start+32}",values=[[v] for v in values],value_input_option="USER_ENTERED")
    print(f"Updated {cfg['worksheet']} column {col(target)}")

def main(mode):
    ap=argparse.ArgumentParser()
    ap.add_argument("--dry-run",action="store_true"); ap.add_argument("--start-date"); ap.add_argument("--end-date")
    a=ap.parse_args()
    if bool(a.start_date)!=bool(a.end_date): ap.error("Supply both --start-date and --end-date")
    if a.start_date:
        s=date.fromisoformat(a.start_date); e=date.fromisoformat(a.end_date)
    elif mode=="weekly":
        today=datetime.now(ZoneInfo(CFG["timezone"])).date()
        e=today-timedelta(days=today.weekday()+1); s=e-timedelta(days=6)
        if (today-e).days<int(CFG["min_days_after_week_end"]): s-=timedelta(days=7); e-=timedelta(days=7)
    else:
        today=datetime.now(ZoneInfo(CFG["timezone"])).date()
        e=today.replace(day=1)-timedelta(days=1); s=e.replace(day=1)
    if e<s: raise ValueError("End date precedes start date")
    header=f"{s.isoformat()} to {e.isoformat()}" if mode=="weekly" else e.strftime("%B %Y")
    api,ss=connect(); write(ss,mode,header,build_metrics(api,s,e),a.dry_run)

if __name__=="__main__":
    import sys
    mode=os.path.basename(sys.argv[0]).replace(".py","")
    main(mode)
