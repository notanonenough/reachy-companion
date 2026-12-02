import base64
import hashlib
import threading
import time
import unittest
import tempfile
import wave
from pathlib import Path
from urllib.request import Request,urlopen
from reachy_companion.autonomous.response_endpoint import StreamingEndpoint
from reachy_companion.autonomous.audio_adapter import AudioAdapter
from reachy_companion.speech_input import SpeechInput,HttpSpeechInput
from reachy_companion.local_speech_worker import create_server
from reachy_companion.autonomous.recorded_capture import RecordedCapture


def meta(index=0,start=0,samples=320,final=False,turn='a'*32):
    return dict(version=2,turn_id=turn,segment_index=index,sample_start=start,sample_end=start+samples,
        end_reason='silence' if final else 'chunk',final=final,clock_basis='source_capture_samples')


class Vad:
    def is_speech(self,frame,rate):return frame[0]!=0


class StreamingSpeechTests(unittest.TestCase):
    def test_recording_source_paces_original_samples_and_labels_its_clock(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'recording.wav'
            with wave.open(str(path),'wb') as out:
                out.setnchannels(1);out.setsampwidth(2);out.setframerate(16000);out.writeframes(b'\1\0'*320)
            now=[5.];source=RecordedCapture(path,clock=lambda:now[0])
            self.assertIsNone(source.read());now[0]=5.02;block=source.read()
            self.assertEqual(block['pcm'],b'\1\0\1\0'*320)
            self.assertEqual(block['captured_end'],5.02)
            self.assertEqual(block['provenance'],'paced_recording_source_clock')
            now[0]=5.04;self.assertEqual(source.read()['pcm'],b'\0'*1280)
            self.assertTrue(source.close());self.assertIsNone(source.read())

    def test_robot_sends_prefix_before_end_and_exact_contiguous_pcm(self):
        endpoint=StreamingEndpoint(Vad(),max_seconds=8,silence_frames=20)
        blocks=[b'\0\0'*320]*25+[b'\1\0'*320]*100+[b'\0\0'*320]*20
        packets=[]
        for i,block in enumerate(blocks):
            output=endpoint.feed(block,sample_start=i*320,captured_end=(i+1)*.02)
            if i==29:
                self.assertTrue(output);self.assertFalse(output[0]['turn']['final'])
                self.assertEqual(output[0]['turn']['sample_start'],15*320)
                self.assertEqual(output[0]['pcm'],b''.join(blocks[15:30]))
            packets.extend(output)
        self.assertEqual(len({p['turn']['turn_id'] for p in packets}),1)
        self.assertTrue(packets[-1]['turn']['final'])
        self.assertEqual(b''.join(p['pcm'] for p in packets),b''.join(blocks[15:]))
        for left,right in zip(packets,packets[1:]):
            self.assertEqual(left['turn']['sample_end'],right['turn']['sample_start'])
        self.assertLess(packets[0]['captured_end'],2.5)

    def test_cap_and_gap_never_commit_truncated_speech(self):
        endpoint=StreamingEndpoint(Vad(),max_seconds=1,silence_frames=20)
        packets=[]
        for i in range(100):packets+=endpoint.feed(b'\1\0'*320,sample_start=i*320,captured_end=i*.02)
        self.assertEqual(packets[-1]['turn']['end_reason'],'limit')
        self.assertEqual(endpoint.dropped,1)
        store=SpeechInput();ticket=store.reserve()['execution']
        for packet in packets[:-1]:store.append(ticket,packet['pcm'],packet['turn'])
        with self.assertRaises(ValueError):store.append(ticket,packets[-1]['pcm'],packets[-1]['turn'])
        with self.assertRaises(ValueError):store.commit(ticket,lambda _:self.fail('must not infer'))
        store.clear(ticket)
        ticket=store.reserve()['execution']
        with self.assertRaises(ValueError):store.append(ticket,b'\0\0'*320,meta(index=1))

    def test_expired_upload_releases_pcm_and_reservation(self):
        now=[0.];store=SpeechInput(clock=lambda:now[0]);ticket=store.reserve()['execution']
        store.append(ticket,b'\0\0'*320,meta());now[0]=1;store.expire()
        self.assertIsNone(store.upload)
        with self.assertRaises(ValueError):store.commit(ticket,lambda _:self.fail('expired inference'))
        self.assertNotEqual(store.reserve()['execution'],ticket)

    def server(self,engine):
        server=create_server(engine,'t'*32,port=0)
        thread=threading.Thread(target=server.serve_forever,args=(.01,),daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        return server,'http://127.0.0.1:'+str(server.server_port)

    def test_real_http_upload_arrives_before_final_one_full_stt_and_tts(self):
        class Engine:
            calls=[]
            def transcribe(self,pcm):self.calls.append(pcm);return 'Какого цвета лимон?'
            def synthesize(self,text):yield b'\1\0'*320
        engine=Engine();server,url=self.server(engine);client=HttpSpeechInput(url,'t'*32)
        self.assertIsNone(client.feed(b'\1\0'*320,meta(),client.epoch))
        self.assertEqual(server.inputs.upload['samples'],320);self.assertEqual(engine.calls,[])
        self.assertEqual(client.feed(b'\2\0'*320,meta(1,320,final=True),client.epoch),'Какого цвета лимон?')
        self.assertEqual(engine.calls,[b'\1\0'*320+b'\2\0'*320])
        from reachy_companion.autonomous.speech_adapter import HttpTTS
        self.assertEqual(b''.join(HttpTTS(url,'t'*32).stream('Жёлтый.',threading.Event())),b'\1\0'*320)

    def test_cancel_inflight_keeps_slot_busy_and_discards_late_result(self):
        entered=threading.Event();release=threading.Event();failures=[]
        class Engine:
            def transcribe(self,pcm):entered.set();release.wait(2);return 'late'
        _,url=self.server(Engine());client=HttpSpeechInput(url,'t'*32)
        def work():
            try:client.feed(b'\1\0'*320,meta(final=True),client.epoch)
            except Exception as exc:failures.append(type(exc).__name__)
        job=threading.Thread(target=work);job.start()
        try:
            self.assertTrue(entered.wait(1));client.cancel()
            self.assertTrue(job.is_alive())
        finally:release.set();job.join(2)
        if client.cleanup:client.cleanup.join(2)
        self.assertEqual(failures,['RuntimeError']);self.assertIsNone(client.ticket)

    def test_expired_prefix_result_cancels_remote_upload_and_queued_final(self):
        class Engine:
            def transcribe(self,pcm):raise AssertionError('Expired prefix must not infer')
        _,url=self.server(Engine());client=HttpSpeechInput(url,'t'*32)
        entered=threading.Event();release=threading.Event();request=client.request
        def delayed(path,body,timeout):
            result=request(path,body,timeout)
            if path=='/append':entered.set();release.wait(2)
            return result
        client.request=delayed;now=[0.]
        adapter=AudioAdapter(client,clock=lambda:now[0],continuous_input=True,streaming_input=True,result_ttl_s=.5)
        self.addCleanup(adapter.close);adapter.bind_source('source',0)
        def tick():return adapter.advance('scope',dict(binding=('agent',1,0),microphone_enabled=True,
            privacy_all=False,quiet=False,valid_until=now[0]+.3))
        def submit(turn):return adapter.submit(b'\1\0'*320,turn=turn,source_boot='source',sequence=turn['segment_index']+1,
            captured_end=now[0],authority='scope',operator_binding=('agent',1,0))
        tick();self.assertTrue(submit(meta()));tick()
        try:
            self.assertTrue(entered.wait(1));now[0]=1;tick()
            self.assertTrue(submit(meta(1,320,final=True)))
        finally:release.set();adapter.job.join(2)
        self.assertIsNone(tick());self.assertFalse(adapter.stream_queue)
        self.assertEqual(adapter.last_turn_drop,'stale_stream_worker')
        if client.cleanup:client.cleanup.join(2)
        self.assertIsNone(client.ticket)

    def test_adapter_emits_only_final_and_withdraws_queued_audio_on_privacy(self):
        class Engine:
            calls=[]
            def transcribe(self,pcm):self.calls.append(pcm);return 'Целая реплика'
        engine=Engine();_,url=self.server(engine);client=HttpSpeechInput(url,'t'*32)
        adapter=AudioAdapter(client,continuous_input=True,streaming_input=True,result_ttl_s=8)
        self.addCleanup(adapter.close);adapter.bind_source('source',0)
        def tick(privacy=False):
            return adapter.advance('scope',dict(binding=('agent',1,0),microphone_enabled=True,
                privacy_all=privacy,quiet=False,valid_until=time.monotonic()+.3))
        def submit(turn,sequence=None):
            return adapter.submit(b'\1\0'*320,turn=turn,source_boot='source',sequence=turn['segment_index']+1 if sequence is None else sequence,
                captured_end=time.monotonic(),authority='scope',operator_binding=('agent',1,0))
        tick();self.assertTrue(submit(meta()));tick();adapter.job.join(1)
        self.assertIsNone(tick());self.assertEqual(engine.calls,[])
        self.assertTrue(submit(meta(1,320,final=True)));tick();adapter.job.join(1)
        event=tick();self.assertEqual(event['text'],'Целая реплика')
        self.assertEqual(event['audio']['pcm_sha256'],hashlib.sha256(b'\1\0'*640).hexdigest())
        self.assertTrue(submit(meta(turn='b'*32),3))
        tick(True);self.assertFalse(adapter.stream_queue)
        self.assertFalse(adapter.allowed)
        self.assertEqual(len(engine.calls),1)


if __name__=='__main__':unittest.main()
