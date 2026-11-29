"""Linux end-to-end operator CLI tests. Disposable PostgreSQL only; no app imports."""
import copy
import hashlib
import json
import os
from pathlib import Path
import pty
import runpy
import select
import socket
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT = Path(__file__).with_name('zernio_recovery.py')
PID, IG, FB = '1'*24, '2'*24, '3'*24
PASSWORD = 'synthetic-backup-passphrase-2026-only'
SHA = 'b84ce74b94d280fd24a1bd3512fdae414f668873'


def child():
    import requests
    import psycopg2
    mode = sys.argv[2]
    fault = os.getenv('TEST_FAULT', '')
    require_dsn()
    def forbidden(*args, **kwargs):
        raise AssertionError('External service call forbidden')
    requests.sessions.Session.request = forbidden
    socket.getaddrinfo = forbidden
    profiles = {'profiles':[{'_id':PID,'name':'SMU user 6'}]}
    accounts = {'accounts':[
        {'_id':IG,'platform':'instagram','profileId':PID,'isActive':True,'enabled':True},
        {'_id':FB,'platform':'facebook','profileId':{'_id':PID},'isActive':True,'enabled':True}]}
    if fault == 'wrong_membership': accounts['accounts'][0]['profileId']='4'*24
    if fault == 'missing_membership': accounts['accounts'][0].pop('profileId')
    if fault == 'duplicate_platform': accounts['accounts'][1]['platform']='instagram'
    if fault == 'disabled_account': accounts['accounts'][0]['enabled']=False
    if fault == 'duplicate_profile': profiles['profiles'] *= 2
    if fault == 'missing_profile': profiles['profiles'] = []
    if fault == 'over_limit': profiles['profiles'][0]['isOverLimit']=True
    if fault == 'truncated': accounts['pagination']={'nextCursor':'synthetic'}
    class Response:
        status_code = 200
        headers = {}
        def __init__(self, body): self.body=body
        def json(self): return self.body
    def get(session, url, **kwargs):
        assert kwargs['allow_redirects'] is False
        assert kwargs['timeout'] == 15
        assert session.adapters['https://'].max_retries.total == 0
        assert session.headers['Authorization'] == 'Bearer synthetic-provider-key'
        if url == 'https://zernio.com/api/v1/profiles':
            assert kwargs['params']['name'] == 'SMU user 6'
            body=profiles
        elif url == 'https://zernio.com/api/v1/accounts':
            assert kwargs['params'] == {'profileId':PID,'status':'connected','excludeHidden':'true'}
            body=accounts
        else: raise AssertionError('Unexpected provider endpoint')
        with open(Path(os.environ['TEST_STATE'])/'provider-get-log', 'a') as out:
            out.write(url.rsplit('/',1)[-1]+'\n')
        result=Response(copy.deepcopy(body))
        if fault == 'provider_402': result.status_code=402
        return result
    requests.sessions.Session.get = get
    real_connect=psycopg2.connect
    class Cursor:
        def __init__(self, cur): self.cur=cur
        def __enter__(self): self.cur.__enter__();return self
        def __exit__(self,*args): return self.cur.__exit__(*args)
        def __getattr__(self,name): return getattr(self.cur,name)
        def execute(self,sql,*args,**kwargs):
            result=self.cur.execute(sql,*args,**kwargs)
            if sql.startswith('UPDATE connected_account'):
                if fault == 'exception_after_update': raise RuntimeError('synthetic-secret-must-not-print')
                if fault == 'kill_after_update': os._exit(81)
                if fault == 'pause_after_update':
                    print('TEST_UPDATE_COMPLETED',flush=True)
                    time.sleep(60)
            return result
    class Connection:
        def __init__(self,conn):self.conn=conn
        def __getattr__(self,name):return getattr(self.conn,name)
        def cursor(self,*args,**kwargs):return Cursor(self.conn.cursor(*args,**kwargs))
        def commit(self):
            if fault == 'kill_before_commit':os._exit(82)
            if fault == 'exception_before_commit':raise RuntimeError('synthetic-secret-must-not-print')
            self.conn.commit()
            if fault == 'kill_after_commit':os._exit(83)
            if fault == 'lost_commit_response':raise RuntimeError('synthetic-secret-must-not-print')
    psycopg2.connect=lambda *args,**kwargs: Connection(real_connect(*args,**kwargs))
    tool=runpy.run_path(str(SCRIPT),run_name='reviewed_operator')
    scope=tool['main'].__globals__
    scope['DIRECTORY']=Path(os.environ['TEST_STATE'])
    if fault == 'backup_write_failure':
        scope['safe_file']=lambda *args: (_ for _ in ()).throw(OSError('synthetic-secret-must-not-print'))
    sys.argv=[str(SCRIPT),mode]
    if mode != 'inspect': sys.argv += ['--ownership-confirmed']
    if mode in ('recover','rollback') and fault != 'missing_execute': sys.argv += ['--execute']
    try: tool['main']()
    except tool['ReviewError'] as exc:
        print('STOP: '+str(exc),file=sys.stderr);sys.exit(1)
    except BaseException:
        print('STOP: details suppressed for secret safety',file=sys.stderr);sys.exit(1)


def require_dsn():
    dsn=os.environ.get('SMU_RECOVERY_TEST_DSN','')
    assert dsn == 'postgresql://postgres:synthetic-db-password@/smu_recovery_test?host=/tmp/smu-recovery-pg-socket'
    assert os.getenv('DATABASE_URL') in (None,'',dsn)
    return dsn


class RecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg2
        assert sys.platform.startswith('linux') and sys.version_info[:3] == (3,14,3)
        # sysfs can retain the host mount's network view after unshare --net.
        # These kernel socket/route queries inspect this process's actual namespace.
        assert sorted(name for _,name in socket.if_nameindex()) == ['lo']
        assert json.loads(subprocess.check_output(['ip','-j','route','show'],text=True)) == []
        cls.conn=psycopg2.connect(require_dsn())
        cls.conn.autocommit=True
        with cls.conn.cursor() as cur:
            cur.execute('SELECT current_database(),version()')
            db,version=cur.fetchone()
            assert db == 'smu_recovery_test'
            print('Test runtime: Python '+sys.version.split()[0]+'; '+version,flush=True)

    @classmethod
    def tearDownClass(cls):cls.conn.close()

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='smu-recovery-case-')
        self.state=Path(self.temp.name)
        with self.conn.cursor() as cur:
            cur.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
            cur.execute('CREATE TABLE "user" (id integer PRIMARY KEY)')
            cur.execute('INSERT INTO "user" VALUES (1),(2),(3)')
            cur.execute('''CREATE TABLE connected_account (
                id integer PRIMARY KEY,user_id integer UNIQUE NOT NULL REFERENCES "user"(id),
                instagram_connected boolean,facebook_connected boolean,linkedin_connected boolean,
                pinterest_connected boolean,reddit_connected boolean,x_connected boolean,
                linkedin_access_token varchar(1000),linkedin_access_token_expires_at timestamp,
                linkedin_scopes varchar(500),linkedin_member_id varchar(255),linkedin_member_urn varchar(255),
                linkedin_display_name varchar(255),linkedin_refresh_token varchar(1000),
                linkedin_refresh_token_expires_at timestamp,zernio_profile_id varchar(255),
                zernio_instagram_account_id varchar(255),zernio_facebook_account_id varchar(255),
                make_webhook_single varchar(500),make_webhook_carousel varchar(500),
                created_at timestamp,updated_at timestamp)''')
            for uid in (1,2,3):
                cur.execute('''INSERT INTO connected_account VALUES
                    (%s,%s,true,true,false,true,false,true,'synthetic-linkedin-token',
                    '2027-01-01','w_member_social','synthetic-member','synthetic-urn','synthetic-name',
                    'synthetic-refresh-token','2027-01-01',NULL,'',NULL,
                    'https://synthetic.invalid/single-secret','https://synthetic.invalid/carousel-secret',
                    '2026-01-01','2026-02-01')''',(uid+10,uid))
            cur.execute('CREATE TABLE post (id integer PRIMARY KEY,status text,file_type text)')
        self.original=self.rows()

    def tearDown(self):self.temp.cleanup()

    def rows(self):
        with self.conn.cursor() as cur:
            cur.execute('SELECT to_jsonb(c) FROM connected_account c ORDER BY user_id')
            return [r[0] for r in cur.fetchall()]

    def cli(self,mode,fault='',digest=None,password=PASSWORD,expected=0):
        env={'PATH':os.environ['PATH'],'HOME':os.environ['HOME'],'LANG':'C.UTF-8',
            'DATABASE_URL':require_dsn(),'SMU_RECOVERY_TEST_DSN':require_dsn(),
            'ZERNIO_API_KEY':'synthetic-provider-key','ZERNIO_BASE_URL':'https://zernio.com/api/v1',
            'RENDER_GIT_COMMIT':SHA,'TEST_STATE':str(self.state),'TEST_FAULT':fault,
            'PYTHONDONTWRITEBYTECODE':'1'}
        master,slave=pty.openpty()
        proc=subprocess.Popen([sys.executable,'-B',__file__,'--child',mode],env=env,
            stdin=slave,stdout=slave,stderr=slave,close_fds=True)
        os.close(slave)
        answers=[]
        if mode != 'inspect':
            answers=[('Type APPROVED USER 1 RECOVERY (hidden): ','APPROVED USER 1 RECOVERY'),
                     ('Backup passphrase (20-200 characters, keep securely): ',password)]
            if mode=='backup':answers.append(('Confirm backup passphrase: ',password))
            else:
                if digest is None:digest=hashlib.sha256((self.state/'user1.enc').read_bytes()).hexdigest()
                answers.append(('Paste the backup SHA256 verified on Windows (hidden): ',digest))
        output=b'';answered=0;deadline=time.monotonic()+45
        try:
            while time.monotonic()<deadline:
                ready,_,_=select.select([master],[],[],0.1)
                if ready:
                    try:chunk=os.read(master,65536)
                    except OSError:break
                    if not chunk:break
                    output+=chunk
                text=output.decode(errors='replace')
                if fault=='pause_after_update' and 'TEST_UPDATE_COMPLETED' in text and proc.poll() is None:
                    proc.terminate()
                if answered<len(answers) and answers[answered][0] in text:
                    os.write(master,(answers[answered][1]+'\n').encode());answered+=1
                if proc.poll() is not None and not ready:break
            else:proc.kill();self.fail('CLI timed out')
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:proc.kill();proc.wait()
            os.close(master)
        text=output.decode(errors='replace')
        for secret in (password,'synthetic-provider-key','synthetic-linkedin-token','synthetic-refresh-token',
                       'single-secret','carousel-secret','synthetic-secret-must-not-print','synthetic-db-password'):
            self.assertNotIn(secret,text)
        self.assertEqual(proc.returncode,expected,text)
        return text

    def prepare(self):
        self.cli('inspect');self.assertEqual(self.rows(),self.original)
        self.cli('backup');self.assertEqual(self.rows(),self.original)

    def assert_recovered(self):
        expected=copy.deepcopy(self.original)
        expected[0].update(zernio_profile_id=PID,zernio_instagram_account_id=IG,zernio_facebook_account_id=FB)
        self.assertEqual(self.rows(),expected)

    def test_complete_backup_recovery_and_rollback(self):
        self.prepare()
        blob=(self.state/'user1.enc').read_bytes()
        self.assertNotIn(b'synthetic-linkedin-token',blob)
        self.assertNotIn(b'single-secret',blob)
        self.assertEqual((self.state/'user1.enc').stat().st_mode & 0o777,0o600)
        self.cli('recover');self.assert_recovered()
        self.cli('inspect')
        self.cli('rollback');self.assertEqual(self.rows(),self.original)

    def test_conflicting_profile(self):
        with self.conn.cursor() as cur:cur.execute('UPDATE connected_account SET zernio_profile_id=%s WHERE user_id=2',(PID,))
        snapshot=self.rows();self.cli('inspect',expected=1);self.assertEqual(self.rows(),snapshot)

    def test_conflicting_account_across_fields(self):
        self.prepare()
        with self.conn.cursor() as cur:cur.execute('UPDATE connected_account SET zernio_facebook_account_id=%s WHERE user_id=3',(IG,))
        snapshot=self.rows();self.cli('recover',expected=1);self.assertEqual(self.rows(),snapshot)

    def test_wrong_profile_membership(self):self.cli('inspect','wrong_membership',expected=1);self.assertEqual(self.rows(),self.original)
    def test_missing_profile_membership(self):self.cli('inspect','missing_membership',expected=1)
    def test_duplicate_platform(self):self.cli('inspect','duplicate_platform',expected=1)
    def test_disabled_account(self):self.cli('inspect','disabled_account',expected=1)
    def test_duplicate_profile(self):self.cli('inspect','duplicate_profile',expected=1)
    def test_missing_profile(self):self.cli('inspect','missing_profile',expected=1)
    def test_over_limit_profile(self):self.cli('inspect','over_limit',expected=1)
    def test_truncated_inventory(self):self.cli('inspect','truncated',expected=1)
    def test_provider_402(self):self.cli('inspect','provider_402',expected=1)

    def test_invalid_checksum(self):
        self.prepare();self.cli('recover',digest='0'*64,expected=1);self.assertEqual(self.rows(),self.original)

    def test_wrong_passphrase(self):
        self.prepare();self.cli('recover',password='incorrect-but-long-enough-passphrase',expected=1);self.assertEqual(self.rows(),self.original)

    def test_tamper_even_with_matching_new_checksum(self):
        self.prepare();path=self.state/'user1.enc';body=json.loads(path.read_bytes())
        body['mac']='0'*64;path.write_text(json.dumps(body));os.chmod(path,0o600)
        self.cli('recover',expected=1);self.assertEqual(self.rows(),self.original)

    def test_backup_write_failure(self):
        self.cli('inspect');self.cli('backup','backup_write_failure',expected=1);self.assertEqual(self.rows(),self.original)

    def test_record_changed_after_backup(self):
        self.prepare()
        with self.conn.cursor() as cur:cur.execute('UPDATE connected_account SET pinterest_connected=false WHERE user_id=1')
        snapshot=self.rows();self.cli('recover',expected=1);self.assertEqual(self.rows(),snapshot)

    def test_trigger_cannot_change_unrelated_fields(self):
        self.prepare()
        with self.conn.cursor() as cur:
            cur.execute("""CREATE FUNCTION alter_unrelated() RETURNS trigger LANGUAGE plpgsql AS
                $$ BEGIN NEW.updated_at := '2030-01-01'; RETURN NEW; END $$""")
            cur.execute('CREATE TRIGGER alter_unrelated BEFORE UPDATE ON connected_account FOR EACH ROW EXECUTE FUNCTION alter_unrelated()')
        self.cli('recover',expected=1);self.assertEqual(self.rows(),self.original)

    def test_transaction_exception_after_update(self):
        self.prepare();self.cli('recover','exception_after_update',expected=1);self.assertEqual(self.rows(),self.original)

    def test_transaction_exception_before_commit(self):
        self.prepare();self.cli('recover','exception_before_commit',expected=1);self.assertEqual(self.rows(),self.original)

    def test_process_exit_after_update(self):
        self.prepare();self.cli('recover','kill_after_update',expected=81);self.assertEqual(self.rows(),self.original)

    def test_process_exit_before_commit(self):
        self.prepare();self.cli('recover','kill_before_commit',expected=82);self.assertEqual(self.rows(),self.original)

    def test_actual_sigterm_after_update(self):
        self.prepare();self.cli('recover','pause_after_update',expected=-15);self.assertEqual(self.rows(),self.original)

    def test_actual_database_constraint_failure(self):
        self.prepare()
        with self.conn.cursor() as cur:
            cur.execute('ALTER TABLE connected_account ADD CONSTRAINT test_no_mapping CHECK(zernio_profile_id IS NULL)')
        self.cli('recover',expected=1);self.assertEqual(self.rows(),self.original)

    def test_execute_flag_required(self):
        self.prepare();self.cli('recover','missing_execute',expected=1);self.assertEqual(self.rows(),self.original)

    def test_process_exit_after_commit(self):
        self.prepare();self.cli('recover','kill_after_commit',expected=83);self.assert_recovered()
        self.cli('inspect');self.cli('rollback');self.assertEqual(self.rows(),self.original)

    def test_lost_commit_response_and_retry_rejection(self):
        self.prepare();self.cli('recover','lost_commit_response',expected=1);self.assert_recovered()
        self.cli('recover',expected=1);self.assert_recovered()
        self.cli('rollback');self.assertEqual(self.rows(),self.original)

    def test_active_jobs_block_recovery(self):
        self.prepare()
        with self.conn.cursor() as cur:cur.execute("INSERT INTO post VALUES (1,'scheduled','image')")
        self.cli('recover',expected=1);self.assertEqual(self.rows(),self.original)

    def test_user_six_reappears(self):
        with self.conn.cursor() as cur:cur.execute('INSERT INTO "user" VALUES (6)')
        self.cli('inspect',expected=1)

    def test_lock_contention_fails_without_writes(self):
        import psycopg2
        self.prepare()
        holder=psycopg2.connect(require_dsn())
        try:
            with holder.cursor() as cur:cur.execute('LOCK TABLE connected_account IN SHARE ROW EXCLUSIVE MODE')
            self.cli('recover',expected=1)
        finally:holder.rollback();holder.close()
        self.assertEqual(self.rows(),self.original)

    def test_rollback_preserves_later_unrelated_changes(self):
        self.prepare();self.cli('recover')
        with self.conn.cursor() as cur:cur.execute('UPDATE connected_account SET pinterest_connected=false WHERE user_id=1')
        self.cli('rollback')
        expected=copy.deepcopy(self.original);expected[0]['pinterest_connected']=False
        self.assertEqual(self.rows(),expected)

    def test_rollback_refuses_changed_mapping(self):
        self.prepare();self.cli('recover')
        with self.conn.cursor() as cur:cur.execute('UPDATE connected_account SET zernio_profile_id=%s WHERE user_id=1',('4'*24,))
        snapshot=self.rows();self.cli('rollback',expected=1);self.assertEqual(self.rows(),snapshot)

    def test_private_plan_permissions(self):
        self.cli('inspect');os.chmod(self.state/'plan.json',0o644)
        self.cli('backup',expected=1);self.assertEqual(self.rows(),self.original)

    def test_plan_symlink_rejected(self):
        self.cli('inspect');plan=self.state/'plan.json';saved=self.state/'saved-plan.json'
        plan.rename(saved);plan.symlink_to(saved)
        self.cli('backup',expected=1);self.assertEqual(self.rows(),self.original)


if __name__ == '__main__':
    if len(sys.argv)>1 and sys.argv[1]=='--child':child()
    else:unittest.main(verbosity=2)
