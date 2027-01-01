import os, json, glob, sys
import requests

COUNTS = ('completed','failed','deferred','pending','signed','already','makeup','redeemed')
LABELS = ('正常處理帳號','異常帳號','限流延期','未處理','新簽到次數','已簽到／略過次數','補簽次數','禮包兌換成功次數')

def send(reports, total=False):
    counts = {k:sum(r.get(k,0) for r in reports) for k in COUNTS}
    expected = sum(r['expected'] for r in reports)
    missing = sorted(set(range(1,5))- {r['batch'] for r in reports}) if total else []
    issues = [s for r in reports for s in r['issues']]
    good = not missing and counts['completed']==expected
    fields = [{'name':label,'value':str(counts[k]),'inline':True} for k,label in zip(COUNTS,LABELS)]
    fields += [{'name':'活動 ID（實際處理）','value':', '.join(map(str,sorted({i for r in reports for i in r['activities']}))) or '無','inline':False}, {'name':'已知排除活動','value':'1113743','inline':True}, {'name':'禮包碼檢查數（各批最大值）','value':str(max((r['codes'] for r in reports),default=0)),'inline':True}, {'name':'累計批次耗時','value':f"{sum(r['seconds'] for r in reports)//60} 分鐘",'inline':True}, {'name':'429 長冷卻次數','value':str(sum(r['cooldowns'] for r in reports)),'inline':True}]
    if missing: fields.append({'name':'缺少批次報告','value':str(missing),'inline':False})
    if issues: fields.append({'name':'待處理／異常帳號','value':'\n'.join(issues)[:1000],'inline':False})
    embed={'title':'王國之歌｜四批總結' if total else f"王國之歌｜第 {reports[0]['batch']} 批",'description':f"{'正常完成' if good else '部分完成／需檢查'}：{counts['completed']}/{expected}（已回報帳號）",'color':0x23A559 if good else 0xF0B232,'fields':fields,'footer':{'text':'Top Heroes V2.3'}}
    url=os.environ.get('DISCORD_WEBHOOK_URL','').strip()
    if url:
        try:
            response=requests.post(url,json={'embeds':[embed],'allowed_mentions':{'parse':[]}},timeout=15)
            print('Discord HTTP',response.status_code)
            response.raise_for_status()
        except requests.RequestException:
            print('Discord 通知失敗（請檢查 webhook）')
            return False
    return True

if __name__=='__main__':
    reports=[]
    for path in glob.glob('reports/**/batch-report-*.json',recursive=True):
        with open(path,encoding='utf-8') as f: reports.append(json.load(f))
    sys.exit(0 if send(reports,True) else 1)
