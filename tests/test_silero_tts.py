import contextlib
import copy
import hashlib
import io
import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import Mock,patch
import wave

import numpy as np
from reachy_companion.silero_tts import SileroVoice,normalize,validate_settings


def settings():return dict(backend='silero',pitch_cents=0,playback_eq={'enabled':False},
    synthesis=dict(volume=1,length_scale=1),silero=dict(path='model.pt',sha256='a'*64,speaker='xenia'))


class SileroTests(unittest.TestCase):
    def test_native_selected_voice_rejects_old_pitch_eq_pace_or_bad_model_binding(self):
        validate_settings(settings());validate_settings(dict(backend='piper'))
        for field,value in [('pitch_cents',160),('playback_eq',{'enabled':True}),('synthesis',dict(volume=.9,length_scale=1)),
                ('synthesis',dict(volume=1,length_scale=1.08)),('backend','remote')]:
            cfg=settings();cfg[field]=value
            with self.subTest(field=field,value=value),self.assertRaises(ValueError):validate_settings(cfg)
        for key,value in [('speaker','unknown'),('sha256',''),('path','')]:
            cfg=settings();cfg['silero'][key]=value
            with self.assertRaises(ValueError):validate_settings(cfg)

    def test_unverified_weights_fail_before_torch_import_or_model_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'weights.pt';path.write_bytes(b'model')
            fake=types.SimpleNamespace(package=types.SimpleNamespace(PackageImporter=Mock()))
            with patch.dict('sys.modules',{'torch':fake}),self.assertRaisesRegex(ValueError,'SHA256'):
                SileroVoice(path,'0'*64,'xenia')
            fake.package.PackageImporter.assert_not_called()

    def voice(self,array):
        directory=tempfile.TemporaryDirectory();self.addCleanup(directory.cleanup)
        path=Path(directory.name)/'weights.pt';path.write_bytes(b'fixture')
        class Tensor:
            def detach(self):return self
            def cpu(self):return self
            def numpy(self):return array
        model=Mock();model.apply_tts.return_value=Tensor()
        torch=types.SimpleNamespace(set_num_threads=Mock(),device=lambda name:name,inference_mode=contextlib.nullcontext,
            package=types.SimpleNamespace(PackageImporter=Mock(return_value=types.SimpleNamespace(load_pickle=lambda *_:model))))
        patcher=patch.dict('sys.modules',{'torch':torch});patcher.start();self.addCleanup(patcher.stop)
        with patch('reachy_companion.silero_tts.shutil.which',return_value='/local/ffmpeg'):
            voice=SileroVoice(path,hashlib.sha256(b'fixture').hexdigest(),'xenia')
        return voice,model

    def test_real_chunk_and_wav_contract_preserves_text_speaker_and_missing_alignment(self):
        voice,model=self.voice(np.array([-.2,0.,.2],dtype=np.float32))
        pcm=b'\1\0'*1600
        with patch('reachy_companion.silero_tts.normalize',return_value=pcm) as normal:
            chunk=next(voice.synthesize('Привет.',include_alignments=True))
            self.assertEqual(chunk.audio_int16_bytes,pcm);self.assertEqual(chunk.sample_rate,16000)
            self.assertIsNone(chunk.phoneme_alignments)
            self.assertEqual(model.apply_tts.call_args.kwargs,dict(text='Привет.',speaker='xenia',sample_rate=48000))
            self.assertEqual(normal.call_args.args[1],48000)
            out=io.BytesIO()
            with wave.open(out,'wb') as w:voice.synthesize_wav('Другая фраза.',w)
        with wave.open(io.BytesIO(out.getvalue())) as w:
            self.assertEqual((w.getnchannels(),w.getsampwidth(),w.getframerate()),(1,2,16000))
            self.assertEqual(w.readframes(1600),pcm)

    def test_invalid_model_waveform_never_emits_pcm(self):
        for array in (np.array([]),np.array([np.nan]),np.zeros((2,2)),np.zeros(48000*30+1)):
            voice,_=self.voice(array)
            with patch('reachy_companion.silero_tts.normalize') as normal,self.assertRaises(ValueError):
                list(voice.synthesize('Тест.'))
            normal.assert_not_called()

    def test_two_pass_loudness_uses_measured_values_and_never_adds_pitch_eq_or_tempo(self):
        stats=dict(input_i='-21.2',input_tp='-4',input_lra='2',input_thresh='-31.2',target_offset='.1')
        calls=[]
        def run(args,**kwargs):
            calls.append((args,kwargs));return types.SimpleNamespace(stderr=json.dumps(stats).encode(),stdout=b'\1\0'*400)
        self.assertEqual(normalize(b'\1\0'*1600,48000,run=run),b'\1\0'*400)
        self.assertEqual(len(calls),2);self.assertIn('measured_I=-21.2',calls[1][0][calls[1][0].index('-af')+1])
        self.assertNotIn('equalizer',str(calls));self.assertNotIn('pitch',str(calls));self.assertNotIn('tempo',str(calls))
        stats['input_i']='-inf'
        with self.assertRaises(ValueError):normalize(b'\1\0'*1600,48000,run=run)


if __name__=='__main__':unittest.main()
