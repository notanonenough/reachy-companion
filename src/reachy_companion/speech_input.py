"""Bounded external-endpoint uploads. No VAD or permission authority on the Mac.

One expiring reservation shares the recognizer execution slot with whole-file
STT. A lost upload is discarded; a timed-out inference stays occupied until a
terminal receipt. Neither timeout nor cancel claims to stop native inference.
"""
import base64
import hashlib
import threading
import time
from .transcription import TranscriptionSlot, checked_execution
from .autonomous.audio_adapter import HttpSTT
from .autonomous.audio_turn import segment


class SpeechInput:
    def __init__(self, slot=None, *, clock=time.monotonic):
        self.clock=clock;self.slot=slot or TranscriptionSlot(clock=clock)
        self.lock=threading.Lock();self.upload=None

    def expire(self):
        with self.lock,self.slot.lock:
            self.slot.expire()
            if self.upload and (not self.slot.active or self.slot.active['ticket']!=self.upload['execution']
                    or self.clock()>=self.upload['deadline']):self.upload=None

    def reserve(self):
        with self.lock:
            ticket=self.slot.reserve()
            self.upload=dict(execution=ticket,parts=[],last=None,start=None,deadline=self.clock()+10,
                received_first_at=None,samples=0,hash=hashlib.sha256())
            return dict(execution=ticket)

    def clear(self,ticket):
        with self.lock:
            if self.upload and self.upload['execution']==ticket:self.upload=None
        return self.slot.settle(ticket)

    def append(self,ticket,pcm,turn):
        checked_execution(ticket);turn=segment(turn,len(pcm)//2)
        if turn['version']!=2 or not pcm or len(pcm)%2:raise ValueError('Streaming PCM required')
        with self.lock,self.slot.lock:
            self.slot.expire();upload=self.upload;active=self.slot.active
            if (not upload or upload['execution']!=ticket or not active or active['ticket']!=ticket
                    or active['state']!='reserved' or self.clock()>=upload['deadline']):
                raise ValueError('Speech input expired or revoked')
            previous=upload['last']
            if (previous is None and turn['segment_index']!=0 or previous is not None and (
                    previous['final'] or previous['turn_id']!=turn['turn_id']
                    or turn['segment_index']!=previous['segment_index']+1 or turn['sample_start']!=previous['sample_end'])
                    or upload['samples']+len(pcm)//2>128000 or turn['end_reason']=='limit'):
                raise ValueError('Incomplete or capped speech input')
            now=self.clock()
            if previous is None:upload.update(start=turn['sample_start'],received_first_at=now)
            upload['parts'].append(pcm);upload['hash'].update(pcm);upload['samples']+=len(pcm)//2
            upload['last']=turn
            active['deadline']=min(upload['deadline'],now+1)
            return dict(execution=ticket,segment_index=turn['segment_index'],received_samples=upload['samples'])

    def commit(self,ticket,transcribe):
        with self.lock:
            upload=self.upload
            if (not upload or upload['execution']!=ticket or not upload['last'] or not upload['last']['final']
                    or upload['last']['end_reason']!='silence' or self.clock()>=upload['deadline']):
                raise ValueError('Robot final required before transcription')
            pcm=b''.join(upload['parts']);self.upload=None
        started=self.clock()
        return self.slot.run(ticket,lambda:dict(execution=ticket,transcript=transcribe(pcm),
            pcm_sha256=upload['hash'].hexdigest(),samples=upload['samples'],
            first_input_at=upload['received_first_at'],commit_at=started,clock_basis='mac_monotonic'))


class HttpSpeechInput(HttpSTT):
    """Hub client; cancel() only changes a local fence and schedules settlement."""
    def __init__(self,url,token,*,timeout=15):
        super().__init__(url,token,timeout=timeout)
        self.url=url.rstrip('/')+'/speech-input';self.epoch=0;self.ticket=None;self.turn_id=None
        self.lock=threading.RLock();self.operation=threading.Lock();self.cleanup=None
        self.stream_receipt={};self.pcm_hash=None;self.samples=0

    def cancel(self):
        with self.lock:
            self.epoch+=1
            if self.ticket is None or self.cleanup and self.cleanup.is_alive():return
            ticket=dict(self.ticket)
            def settle():
                with self.operation:self._settle(ticket)
            self.cleanup=threading.Thread(target=settle,daemon=True);self.cleanup.start()

    def _settle(self,ticket):
        self.waiting_terminal=True
        try:
            while True:
                try:
                    result=self.request('/cancel',dict(execution=ticket),1)
                    if result.get('execution')==ticket and result.get('terminal') is True:break
                except Exception:pass
                time.sleep(.1)
        finally:
            with self.lock:
                if self.ticket==ticket:self.ticket=None;self.turn_id=None
            self.waiting_terminal=False

    def feed(self,pcm,turn,epoch):
        with self.operation:
            with self.lock:
                if epoch!=self.epoch:raise RuntimeError('Upload withdrawn')
            if turn['segment_index']==0:
                if self.ticket is not None:self._settle(self.ticket)
                ticket=checked_execution(self.request('/reserve',{},1)['execution'])
                with self.lock:self.ticket=ticket;self.turn_id=turn['turn_id']
                self.stream_receipt={};self.pcm_hash=hashlib.sha256();self.samples=0
            ticket=self.ticket
            if ticket is None or turn['turn_id']!=self.turn_id:raise RuntimeError('Missing upload prefix')
            try:
                with self.lock:
                    if epoch!=self.epoch:raise RuntimeError('Upload withdrawn')
                started=time.monotonic()
                receipt=self.request('/append',dict(execution=ticket,turn=turn,
                    pcm_base64=base64.b64encode(pcm).decode()),1)
                if receipt.get('execution')!=ticket or receipt.get('segment_index')!=turn['segment_index']:
                    raise ValueError('Upload receipt mismatch')
                self.pcm_hash.update(pcm);self.samples+=len(pcm)//2
                if turn['segment_index']==0:
                    self.stream_receipt.update(first_append_started_at=started,first_append_ack_at=time.monotonic(),
                        clock_basis='hub_client_monotonic')
                if not turn['final']:return None
                with self.lock:
                    if epoch!=self.epoch:raise RuntimeError('Upload withdrawn')
                receipt=self.request('/commit',dict(execution=ticket),self.timeout)
                if (receipt.get('execution')!=ticket or receipt.get('pcm_sha256')!=self.pcm_hash.hexdigest()
                        or receipt.get('samples')!=self.samples):raise ValueError('Recognition receipt mismatch')
                self.stream_receipt.update(mac_first_input_at=receipt.get('first_input_at'),mac_commit_at=receipt.get('commit_at'),
                    pcm_sha256=receipt['pcm_sha256'],samples=receipt['samples'])
                with self.lock:
                    self.ticket=None;self.turn_id=None
                    if epoch!=self.epoch:raise RuntimeError('Recognition withdrawn')
                return self.receipt_text(receipt)
            except BaseException:
                self._settle(ticket)
                raise
