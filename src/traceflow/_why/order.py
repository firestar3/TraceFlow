"""Reproducible collection order and order-preserving failure reduction."""

import hashlib


def shuffle(items, seed):
    # Sorting by a stable per-node rank also preserves the relative order
    # of the remaining tests when a developer selects a smaller suite.
    prefix = str(seed).encode("ascii") + b"\0"

    def rank(name):
        return hashlib.sha256(prefix + name.encode("utf-8", "surrogatepass")).digest()

    def key(item):
        module = item.nodeid.partition("::")[0]
        return rank(module), rank(item.parent.nodeid), rank(item.nodeid)

    items.sort(key=key)


def reduce_order(tests, reproduces):
    """Shrink a verified order. None means the verifier can make no more checks."""
    groups = [len(tests)]
    while max(groups) > 1:
        size = max(groups)
        index = groups.index(size)
        first = sum(groups[:index])
        # Keeping the larger side costs one replay. Keeping the smaller
        # costs two, so give it fewer tests to narrow down afterwards.
        left = round(size * 0.4)
        middle = first + left
        for start, end in ((first, middle), (middle, first + size)):
            trial = tests[:start] + tests[end:]
            outcome = reproduces(trial)
            if outcome is None:
                return tests
            if outcome:
                tests = trial
                groups[index] -= end - start
                break
        else:
            # Both sides may be needed. Narrow them independently while
            # keeping the other groups in their original order.
            groups[index:index + 1] = [left, size - left]

    # Changes elsewhere can make an earlier, unsuccessful removal viable.
    index = 0
    while len(tests) > 1 and index < len(tests):
        trial = tests[:index] + tests[index + 1:]
        outcome = reproduces(trial)
        if outcome is None:
            break
        if outcome:
            tests = trial
            index = 0
        else:
            index += 1
    return tests
