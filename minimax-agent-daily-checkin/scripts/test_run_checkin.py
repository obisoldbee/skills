import fcntl
import hashlib
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from run_checkin import run_once


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.directory=self.root/'runs/2026-09-25-scheduled'
        self.args=SimpleNamespace(mode='scheduled',config=self.root/'config.json',chat_id='oc_fixture',state_dir=self.root)

    def result(self,**values):
        r=dict(service_day='2026-09-25',outcome='already_completed',remaining_points=1400,
            click_attempted=False,points_before=None,reward=None,space_ids=[71],page='closed',
            evidence='当前签到卡片显示今日已签到',actions=[{'action':'space_verified','absent':True}])
        return dict(r,**values)

    def run_round(self,result,delivery=None):
        browser=Mock(return_value=result)
        with patch('run_checkin.send_notice',return_value=delivery or {'status':'sent','message_id':'om_fixture'}) as send:
            output=run_once(self.args,self.directory,'2026-09-25',browser=browser)
        return output,browser,send

    def test_normal_once_and_cached_exact_result(self):
        first,browser,send=self.run_round(self.result())
        second,again,send_again=self.run_round(self.result(page='unconfirmed'))
        self.assertEqual(first,second);self.assertEqual(first[1],0)
        browser.assert_called_once();again.assert_not_called();send.assert_not_called();send_again.assert_not_called()

    def test_delivery_is_persisted_before_return_and_not_erased_or_resent(self):
        first,browser,send=self.run_round(self.result(outcome='failure',page='preserved',reason='自动登录未成功'))
        self.assertIn('飞书：已发送',first[0]);send.assert_called_once()
        receipt=json.loads((self.directory/'receipt.json').read_text())
        self.assertEqual(receipt['notifications'][0]['message_id'],'om_fixture')
        second,again,send_again=self.run_round(self.result())
        self.assertEqual(first,second);again.assert_not_called();send_again.assert_not_called()

    def test_other_target_cannot_replay_even_a_confirmed_delivery(self):
        first, browser, send = self.run_round(self.result(outcome='failure', page='preserved', reason='自动登录未成功'))
        self.assertIn('飞书：已发送', first[0])
        send.assert_called_once()
        path = self.directory/'receipt.json'
        saved = path.read_bytes()
        self.assertNotIn(self.args.chat_id.encode(), saved)
        self.args.chat_id = 'oc_other'
        (report, code), second_browser, again = self.run_round(self.result())
        self.assertEqual(code, 1)
        self.assertIn('通知目标', report)
        self.assertNotIn('已发送', report)
        self.assertNotIn('71', report)
        self.assertEqual(path.read_bytes(), saved)
        second_browser.assert_not_called()
        again.assert_not_called()

    def test_old_receipt_without_target_cannot_replay_or_trigger_another_run(self):
        self.directory.mkdir(parents=True)
        path = self.directory/'receipt.json'
        path.write_text(json.dumps({'phase':'finished', 'report_text':'飞书：已发送', 'exit_code':0}))
        saved = path.read_bytes()
        (report, code), browser, send = self.run_round(self.result())
        self.assertEqual(code, 1)
        self.assertNotIn('已发送', report)
        self.assertIn('通知目标', report)
        browser.assert_not_called()
        send.assert_not_called()
        self.assertEqual(path.read_bytes(), saved)

    def write_bound_receipt(self, **fields):
        digest = hashlib.sha256(self.args.chat_id.encode('utf-8')).hexdigest()
        (self.directory/'receipt.json').write_text(json.dumps({'target_chat_sha256':digest, **fields}))

    def test_interrupted_claim_reads_checkpoint_without_new_browser_or_notification(self):
        self.directory.mkdir(parents=True)
        self.write_bound_receipt(phase='browser_running')
        (self.directory/'browser.json').write_text(json.dumps(self.result(click_attempted=True,page='unconfirmed')))
        result,browser,send=self.run_round(self.result())
        self.assertIn('已尝试签到，结果待核查',result[0]);self.assertIn('71',result[0]);self.assertEqual(result[1],1)
        browser.assert_not_called();send.assert_not_called()

    def test_crash_during_sending_does_not_assume_unsent_or_resend(self):
        self.directory.mkdir(parents=True)
        self.write_bound_receipt(phase='reporting', notifications=[{'status':'unknown'}])
        result,browser,send=self.run_round(self.result())
        self.assertIn('送达未确认',result[0]);browser.assert_not_called();send.assert_not_called()

    def test_known_delivery_survives_crash_before_final_report(self):
        self.directory.mkdir(parents=True)
        self.write_bound_receipt(phase='reporting', notifications=[{'status':'sent','message_id':'om_fixture'}])
        result,browser,send=self.run_round(self.result())
        self.assertIn('飞书：已发送',result[0]);browser.assert_not_called();send.assert_not_called()

    def test_simultaneous_invocation_does_not_launch_a_second_browser(self):
        self.directory.mkdir(parents=True)
        with (self.directory/'run.lock').open('w') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            result,browser,send=self.run_round(self.result())
        self.assertIn('正在运行',result[0]);browser.assert_not_called();send.assert_not_called()

    def test_unverified_closed_flag_is_rejected(self):
        result,browser,send=self.run_round(self.result(actions=[]))
        self.assertIn('页面清理未完成',result[0]);self.assertEqual(result[1],1);send.assert_not_called()
        receipt=json.loads((self.directory/'receipt.json').read_text())
        self.assertEqual(receipt['browser']['page'],'unconfirmed')
        self.assertEqual(receipt['notifications'],[])

    def timeout_at_checkpoint(self, checkpoint):
        def interrupt(*args, **kwargs):
            (self.directory/'browser.json').write_text(json.dumps(checkpoint))
            raise subprocess.TimeoutExpired('fixture', 180)
        with patch('run_checkin.shutil.which', return_value='offline-fixture'), \
             patch('run_checkin.subprocess.run', side_effect=interrupt) as child, \
             patch('run_checkin.send_notice', return_value={'status':'sent','message_id':'om_fixture'}) as send:
            first=run_once(self.args,self.directory,'2026-09-25')
            self.assertEqual(run_once(self.args,self.directory,'2026-09-25'),first)
        child.assert_called_once()
        receipt=json.loads((self.directory/'receipt.json').read_text())
        return first, receipt['browser'], send

    def test_timeout_during_finish_keeps_verified_reward_without_business_alert(self):
        actions=[{'action':'checkin_attempted','reward':10},{'action':'points_after','points':110},
                 {'action':'business_complete'},{'action':'finish_attempted'}]
        checkpoint=self.result(outcome='newly_completed',points_before=100,remaining_points=110,reward=10,
                               click_attempted=True,page='unconfirmed',actions=actions)
        (report,code), result, send=self.timeout_at_checkpoint(checkpoint)
        self.assertEqual((result['outcome'],result['reward'],result['remaining_points']),('newly_completed',10,110))
        self.assertEqual(code,1)
        self.assertIn('签到成功（+10 积分）',report)
        self.assertIn('页面：关闭未确认（空间 71）',report)
        send.assert_not_called()

    def test_timeout_at_older_claim_checkpoint_does_not_display_baseline(self):
        checkpoint=self.result(outcome='failure',points_before=100,remaining_points=100,reward=None,
                               click_attempted=True,page='unconfirmed',actions=[{'action':'checkin_attempted','reward':10}])
        (report,code),result,send=self.timeout_at_checkpoint(checkpoint)
        self.assertEqual((result['points_before'],result['remaining_points'],code),(100,None,1))
        self.assertIn('剩余积分：未确认',report)
        send.assert_called_once()

    def test_query_has_no_notification_or_service_state_change(self):
        self.args.mode='query-only'
        result,browser,send=self.run_round(self.result())
        self.assertEqual(result[1],0);send.assert_not_called()
        receipt=json.loads((self.directory/'receipt.json').read_text())
        self.assertNotIn('health',receipt);self.assertEqual(receipt['notifications'],[])

    def test_failed_delivery_does_not_retry_or_erase_business_result(self):
        result,browser,send=self.run_round(self.result(outcome='failure',page='preserved',reason='签到结果未核验'),{'status':'failed'})
        self.assertIn('结果：未完成',result[0]);self.assertIn('飞书：发送失败',result[0]);send.assert_called_once()
        repeated,again,retry=self.run_round(self.result());self.assertEqual(result,repeated)
        again.assert_not_called();retry.assert_not_called()


if __name__=='__main__': unittest.main()
