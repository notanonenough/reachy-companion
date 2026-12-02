"""Replay the same Russian WAVs through both selectable audio gateways.

This isolates capture endpoint, STT and PCM production with the existing main
model/context contract. It does not measure scheduler arbitration, physical
speaker onset, or barge-in. No microphone/device operation occurs here.
"""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import wave
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'src'))
from reachy_companion.autonomous.audio_adapter import AudioAdapter,HttpSTT
from reachy_companion.speech_input import HttpSpeechInput
from reachy_companion.autonomous.response_endpoint import TurnEndpoint,StreamingEndpoint
from reachy_companion.autonomous.speech_adapter import HttpTTS
from voice_model_compare import config_for,MeasuredBackend,listener_owned
from reachy_companion.autonomous.gateway import Gateway


def cases():
    previous=json.loads((ROOT/'tests/fixtures/voice_compare/cases.json').read_text())['cases']
    selected=[copy.deepcopy(next(c for c in previous if c['id']==name))
              for name in ('arithmetic_1','followup_1','memory_1','speaker_1')]
    lemon=copy.deepcopy(selected[0]);lemon.update(id='lemon',rubric={'required':'Спелый лимон жёлтый; одно слово'})
    lemon['input']['utterance']='Какого цвета спелый лимон? Ответь одним словом.'
    selected.insert(0,lemon)
    for case in selected:
        case['input']['state']['working']['last_input']='Synthetic Russian recording, speaker unknown: '+case['input']['utterance']
        case.pop('input_sha256',None)
    return selected


def prepare(directory):
    directory.mkdir(mode=0o700,parents=True,exist_ok=False)
    import numpy as np
    manifest=[]
    for case in cases():
        aiff=directory/(case['id']+'.aiff');wav=directory/(case['id']+'.wav')
        subprocess.run(['say','-v','Milena','-r','210','-o',str(aiff),case['input']['utterance']],check=True)
        converted=subprocess.run(['sox',str(aiff),'-t','raw','-e','signed-integer','-b','16','-L','-c','1','-r','16000','-'],
            capture_output=True,check=True).stdout
        samples=np.frombuffer(converted,dtype='<i2')
        voiced=np.flatnonzero(np.abs(samples.astype('int32'))>50)
        if not len(voiced):raise ValueError('Empty test recording')
        pcm=b'\0\0'*4800+converted[:(int(voiced[-1])+1)*2]+b'\0\0'*9600
        with wave.open(str(wav),'wb') as target:
            target.setnchannels(1);target.setsampwidth(2);target.setframerate(16000);target.writeframes(pcm)
        manifest.append(dict(case=case,file=wav.name,pcm_sha256=hashlib.sha256(pcm).hexdigest(),
            speech_end_sample=4800+int(voiced[-1])+1,speech_end_basis='last_synthetic_waveform_sample_abs_gt_50',
            frames=len(pcm)//2))
        aiff.unlink()
    (directory/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
    return manifest


def replay(item,directory,url,token,streaming):
    import webrtcvad
    with wave.open(str(directory/item['file']),'rb') as source:
        if (source.getnchannels(),source.getsampwidth(),source.getframerate())!=(1,2,16000):raise ValueError('Mono 16k required')
        pcm=source.readframes(source.getnframes())
    if hashlib.sha256(pcm).hexdigest()!=item['pcm_sha256']:raise ValueError('Corpus audio changed')
    endpoint=(StreamingEndpoint if streaming else TurnEndpoint)(webrtcvad.Vad(2),max_seconds=8 if streaming else 4,silence_frames=20)
    stt=HttpSpeechInput(url,token,timeout=15) if streaming else HttpSTT(url,token,timeout=15)
    adapter=AudioAdapter(stt,continuous_input=True,streaming_input=streaming,endpoint_v1=not streaming,result_ttl_s=15)
    adapter.bind_source('recorded-source',0);began=time.monotonic();event=None;packets=[];sequence=0
    def advance():
        nonlocal event
        now=time.monotonic()
        value=adapter.advance('recorded-scope',dict(binding=('synthetic-agent',1,0),microphone_enabled=True,
            privacy_all=False,quiet=False,valid_until=now+.3))
        if value:
            if event is not None:raise RuntimeError('Duplicate final event')
            event=value
    try:
        advance()
        # Realtime source pacing: uploads and prefix STT can overlap recording.
        for offset in range(0,len(pcm),640):
            block=pcm[offset:offset+640]
            if len(block)<640:block+=b'\0'*(640-len(block))
            capture_end=began+(offset//2+320)/16000
            while time.monotonic()<capture_end:advance();time.sleep(.002)
            for packet in endpoint.feed(block,sample_start=offset//2,captured_end=capture_end):
                sequence+=1;packets.append(dict(sequence=sequence,captured_end=capture_end,
                    sent_at=time.monotonic(),turn=packet['turn']))
                if not adapter.submit(packet['pcm'],source_boot='recorded-source',sequence=sequence,
                    captured_end=packet['captured_end'],authority='recorded-scope',operator_binding=('synthetic-agent',1,0),turn=packet['turn']):
                    raise RuntimeError('Recorded source chunk rejected')
            advance()
        recording_end=time.monotonic();deadline=recording_end+20
        while event is None and time.monotonic()<deadline:advance();time.sleep(.003)
        recognized_at=time.monotonic()
        if event is None:raise RuntimeError('No complete transcription: '+str(adapter.status()))
        return dict(event=event,recording_began=began,recording_end=recording_end,transcript_at=recognized_at,
            speech_end_at=began+item['speech_end_sample']/16000,packets=packets,
            first_upload_before_recording_end=packets[0]['sent_at']<recording_end,
            upload_receipt=dict(stt.stream_receipt) if streaming else None,
            audio_adapter=adapter.status())
    finally:
        adapter.close()
        if adapter.job:adapter.job.join(20)
        if streaming and stt.cleanup:stt.cleanup.join(20)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prepare',type=Path)
    parser.add_argument('--corpus',type=Path)
    parser.add_argument('--output',type=Path)
    parser.add_argument('--installed-root',type=Path)
    parser.add_argument('--token-file',type=Path)
    parser.add_argument('--existing-url',default='http://127.0.0.1:18961')
    parser.add_argument('--hf-url',default='http://127.0.0.1:18960')
    parser.add_argument('--llama',type=Path,default=Path.home()/'.local/bin/llama')
    args=parser.parse_args()
    if args.prepare:
        print(json.dumps(dict(prepared=len(prepare(args.prepare)),directory=str(args.prepare))));return
    if args.corpus is None:
        print(json.dumps(dict(dry_run=True,cases=[c['id'] for c in cases()],inference_calls=0)));return
    if any(x is None for x in (args.output,args.installed_root,args.token_file)):parser.error('Run requires output, installed-root and token-file')
    args.output.mkdir(mode=0o700,parents=True,exist_ok=False)
    manifest=json.loads((args.corpus/'manifest.json').read_text())
    weights=args.installed_root/'models/qwen3.5-9b/Qwen3.5-9B-Q4_K_M.gguf'
    expected=next(a['sha256'] for a in json.loads((ROOT/'deploy/current/artifacts.lock.json').read_text())['artifacts']
        if a['path']=='models/qwen3.5-9b/Qwen3.5-9B-Q4_K_M.gguf')
    if hashlib.file_digest(weights.open('rb'),'sha256').hexdigest()!=expected:raise ValueError('Model weight changed')
    token=args.token_file.read_text().strip();report=dict(mode='recorded_audio_gateways',physical_onset_measured=False,
        model_sha256=expected,results=[],scope=__doc__)
    with (args.output/'llama.log').open('wb') as log:
        process=subprocess.Popen([str(args.llama),'serve','-m',str(weights),'--host','127.0.0.1','--port','18941',
            '-c','8192','-np','1','-ngl','99','--alias','voice-compare-9b','--reasoning','off','--cache-ram','512'],stdout=log,stderr=log)
        try:
            from urllib.request import urlopen
            deadline=time.monotonic()+90
            while True:
                if process.poll() is not None:raise RuntimeError('Own model process exited')
                try:
                    if listener_owned(process,18941):
                        with urlopen('http://127.0.0.1:18941/health',timeout=1) as response:
                            if response.status==200:break
                except OSError:pass
                if time.monotonic()>deadline:raise TimeoutError('Model readiness')
                time.sleep(.1)
            backend=MeasuredBackend(config_for('9b',18941,expected),process,18941);gateway=Gateway(backend)
            # Identical model warmup; cache disabled on every measured call.
            gateway.generate('main',cases()[0]['input'],request_id='speech-warmup')
            for index,item in enumerate(manifest):
                order=(False,True) if index%2==0 else (True,False)
                for streaming in order:
                    record=dict(case_id=item['case']['id'],path='hf_stream_v2' if streaming else 'existing_endpoint_v1',
                        input=item['case']['input']['utterance'],pcm_sha256=item['pcm_sha256'],state='failed')
                    try:
                        url=args.hf_url if streaming else args.existing_url
                        result=replay(item,args.corpus,url,token,streaming);record.update(result)
                        prompt=copy.deepcopy(item['case']['input']);prompt['utterance']=result['event']['text']
                        prompt['state']['working']['last_input']='Synthetic Russian recording, speaker unknown: '+prompt['utterance']
                        record['model_input']=prompt;model_start=time.monotonic()
                        response=gateway.generate('main',prompt,request_id=record['path']+'-'+record['case_id'])
                        record.update(response=response,model_s=time.monotonic()-model_start,native=backend.native)
                        output_pcm=bytearray();first=None
                        for block in HttpTTS(url,token,timeout=30).stream(response['output'],threading.Event()):
                            if first is None:first=time.monotonic()
                            output_pcm.extend(block)
                        if first is None:raise RuntimeError('No first PCM')
                        record.update(first_pcm_at=first,end_speech_to_first_pcm_s=first-result['speech_end_at'],
                            capture_final_to_first_pcm_s=first-result['packets'][-1]['captured_end'],
                            output_pcm_sha256=hashlib.sha256(output_pcm).hexdigest(),state='complete')
                        with wave.open(str(args.output/(record['case_id']+'-'+record['path']+'.wav')),'wb') as out:
                            out.setnchannels(1);out.setsampwidth(2);out.setframerate(16000);out.writeframes(output_pcm)
                    except Exception as exc:record.update(error=type(exc).__name__+': '+str(exc)[:256])
                    report['results'].append(record)
                    (args.output/'results.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
                    print(json.dumps({k:record.get(k) for k in ('case_id','path','state','end_speech_to_first_pcm_s','error')},ensure_ascii=False),flush=True)
        finally:
            process.terminate()
            try:process.wait(15)
            except subprocess.TimeoutExpired:process.kill();process.wait(5)
            report['model_exit_code']=process.returncode
            (args.output/'results.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')


if __name__=='__main__':main()
