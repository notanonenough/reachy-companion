"""Explicit finite recording source; never relabelled as microphone capture."""
from pathlib import Path
import time
import wave


class RecordedCapture:
    def __init__(self,path,*,clock=time.monotonic):
        with wave.open(str(Path(path)),'rb') as source:
            if (source.getnchannels(),source.getsampwidth(),source.getframerate())!=(1,2,16000):
                raise ValueError('Recording must be mono S16LE 16 kHz')
            if not 1<=source.getnframes()<=128000:raise ValueError('Recording capped at eight seconds')
            self.pcm=source.readframes(source.getnframes())
        self.clock=clock;self.started=clock();self.position=0;self.closed=False
        self.calls=0;self.call_seconds=self.max_call_seconds=0

    def read(self):
        self.calls+=1
        if self.closed:return None
        # Keep the local detector running through real silence after EOF.
        if self.clock()<self.started+(self.position+320)/16000:return None
        mono=self.pcm[self.position*2:(self.position+320)*2].ljust(640,b'\0')
        stereo=b''.join(mono[i:i+2]*2 for i in range(0,640,2))
        self.position+=320
        return dict(pcm=stereo,frames=320,captured_end=self.started+self.position/16000,
                    provenance='paced_recording_source_clock')

    def close(self):self.closed=True;self.pcm=b'';return True
