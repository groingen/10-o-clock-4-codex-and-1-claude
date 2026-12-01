import math
from collections import defaultdict

from .dataset import DIGIT_COUNT
from .model import CTC_BLANK


LOG_ZERO = -math.inf


def log_add(first, second):
    if first < second:
        first, second = second, first
    return first if second == LOG_ZERO else first + math.log1p(math.exp(second - first))


def decode_one(scores, target_length, beam_width):
    # Each prefix has separate probability mass for paths ending in blank and in a digit.
    beam = {(): (0.0, LOG_ZERO)}
    for step_index, step in enumerate(scores, 1):
        candidates = defaultdict(lambda: [LOG_ZERO, LOG_ZERO])
        for prefix, (blank, digit) in beam.items():
            total = log_add(blank, digit)
            same = candidates[prefix]
            same[0] = log_add(same[0], total + step[CTC_BLANK])
            for token, score in enumerate(step[:CTC_BLANK]):
                repeats = bool(prefix and prefix[-1] == token)
                if repeats:
                    same[1] = log_add(same[1], digit + score)
                if len(prefix) < target_length:
                    extended = candidates[(*prefix, token)]
                    extended[1] = log_add(extended[1], (blank if repeats else total) + score)

        by_length = defaultdict(list)
        remaining = len(scores) - step_index
        for prefix, state in candidates.items():
            if len(prefix) + remaining >= target_length and log_add(*state) > LOG_ZERO:
                by_length[len(prefix)].append((prefix, state))
        beam = {
            prefix: state
            for group in by_length.values()
            for prefix, state in sorted(group, key=lambda item: log_add(*item[1]), reverse=True)[:beam_width]
        }

    if not beam:
        return ""
    prefix = max(beam, key=lambda item: log_add(*beam[item]))
    return "".join(map(str, prefix))


def decode_fixed_length(log_probs, lengths, target_length=DIGIT_COUNT, beam_width=24):
    if target_length < 1 or beam_width < 1:
        raise ValueError("Длина строки и ширина поиска должны быть положительными.")
    scores = log_probs.detach().transpose(0, 1).tolist()
    return tuple(decode_one(steps[:length], target_length, beam_width)
                 for steps, length in zip(scores, lengths.tolist()))
