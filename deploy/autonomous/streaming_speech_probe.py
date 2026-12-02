"""One finite hardware turn via the normal audio/model/playback adapters.

Run on Hub against a separately started finite device owner and local Mac
gateways. No motor calls, persistent memory writes or production installation.
Acoustic recording is independent; consumed PCM is not audible sound evidence.
"""
import argparse
import copy
import json
from pathlib import Path
import signal
import sys
import threading
import time
import wave
from urllib.request import Request,urlopen
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'src'))
from reachy_companion.config import Config
from reachy_companion.autonomous.audio_adapter import AudioAdapter
from reachy_companion.speech_input import HttpSpeechInput
from reachy_companion.autonomous.audio_peer import PeerClient,PeerLease,AudioPolling,RemotePCM
from reachy_companion.autonomous.playback import Playback
from reachy_companion.autonomous.speech_adapter import SpeechAdapter,HttpTTS
from reachy_companion.autonomous.voice_chain import checked_final
from types import SimpleNamespace


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--context',type=Path,required=True)
    parser.add_argument('--controller',required=True)
    parser.add_argument('--peer-url',default='http://127.0.0.1:18780')
    parser.add_argument('--peer-stop-port',type=int,default=18781)
    parser.add_argument('--worker-url',default='http://127.0.0.1:18960')
    parser.add_argument('--model-url',default='http://127.0.0.1:18970')
    parser.add_argument('--duration',type=float,default=25)
    args=parser.parse_args()
    if args.output.exists() or not 1<=args.duration<=30:raise ValueError('Fresh bounded probe required')
    args.output.mkdir(mode=0o700)
    cfg=Config(args.config);client=PeerClient(args.peer_url,cfg.token,args.controller)
    initial=client.call('/status')
    if initial['lifetime']!='finite' or initial['audio_protocol']!='stream_v2' or initial['closed']:
        raise ValueError('Fresh finite streaming source required')
    source=initial['source_boot'];authority='finite-probe:'+source
    stop=threading.Event()
    for sig in (signal.SIGTERM,signal.SIGINT):signal.signal(sig,lambda *_:stop.set())
    def call(url,body=None):
        req=Request(url,data=None if body is None else json.dumps(body).encode(),headers={
            'Authorization':'Bearer '+cfg.token,'Content-Type':'application/json'})
        with urlopen(req,timeout=20) as response:return json.load(response)
    stt=HttpSpeechInput(args.worker_url,cfg.token,timeout=15)
    audio=AudioAdapter(stt,continuous_input=True,streaming_input=True,result_ttl_s=15)
    poller=AudioPolling(client,audio,source,persistent=True)
    playback=Playback(RemotePCM(client,stop_port=args.peer_stop_port,source_boot=source),chunk_frames=4096)
    class RecordedTTS(HttpTTS):
        pcm=bytearray();first=None
        def stream(self,text,cancel):
            for block in super().stream(text,cancel):
                if self.first is None:self.first=time.monotonic()
                self.pcm.extend(block);yield block
    tts=RecordedTTS(args.worker_url,cfg.token,timeout=20)
    speech=SpeechAdapter(playback,tts,lambda:call(cfg['network']['agent_url']+'/operator'))
    speech.advance(authority);lease=PeerLease(client,progress_timeout_s=.2)
    report=dict(mode='finite_streaming_hardware',physical_onset_measured=False,source_boot=source,motor_commands=0,
        started_at=time.monotonic(),clock_basis='hub_monotonic',events=[],errors=[])
    status_job=None;status_box={};latest=None;status_start=latest_start=next_status=0
    model_job=None;model_box={};proposed=False;event=None
    def refresh():
        try:status_box['value']=client.call('/status')
        except Exception as exc:status_box['error']=type(exc).__name__
    try:
        while not stop.is_set() and time.monotonic()-report['started_at']<args.duration:
            now=time.monotonic();lease.tick()
            if status_job and not status_job.is_alive():
                latest=status_box.get('value');latest_start=status_start;status_job=None
            if status_job is None and now>=next_status:
                status_box={};status_start=now;next_status=now+.05
                status_job=threading.Thread(target=refresh,daemon=True);status_job.start()
            # Use the same independently refreshed operator receipt as normal
            # Companion. A delayed diagnostic /status must never renew or
            # repeatedly withdraw microphone authority.
            operator=speech.operator_view()
            value=audio.advance(authority,operator);poller.advance(authority,operator)
            if audio.allowed and 'ready_at' not in report:
                report['ready_at']=now
                (args.output/'ready.json').write_text(json.dumps(dict(ready=True,source_boot=source)))
                print('READY',flush=True)
            if value and event is None:
                event=value;report['events'].append(dict(at=now,event=value));report['upload_receipt']=dict(stt.stream_receipt)
                prompt=copy.deepcopy(json.loads(args.context.read_text()));prompt['utterance']=value['text']
                prompt['state']['working']['last_input']='Finite hardware test, speaker unknown: '+value['text']
                report['model_input']=prompt
                def generate():
                    try:model_box['response']=call(args.model_url+'/main',dict(request_id=source,data=prompt))
                    except Exception as exc:model_box['error']=type(exc).__name__
                model_job=threading.Thread(target=generate,daemon=True);model_job.start()
            if model_job and not model_job.is_alive() and not proposed:
                if model_box.get('error'):raise RuntimeError(model_box['error'])
                response=model_box['response'];checked_final(SimpleNamespace(prompt=report['model_input']),
                    response['output'],response['completion_provenance'])
                report['model_response']=response
                speech.execute(dict(text=response['output'],authority=authority,request_id=source,deadline=now+10))
                proposed=True
            current=speech.status()
            if proposed and current['receipts'] and not current['execution_busy']:
                report['completed_at']=now;break
            if latest and latest['closed']:raise RuntimeError('Device owner closed: '+str(latest['close_reason']))
            time.sleep(.003)
    except Exception as exc:report['errors'].append(type(exc).__name__+': '+str(exc)[:128])
    finally:
        report['before_stop']=dict(audio=audio.status(),speech=speech.status(),lease=lease.status())
        speech.close();audio.close();poller.close();lease.close()
        try:report['device_stop']=client.at_port(args.peer_stop_port).call('/stop',source_boot=source)
        except Exception as exc:report['errors'].append('stop:'+type(exc).__name__)
        for job in (model_job,status_job,audio.job,speech.worker,speech.cancel_job,stt.cleanup,lease.worker):
            if job:job.join(20)
        report.update(first_pcm_at=tts.first,after_stop=dict(audio=audio.status(),speech=speech.status(),lease=lease.status()))
        if tts.pcm:
            with wave.open(str(args.output/'producer.wav'),'wb') as out:
                out.setnchannels(1);out.setsampwidth(2);out.setframerate(16000);out.writeframes(tts.pcm)
        (args.output/'hub.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps(dict(completed='completed_at' in report,errors=report['errors'],first_pcm_at=tts.first)),flush=True)


if __name__=='__main__':main()
