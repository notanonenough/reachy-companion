"""Local HF speech handlers behind Companion's audio gateways.

The Hub keeps the existing model/context/memory and playback admission path.
HF's WebSocket commit does not bypass its VAD; external robot boundaries enter
the STT handler as final VADAudio instead. No robot SDK or cloud inference.
"""
import argparse
import base64
import hmac
import json
import os
from pathlib import Path
from queue import Queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .speech_input import SpeechInput
from .transcription import TranscriptionBusy


class HFSpeech:
    def __init__(self,config):
        os.environ['HF_HUB_OFFLINE']='1'
        from speech_to_speech.pipeline.console import console
        from speech_to_speech.STT.faster_whisper_handler import FasterWhisperSTTHandler
        console.quiet=True
        self.stop=threading.Event();self.piper=ExistingSpeech(config)
        existing=self.piper.pipeline.stt
        if existing.settings['backend']!='faster_whisper':
            raise ValueError('HF comparison requires the configured local Faster Whisper')
        class CompanionWhisper(FasterWhisperSTTHandler):
            def setup(handler):
                handler.model=existing.model;handler.start_language=existing.settings['language']
                handler.gen_kwargs={key:existing.settings[key] for key in
                    ('language','beam_size','initial_prompt','vad_filter','no_speech_threshold','log_prob_threshold')}
                handler.gen_kwargs.update(condition_on_previous_text=False,temperature=0)
        self.stt=CompanionWhisper(self.stop,Queue(),Queue())

    def transcribe(self,pcm):
        import numpy as np
        from speech_to_speech.pipeline.messages import VADAudio,Transcription
        parts=[item.text for item in self.stt.process(VADAudio(
            audio=np.frombuffer(pcm,dtype='<i2').astype(np.float32)/32768,mode='final'))
            if isinstance(item,Transcription)]
        text=' '.join(parts).strip()
        if len(text)>1024:raise ValueError('Recognition text cap')
        return text

    def synthesize(self,text):
        yield from self.piper.synthesize(text)


class ExistingSpeech:
    """The installed recognition and output conversion, for a matched baseline."""
    def __init__(self,config):
        from .voice import Pipeline
        self.pipeline=Pipeline(config)
    def transcribe(self,pcm):return self.pipeline.transcribe(pcm)
    def synthesize(self,text):
        for event in self.pipeline.audio_events([dict(text=text,emotion='neutral',gesture='auto')]):
            if event['type']=='audio':yield base64.b64decode(event['pcm_base64'],validate=True)


def create_server(engine,token,*,port=18960):
    if not isinstance(token,str) or len(token)<32:raise ValueError('Worker token required')
    inputs=SpeechInput();tts_lock=threading.Lock()

    class Server(ThreadingHTTPServer):
        daemon_threads=True
        def __init__(self,*args):
            self.capacity=threading.BoundedSemaphore(8);super().__init__(*args)
        def process_request(self,request,address):
            if not self.capacity.acquire(False):request.close();return
            try:super().process_request(request,address)
            except BaseException:self.capacity.release();raise
        def process_request_thread(self,request,address):
            try:super().process_request_thread(request,address)
            finally:self.capacity.release()
        def service_actions(self):inputs.expire()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def setup(self):super().setup();self.connection.settimeout(2)
        def authorized(self):
            return hmac.compare_digest(self.headers.get('Authorization','').encode(),('Bearer '+token).encode())
        def reply(self,code,value):
            body=json.dumps(value,ensure_ascii=False).encode()
            self.send_response(code);self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        def do_GET(self):
            if not self.authorized():self.reply(401,dict(error='unauthorized'));return
            if self.path!='/status':self.reply(404,dict(error='not_found'));return
            self.reply(200,dict(backend=type(engine).__name__,input_protocol='stream_v2',stt=inputs.slot.status(),
                tts_execution_busy=tts_lock.locked(),cloud_inference=False))
        def do_POST(self):
            if not self.authorized():self.reply(401,dict(error='unauthorized'));return
            streaming=False
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=(350000 if self.path=='/transcribe' else 32768):raise ValueError('Request cap')
                raw=self.rfile.read(size)
                if len(raw)!=size:raise ValueError('Incomplete request')
                body=json.loads(raw)
                if type(body) is not dict:raise ValueError('Object required')
                if self.path in ('/speech-input/reserve','/transcribe/reserve'):
                    if body:raise ValueError('Empty reservation required')
                    result=inputs.reserve()
                elif self.path in ('/speech-input/cancel','/transcribe/settle'):
                    result=inputs.clear(body['execution'] if 'execution' in body else body)
                elif self.path=='/speech-input/append':
                    result=inputs.append(body['execution'],base64.b64decode(body['pcm_base64'],validate=True),body['turn'])
                elif self.path=='/speech-input/commit':result=inputs.commit(body['execution'],engine.transcribe)
                elif self.path=='/transcribe':
                    pcm=base64.b64decode(body['pcm_base64'],validate=True)
                    if not pcm or len(pcm)%2 or len(pcm)>256000:raise ValueError('PCM cap')
                    ticket=body['execution']
                    result=inputs.slot.run(ticket,lambda:dict(execution=ticket,transcript=engine.transcribe(pcm)))
                elif self.path=='/stream/say':
                    text=body['text']
                    if type(text) is not str or not 0<len(text)<=512:raise ValueError('Speech text cap')
                    if not tts_lock.acquire(False):raise TranscriptionBusy('TTS busy')
                    try:
                        self.send_response(200);self.send_header('Content-Type','application/x-ndjson');self.end_headers();streaming=True
                        samples=0
                        for pcm in engine.synthesize(text):
                            if len(pcm)%2:raise ValueError('Incomplete S16LE')
                            for offset in range(0,len(pcm),8192):
                                block=pcm[offset:offset+8192];samples+=len(block)//2
                                if samples>16000*30:raise ValueError('TTS duration cap')
                                self.wfile.write((json.dumps(dict(type='audio',sample_rate=16000,channels=1,format='S16_LE',
                                    pcm_base64=base64.b64encode(block).decode()))+'\n').encode());self.wfile.flush()
                        if samples==0:raise RuntimeError('No synthesized audio')
                        self.wfile.write(b'{"type":"done","ok":true}\n');self.wfile.flush()
                    finally:tts_lock.release()
                    return
                else:self.reply(404,dict(error='not_found'));return
                self.reply(200,result)
            except (BrokenPipeError,ConnectionResetError,TimeoutError):pass
            except Exception as exc:
                if not streaming:self.reply(409 if isinstance(exc,TranscriptionBusy) else 400,dict(error=type(exc).__name__))
                # Closing an incomplete NDJSON stream is a failure, never done.
    server=Server(('127.0.0.1',port),Handler);server.inputs=inputs
    return server


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--backend',choices=('hf','existing'),default='hf')
    parser.add_argument('--token-file',type=Path,required=True)
    parser.add_argument('--port',type=int,default=18960)
    args=parser.parse_args()
    from .config import Config
    engine=(HFSpeech if args.backend=='hf' else ExistingSpeech)(Config(args.config))
    server=create_server(engine,args.token_file.read_text().strip(),port=args.port)
    try:server.serve_forever(.1)
    finally:server.server_close()


if __name__=='__main__':main()
