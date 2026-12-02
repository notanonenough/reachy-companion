"""Local, hash-pinned Silero speech in the existing PCM/WAV output contract."""
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import threading

SPEAKERS=('aidar','baya','kseniya','xenia','eugene')


def validate_settings(tts):
    backend=tts.get('backend','piper')
    if backend not in ('piper','silero'):raise ValueError('Known local TTS backend required')
    if backend=='piper':return
    value=tts.get('silero')
    if (type(value) is not dict or set(value)!={'path','sha256','speaker'}
            or type(value['path']) is not str or not value['path']
            or type(value['sha256']) is not str or not re.fullmatch('[0-9a-f]{64}',value['sha256'])
            or value['speaker'] not in SPEAKERS):raise ValueError('Pinned local Silero model and speaker required')
    if (tts['pitch_cents']!=0 or tts.get('playback_eq',{}).get('enabled')
            or tts['synthesis']['length_scale']!=1 or tts['synthesis']['volume']!=1):
        raise ValueError('Selected natural Silero voice requires native pace/pitch, no EQ and unit gain')


@dataclass(frozen=True)
class PCMChunk:
    audio_int16_bytes: bytes
    sample_rate: int = 16000
    sample_channels: int = 1
    sample_width: int = 2
    phoneme_alignments: object = None


def normalize(pcm,rate,*,run=subprocess.run,ffmpeg='ffmpeg'):
    """Two-pass speech loudness only. No EQ, tempo or pitch processing."""
    args=[ffmpeg,'-hide_banner','-nostats','-f','s16le','-ar',str(rate),'-ac','1','-i','pipe:0']
    first=run(args+['-af','loudnorm=I=-20:TP=-3:LRA=11:print_format=json','-f','null','-'],
        input=pcm,capture_output=True,check=True,timeout=15)
    matches=re.findall(rb'\{[^{}]+\}',first.stderr)
    if not matches:raise ValueError('Measured loudness required')
    stats=json.loads(matches[-1]);keys=('input_i','input_tp','input_lra','input_thresh','target_offset')
    values={key:float(stats[key]) for key in keys}
    if any(not math.isfinite(v) or abs(v)>200 for v in values.values()):raise ValueError('Finite loudness measurements required')
    effect=('loudnorm=I=-20:TP=-3:LRA=11:linear=true:measured_I={input_i}:measured_TP={input_tp}'
        ':measured_LRA={input_lra}:measured_thresh={input_thresh}:offset={target_offset}').format(**values)
    result=run(args+['-af',effect,'-ar','16000','-ac','1','-f','s16le','pipe:1'],
        input=pcm,capture_output=True,check=True,timeout=15).stdout
    if not result or len(result)%2 or len(result)>16000*2*30:raise ValueError('Bounded normalized PCM required')
    return result


class SileroVoice:
    def __init__(self,path,sha256,speaker):
        if speaker not in SPEAKERS:raise ValueError('Known Silero speaker required')
        with Path(path).open('rb') as source:
            if hashlib.file_digest(source,'sha256').hexdigest()!=sha256:raise ValueError('Silero model SHA256 mismatch')
        self.ffmpeg=shutil.which('ffmpeg')
        if self.ffmpeg is None:raise RuntimeError('ffmpeg is required for selected voice loudness')
        import torch
        torch.set_num_threads(4)
        self.model=torch.package.PackageImporter(str(path)).load_pickle('tts_models','model')
        self.model.to(torch.device('cpu'));self.speaker=speaker;self.lock=threading.Lock()
        self.identity=dict(backend='silero',model='v5_6_ru',model_sha256=sha256,speaker=speaker,
            sample_rate=16000,normalization_lufs=-20,pitch_cents=0,playback_eq=False)
        # Initialize model kernels before /health can report idle.
        with torch.inference_mode():self.model.apply_tts(text='Готово.',speaker=speaker,sample_rate=48000)

    def synthesize(self,text,*,syn_config=None,include_alignments=False):
        if type(text) is not str or not 0<len(text)<=1024:raise ValueError('Bounded Silero text required')
        import torch
        import numpy as np
        with self.lock,torch.inference_mode():
            audio=self.model.apply_tts(text=text,speaker=self.speaker,sample_rate=48000)
            samples=audio.detach().cpu().numpy()
            if samples.ndim!=1 or not 0<len(samples)<=48000*30 or not np.isfinite(samples).all():
                raise ValueError('Bounded finite Silero waveform required')
            raw=np.clip(samples*32767,-32768,32767).astype('<i2').tobytes()
            pcm=normalize(raw,48000,ffmpeg=self.ffmpeg)
        # Silero supplies no word/phoneme alignment. Existing estimated cues
        # remain explicitly labelled estimated, never invented timestamps.
        yield PCMChunk(pcm)

    def synthesize_wav(self,text,wav_file,*,syn_config=None):
        wav_file.setnchannels(1);wav_file.setsampwidth(2);wav_file.setframerate(16000)
        for chunk in self.synthesize(text,syn_config=syn_config):wav_file.writeframes(chunk.audio_int16_bytes)
