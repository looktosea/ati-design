import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ati.adapters.fuyao import parse_response
from ati.config import load_settings
from ati.db.store import Store
from ati.factors import compute_daily_factors, compute_limit_factor, compute_sector_factors, rank_candidates
from ati.pipeline import snapshot_job_key
from ati.quality.gate import evaluate_snapshot
from ati.quality.report import build_report
from ati.scheduler import cutoff_timing

MIGRATIONS='migrations'

class CoreTests(unittest.TestCase):
    def store(self):
        path=tempfile.mktemp(suffix='.db'); s=Store('sqlite:///'+path); s.migrate(MIGRATIONS); return s
    def test_secret_redaction(self):
        s=load_settings({'FUYAO_API_KEY':'unit-secret'})
        self.assertNotIn('unit-secret',repr(s)); self.assertNotIn('unit-secret',json.dumps(s.public()))
    def test_envelope_and_quality(self):
        e=parse_response({'code':0,'message':'ok','request_id':'r','data':{'timestamp':1760000000000,'item':[]}})
        self.assertEqual(e.request_id,'r'); self.assertEqual(e.code,0)
        self.assertEqual(evaluate_snapshot([{'security_id':'a'},{'security_id':'a'}]).status,'BLOCKED')
    def test_l1_factor_and_rank(self):
        rows=[]
        for i in range(70):
            d=date(2026,1,1)+timedelta(days=i); c=10+i*.05
            rows.append({'trade_date':d.isoformat(),'open':c-.1,'high':c+.2,'low':c-.2,'close':c,'prev_close':c-.05})
        q={'security_id':'600000.SH','last_price':14,'prev_close':13.8,'high':14.1,'low':13.7,'volume_shares':100000,'turnover_cny':1400000,'is_st':False}
        f=compute_daily_factors(q['security_id'],rows,q,'2026-03-20T06:00:00+00:00',['b'])
        self.assertTrue(all(x['validity']=='VALID' for x in f if x['factor_id'] in {'I02','I03','I04','I06','I07','R01','R04'}))
        f.append({'factor_id':'I01','factor_version':'0.1.0','security_id':'600000.SH','decision_cutoff':'2026-03-20T06:00:00+00:00','validity':'VALID','transformed_value':0.1})
        self.assertEqual(rank_candidates(f,[q])[0]['security_id'],'600000.SH')
    def test_sector_and_limit_contract(self):
        quotes=[{'security_id':f's{i}','last_price':20,'prev_close':19} for i in range(40)]
        histories={}
        for i in range(40):
            histories[f's{i}']=[{'trade_date':(date(2026,1,1)+timedelta(days=d)).isoformat(),'open':10,'high':11,'low':9,'close':10+d*.1,'prev_close':10+(d-.1)*.1} for d in range(10)]
        fs=compute_sector_factors(quotes,histories,{'idx':{f's{i}' for i in range(40)}},{},'2026-01-20T00:00:00+00:00')
        self.assertEqual(len(fs),160); self.assertTrue(all(f['validity']=='VALID' for f in fs))
        self.assertEqual(compute_limit_factor({'up_count':5,'down_count':2,'eligible_count':100},'2026-01-20T00:00:00+00:00')['validity'],'VALID')
        self.assertEqual(compute_limit_factor({'limit_up_stock_count':37,'touched_limit_up_stock_count':56,'open_stock_count':19},'2026-01-20T00:00:00+00:00')['validity'],'VALID')
    def test_migration_and_quality(self):
        s = self.store()
        s.migrate(MIGRATIONS)
        applied = [row[0] for row in s.conn.execute('SELECT version FROM schema_migration ORDER BY version')]
        self.assertEqual(applied, sorted(path.name for path in Path(MIGRATIONS).glob('*.sql')))
        self.assertEqual(build_report(s)['status'],'BLOCKED'); s.close()

    def test_signal_rerun_refreshes_status_and_candidates(self):
        s=self.store()
        signal={'signal_id':'sig-rerun','trade_date':'2026-11-17','decision_cutoff':'2026-11-17T06:50:00+00:00','published_at':'2026-11-17T06:51:00+00:00','strategy_version':'baseline_daily_v0','factor_registry_version':'0.1.0','data_status':'NO_CANDIDATE','data_status_reason':'L1_HISTORY_OR_ELIGIBILITY_INSUFFICIENT','market_asof':'2026-11-17T06:50:00+00:00','source_batch_ids':[]}
        s.insert_signal(signal)
        signal.update(data_status='VALID',data_status_reason=None)
        s.insert_signal(signal,[{'security_id':'600000.SH','rank':1,'score':1.0,'eligibility_status':'ELIGIBLE'}])
        row=s.conn.execute('select data_status,data_status_reason from signal_snapshot where signal_id=?',('sig-rerun',)).fetchone()
        self.assertEqual(tuple(row),('VALID',None)); self.assertEqual(s.conn.execute('select count(*) from signal_candidate where signal_id=?',('sig-rerun',)).fetchone()[0],1)
        s.close()

    def test_audit_fix_contracts(self):
        settings=load_settings({'ATI_AUX_HORIZONS_TRADING_DAYS':'2,4'})
        self.assertEqual(settings.aux_horizons,(2,4))
        self.assertEqual(snapshot_job_key(['IDX'], datetime(2026,1,1,1,2,10,tzinfo=timezone.utc)), snapshot_job_key(['IDX'], datetime(2026,1,1,1,2,59,tzinfo=timezone.utc)))
        self.assertNotEqual(snapshot_job_key(['IDX'], datetime(2026,1,1,1,2,tzinfo=timezone.utc)), snapshot_job_key(['IDX'], datetime(2026,1,1,1,3,tzinfo=timezone.utc)))
        cutoff=datetime(2026,1,1,14,30,tzinfo=timezone.utc)
        self.assertEqual([cutoff_timing(cutoff, x, 30)[0] for x in (cutoff, cutoff+timedelta(minutes=10), cutoff+timedelta(minutes=31))], ['ON_TIME','LATE','MISSED'])

    def test_history_batch_uses_native_ten_code_endpoint(self):
        from urllib.parse import parse_qs, urlparse
        from ati.adapters.fuyao import FuyaoClient
        calls=[]
        class Response:
            status=200
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,n): return b'{"code":0,"message":"ok","data":{"item":[]}}'
        def opener(req,timeout): calls.append(urlparse(req.full_url)); return Response()
        settings=load_settings({'FUYAO_API_KEY':'unit-secret','ATI_RAW_DATA_DIR':tempfile.mkdtemp()})
        FuyaoClient(settings,opener=opener).daily_history_batch([f'{600000+i:06d}.SH' for i in range(10)],'2026-01-01','2026-03-01')
        self.assertEqual(len(calls),1); self.assertTrue(calls[0].path.endswith('/api/a-share/prices/historical-batch'))
        query=parse_qs(calls[0].query); self.assertEqual(len(query['thscodes'][0].split(',')),10); self.assertEqual(query['interval'],['1d']); self.assertIn('adjust',query)

    def test_future_daily_rows_are_excluded_by_cutoff(self):
        rows=[]
        for i in range(70):
            d=date(2026,8,1)+timedelta(days=i); c=10+i*.05
            rows.append({'trade_date':d.isoformat(),'open':c-.1,'high':c+.2,'low':c-.2,'close':c,'prev_close':c-.05})
        q={'security_id':'600000.SH','last_price':14,'prev_close':13.8,'high':14.1,'low':13.7,'volume_shares':100000,'turnover_cny':1400000,'is_st':False}
        before=compute_daily_factors(q['security_id'],rows,q,'2026-11-12T06:00:00+00:00')[0]
        after=compute_daily_factors(q['security_id'],rows+[{'trade_date':'2026-11-13','open':1000,'high':1001,'low':999,'close':1000}],q,'2026-11-12T06:00:00+00:00')[0]
        self.assertEqual(before['raw_value'],after['raw_value'])

    def test_calendar_refresh_preserves_first_visibility_and_allows_new_changes(self):
        from ati.adapters.fuyao import RawBatch
        with tempfile.TemporaryDirectory() as path:
            store = Store("sqlite:///" + str(Path(path) / "ati.db"))
            self.addCleanup(store.close)
            store.migrate(MIGRATIONS)
            base = datetime(2026, 12, 30, 6, tzinfo=timezone.utc)
            for offset, batch_id in ((0, "first"), (1, "repeat"), (2, "correction")):
                receipt = base + timedelta(days=offset)
                store.insert_source_batch(RawBatch(batch_id, "test", "/calendar", None,
                                                   receipt, receipt, "SUCCESS", batch_id, "none", 1, receipt))
            day = "2026-12-31"
            def stored():
                return tuple(store.conn.execute(
                    "SELECT is_trading_day,session,source_batch_id FROM trading_calendar WHERE trade_date=?",
                    (day,)).fetchone())

            store.insert_calendar_rows([{"date": "20261231", "session": "regular"}], "first")
            store.insert_calendar_rows([day], "repeat")
            store.insert_calendar_rows([{"date": day, "session": "regular"}], "repeat")
            self.assertEqual(stored(), (1, "regular", "first"))
            visible = store.conn.execute("""
                SELECT c.is_trading_day FROM trading_calendar c JOIN source_batch b ON b.batch_id=c.source_batch_id
                WHERE c.trade_date=? AND julianday(b.received_at)<=julianday(?)
            """, (day, (base + timedelta(hours=20)).isoformat())).fetchone()
            self.assertEqual(visible[0], 1)
            store.insert_calendar_rows([{"date": day, "is_trading_day": False}], "correction")
            store.insert_calendar_rows([day], "repeat")
            self.assertEqual(stored(), (0, None, "correction"))

    def test_cutoff_selection_normalizes_timezone_offsets(self):
        s=self.store(); now=datetime(2026,11,12,6,50,tzinfo=timezone.utc)
        from ati.adapters.fuyao import RawBatch
        s.insert_source_batch(RawBatch('tz','test','/test',None,now,now,'SUCCESS','tz','synthetic://tz',1,now))
        s.insert_calendar_rows([{'date':'2026-11-12','is_trading_day':1}], 'tz')
        s.insert_snapshot_rows([{'thscode':'600000.SH','last_price':10,'prev_price':9}], 'tz', '2026-11-12T14:50:00+08:00')
        result=__import__('ati.l1',fromlist=['run_l1']).run_l1(s,trade_date='2026-11-12',decision_cutoff='2026-11-12T14:30:00+08:00')
        self.assertEqual(result['signal']['data_status'],'BLOCKED')
        self.assertEqual(result['signal']['data_status_reason'],'NO_MARKET_SNAPSHOT')
        s.close()

if __name__=='__main__': unittest.main()

class AdapterContractTests(unittest.TestCase):
    def test_official_history_parameter_shapes(self):
        from urllib.parse import parse_qs, urlparse
        from ati.adapters.fuyao import FuyaoClient
        calls=[]
        class Response:
            status=200
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self,n): return json.dumps({'code':0,'message':'ok','data':{'thscode':'600000.SH','timestamp':1760000000000,'item':[]}}).encode()
        def opener(req,timeout):
            calls.append(urlparse(req.full_url)); return Response()
        settings=load_settings({'FUYAO_API_KEY':'unit-secret','ATI_RAW_DATA_DIR':tempfile.mkdtemp()})
        client=FuyaoClient(settings,opener=opener); client.daily_history('600000.SH','2026-01-01','2026-01-02'); client.index_daily_history('000001.SH','2026-01-01','2026-01-02'); client.limit_statistics('2026-01-02')
        stock=parse_qs(calls[0].query); index=parse_qs(calls[1].query); limit=parse_qs(calls[2].query)
        self.assertEqual(stock['interval'],['1d']); self.assertIn('start',stock); self.assertNotIn('start_date',stock)
        self.assertEqual(index['interval'],['1d']); self.assertNotIn('adjust',index)
        self.assertEqual(limit['date'],['2026-01-02'])

    def test_market_snapshot_pagination(self):
        from ati.adapters.fuyao import ApiEnvelope, RawBatch
        from datetime import datetime, timezone
        settings=load_settings({'FUYAO_API_KEY':'unit-secret','ATI_RAW_DATA_DIR':tempfile.mkdtemp()})
        from ati.adapters.fuyao import FuyaoClient
        client=FuyaoClient(settings)
        now=datetime.now(timezone.utc); calls=[]
        def fake(limit,offset):
            calls.append(offset); rows=[{'thscode':f'{offset+i:06d}.SH'} for i in range(2 if offset==0 else 1)]
            data={'item':rows,'total':3}; env=ApiEnvelope(0,'ok',data,None,now,now,{'code':0,'data':data}); batch=RawBatch(str(offset),'fuyao','/snapshot',None,now,now,'SUCCESS',str(offset),'/tmp/x',len(rows),now); return env,batch
        client.market_snapshot=fake
        pages=client.market_snapshot_all(page_size=2)
        self.assertEqual(calls,[0,2]); self.assertEqual(sum(len(x[0].data['item']) for x in pages),3)

    def test_history_auth_failure_is_recorded(self):
        from ati.pipeline import import_daily_history
        s=Store('sqlite:///'+tempfile.mktemp(suffix='.db')); s.migrate(MIGRATIONS)
        settings=load_settings({'FUYAO_API_KEY':'','ATI_RAW_DATA_DIR':tempfile.mkdtemp()})
        with self.assertRaises(RuntimeError):
            import_daily_history(settings,s,['600000.SH'],'2026-01-01','2026-01-02')
        row=s.conn.execute("select status,error_code from job_run where job_name='daily_history'").fetchone()
        self.assertEqual(tuple(row),('FAILED','FuyaoAuthError')); self.assertEqual(s.conn.execute('select count(*) from daily_bar').fetchone()[0],0)
        s.close()

class RegistryTests(unittest.TestCase):
    def test_registry_version_and_statuses(self):
        from ati.registry import load_registry
        r=load_registry('config/factor_registry.yaml')
        self.assertEqual(r.version,'0.1.0'); self.assertEqual(r.status('M01'),'ACTIVE'); self.assertEqual(r.status('F03'),'SHADOW')

    def test_st_status_gate(self):
        from ati.factors import build_rejections
        rejected=build_rejections([],['600000.SH','000001.SZ'],quotes=[{'security_id':'600000.SH','is_st':1},{'security_id':'000001.SZ','is_st':None}])
        self.assertEqual([x['reason_code'] for x in rejected],['ST_EXCLUDED','ST_STATUS_UNKNOWN'])
