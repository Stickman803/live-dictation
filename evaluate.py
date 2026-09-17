"""Local voice-sample review, verified-reference scoring, and headless pipeline replay.

Replay never opens the microphone or injects text. Collection is enabled explicitly with
live.py --collect-eval N. Edit each sample JSON's reference after listening to its WAV and
set verified_reference=true. Predictions are never used as their own ground truth.
"""
import argparse
import json
import re
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace


def words(text):
    return re.findall(r"\b[\w]+(?:'[\w]+)*\b", text.casefold())


def distance(reference, prediction):
    previous = list(range(len(prediction) + 1))
    for i, a in enumerate(reference, 1):
        row = [i]
        for j, b in enumerate(prediction, 1):
            row.append(min(row[-1] + 1, previous[j] + 1, previous[j - 1] + (a != b)))
        previous = row
    return previous[-1]


def score(folder):
    results, unreviewed = [], []
    for path in sorted(Path(folder).glob('*.json')):
        if path.name == 'collection.json':
            continue
        sample = json.loads(path.read_text(encoding='utf-8'))
        if not sample.get('verified_reference'):
            unreviewed.append(path.name)
            continue
        reference, prediction = words(sample['reference']), words(sample['prediction'])
        errors = distance(reference, prediction)
        results.append({'sample': path.name, 'words': len(reference), 'errors': errors,
                        'wer': errors / len(reference) if reference else None,
                        'capture_error': sample.get('error')})
    n = sum(r['words'] for r in results)
    return {'scored': results, 'unreviewed': unreviewed,
            'reference_words': n, 'wer': sum(r['errors'] for r in results) / n if n else None,
            'normalization': 'case and punctuation ignored; numbers are not rewritten'}


def replay(audio_path, engine='nemotron'):
    import numpy as np
    import live
    from dictation_core import StreamingVocabulary
    with wave.open(str(audio_path), 'rb') as fh:
        if (fh.getframerate(), fh.getnchannels(), fh.getsampwidth()) != (16000, 1, 2):
            raise ValueError('Replay expects 16 kHz mono PCM16 WAV')
        audio = np.frombuffer(fh.readframes(fh.getnframes()), np.int16).astype(np.float32) / 32768
    args = SimpleNamespace(engine=engine, mic='file', mic_name='file', threads=1,
                           provider='cpu', pause=550, min_phrase=.35, gate_ms=150, guard=True,
                           reset_after=0, keep_fillers=False, max_phrase=12, soft_phrase=8,
                           stream_every=.6, stream=True, commit_lag=.55,
                           vocab=str(Path(live.HERE) / 'vocab.txt'), vocab_extra=[])
    d = live.Dictation(args)
    d.ui = SimpleNamespace(set=lambda state: None, level=0)
    d.save_recovery = lambda text: None
    d.vocabulary = StreamingVocabulary([args.vocab])
    d.load()
    d.on, d.gen = True, 1
    d.finished.clear()
    def feed():
        for i in range(0, len(audio), live.HOP):
            hop = audio[i:i + live.HOP]
            if len(hop) < live.HOP:
                hop = np.pad(hop, (0, live.HOP - len(hop)))
            d.mic.q.put(hop)
        d.on = False
        d.mic.done.set()
    producer = threading.Thread(target=feed, daemon=True)
    start = time.perf_counter()
    producer.start()
    d._listen(1)
    producer.join(timeout=1)
    d._append_text(d.vocabulary.feed(final=True))
    return {'audio': str(audio_path), 'engine': engine, 'prediction': ''.join(d.session).strip(),
            'audio_seconds': len(audio) / 16000, 'run_seconds': time.perf_counter() - start,
            'error': d.error, 'reference': '', 'verified_reference': False}


def main():
    import live
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--folder', default=live.EVAL_DIR)
    parser.add_argument('--replay', type=Path)
    parser.add_argument('--engine', default='nemotron', choices=['nemotron', 'parakeet', 'nemotron-int8'])
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    result = replay(args.replay, args.engine) if args.replay else score(args.folder)
    output = json.dumps(result, indent=2, ensure_ascii=False)
    if args.out:
        args.out.write_text(output, encoding='utf-8')
    print(output)


if __name__ == '__main__':
    main()
