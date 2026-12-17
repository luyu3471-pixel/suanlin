"""Recalculate committed summaries and check experiment pairing and coverage."""
import json
from pathlib import Path
from statistics import mean

from tools.p1_bench import CASES, MODES, summarize


def verify():
    root = Path(__file__).resolve().parents[1] / 'reports' / 'p1'
    pairs = {}
    for label in ('calibration', 'paired', 'evaluation'):
        data = json.loads((root / (label + '.json')).read_text(encoding='utf8'))
        assert set(data['cases']) == set(CASES)
        keys = set()
        for case, group in data['cases'].items():
            trials = group['trials']
            assert len(trials) == 36 and summarize(trials) == group['summary']
            for i in range(1, 7):
                runs = [r for r in trials if r['round'] == i]
                assert len(runs) == len(MODES) and {r['policy'] for r in runs} == set(MODES)
                assert len({r['digest'] for r in runs}) == 1
                keys.add((case, runs[0]['digest']))
                for r in runs:
                    assert sorted(t['index'] for t in r['tasks']) == list(range(6))
                    assert all(t['equal'] for t in r['tasks'])
        pairs[label] = keys
        big = [t for r in data['cases']['mixed']['trials'] for t in r['tasks'] if t['bytes'] > 16384]
        assert len(big) == 108
        mae = mean(abs(t['predicted_ms'] - t['actual_ms']) for t in big)
        print(f'{label}: 648 checks, mixed large-task service MAE {mae:.2f} ms')
    assert pairs['paired'] == pairs['calibration']
    assert not pairs['evaluation'].intersection(pairs['paired'])


if __name__ == '__main__':
    verify()
