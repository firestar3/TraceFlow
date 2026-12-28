# TraceFlow decorator guide

These examples use `from traceflow import watch`. Run each independently after installing `traceflow-py`.
See the [CLI and decorator reference](../README.md) for the complete list of options.

## 1. Execution Time Tracking

Every traced call automatically measures wall-clock time.

```python
from traceflow import watch
import time

@watch(track_time=True)
def slow_add(a, b):
    time.sleep(0.05)
    return a + b

slow_add(10, 20)
```

```
slow_add(a=10, b=20)
└── return 30 [0.0508s]
```

Set `track_time=False` to hide timings.

```python
from traceflow import watch

@watch(track_time=False)
def add(a, b):
    return a + b

add(1, 2)
```

```
add(a=1, b=2)
└── return 3
```

You can also wrap a `functools.partial`. TraceFlow shows the original
function name and the arguments that the caller can still supply.

```python
from functools import partial
from traceflow import watch

def price(unit_cost, quantity):
    return unit_cost * quantity

order = watch(partial(price, 7), track_time=False)
order(3)
```

```
price(quantity=3)
└── return 21
```

For a callable object without a `__name__`, TraceFlow displays the class
name. If its `__call__` method is async, the trace includes the awaited result.

---

## 2. Argument & Return Truncation

Prevent massive data structures from flooding your console with `truncate_len`.

```python
from traceflow import watch

@watch(truncate_len=30)
def process(data):
    return [x * 2 for x in data]

process(list(range(50)))
```

```
process(data=[0, 1, 2, 3, 4, 5, 6, 7, 8,...)
└── return [0, 2, 4, 6, 8, 10, 12, 14,... [0.0001s]
```

The character limit applies to both arguments and return values. For limits of one to three characters, a truncated value shows only as many dots as fit. Set `truncate_len=None` or `truncate_len=0` to disable truncation entirely.

---

## 3. Exception Tracing

TraceFlow records the exception in the tree and re-raises it so your error handler can catch it.

```python
from traceflow import watch

@watch()
def divide(a, b):
    return a / b

@watch()
def safe_math(x, y):
    return divide(x, y)

try:
    safe_math(10, 0)
except ZeroDivisionError:
    pass
```

```
safe_math(x=10, y=0)
├── divide(a=10, b=0)
│   └── ZeroDivisionError: division by zero [0.0000s]
└── ZeroDivisionError: division by zero [0.0002s]
```

The exception propagates through each level of the call tree, showing exactly where it originated and how it bubbled up.

---

## 4. Max Depth Limiting

Reduce noise in deeply recursive functions by capping the trace depth.

```python
from traceflow import watch

@watch(max_depth=2)
def deep_fib(n):
    if n <= 1:
        return n
    return deep_fib(n - 1) + deep_fib(n - 2)

deep_fib(4)
```

```
deep_fib(n=4)
├── deep_fib(n=3)
│   └── return 2 [0.0000s]
├── deep_fib(n=2)
│   └── return 1 [0.0000s]
└── return 3 [0.0002s]
```

Calls beyond `max_depth` still execute normally — they just aren't traced.

---

## 5. Async Function Support

Decorated coroutines buffer their output. With `asyncio.gather`, the order of sibling calls in the tree can depend on which task completes first.

```python
import asyncio
from traceflow import watch

@watch()
async def fetch_data(id):
    await asyncio.sleep(0.01)
    return f"data_{id}"

@watch()
async def fetch_all():
    return await asyncio.gather(fetch_data(1), fetch_data(2), fetch_data(3))

asyncio.run(fetch_all())
```

```
fetch_all()
├── fetch_data(id=1)
│   └── return 'data_1' [0.0208s]
├── fetch_data(id=2)
│   └── return 'data_2' [0.0208s]
├── fetch_data(id=3)
│   └── return 'data_3' [0.0207s]
└── return ['data_1', 'data_2', 'data_3'] [0.0218s]
```

---

## 6. File Export

Use `export_path` to append trace output to a UTF-8 file.

```python
from traceflow import watch

@watch(export_path="trace_output.txt")
def fibonacci(n):
    if n <= 1:
        return n
    return fibonacci(n - 1) + fibonacci(n - 2)

fibonacci(3)
# -> Trace written to trace_output.txt
```

Create the parent directory first. A configured logger takes precedence over
`export_path`. If a file, stdout or logger raises an error while receiving a
trace, the watched code still runs and keeps its return value or exception.
TraceFlow issues a `RuntimeWarning` with the destination and error type. It
omits the trace and the error message, and never sends a failed export to
another destination. Each decorator or block retries on later writes and
suppresses repeated warnings until a write succeeds. A logger that handles
its own errors may report them separately.

---

## 7. Global Enable / Disable

`traceflow.disable()` suppresses tracing until you call `traceflow.enable()`. Decorated functions keep running.

```python
import traceflow
from traceflow import watch

@watch()
def add(a, b):
    return a + b

add(1, 2)           # Trace is printed

traceflow.disable()
add(3, 4)           # No trace output, but returns 7 normally

traceflow.enable()
add(5, 6)           # Trace resumes
```

```
add(a=1, b=2)
└── return 3 [0.0000s]
add(a=5, b=6)
└── return 11 [0.0000s]
```

Use `traceflow.is_enabled()` to check the current state.

---

## 8. Variable State Tracking

See exactly how local variables change inside a function, line by line. Parameters are captured as a baseline and not logged (they're already visible in the call signature).

```python
from traceflow import watch

@watch(track_vars=True)
def compute(x, y):
    total = x + y
    doubled = total * 2
    message = f"Result: {doubled}"
    return doubled

compute(5, 3)
```

```
compute(x=5, y=3)
│   · total = 8
│   · doubled = 16
│   · message = 'Result: 16'
└── return 16 [0.0002s]
```

You can track changes inside loops as well.

```python
from traceflow import watch

@watch(track_vars=True)
def sum_list(items):
    total = 0
    for val in items:
        total += val
    return total

sum_list([10, 20, 30])
```

```
sum_list(items=[10, 20, 30])
│   · total = 0
│   · val = 10
│   · total = 10
│   · val = 20
│   · total = 30
│   · val = 30
│   · total = 60
└── return 60 [0.0007s]
```

Variable tracking uses Python's trace hook and adds overhead. Use it on selected sync or async functions in text mode. It compares snapshots at line events and may miss changes on the final line.

If a debugger, coverage tool or TraceFlow's exact recorder already owns
`sys.settrace`, `@watch` skips variable tracking for that call. Function
arguments, results and timing still follow your decorator settings.

### Selective Variable Tracking

If you only care about specific variables, pass a list of names instead of `True`. All other locals will be ignored.

```python
from traceflow import watch

@watch(track_vars=['total', 'doubled'])
def compute(x, y):
    total = x + y
    doubled = total * 2
    message = f'Result: {doubled}'
    return doubled

compute(5, 3)
```

```
compute(x=5, y=3)
│   · total = 8
│   · doubled = 16
└── return 16 [0.0003s]
```

Notice that `message` is not logged because it was not in the filter list.

---

## 9. Capture Prints (Console Interception)

Use `capture_prints=True` to show printed lines in the tree. The stdout wrapper is removed when the last capture ends. With `export_json=True`, the lines appear in a `prints` array in the call record.

```python
from traceflow import watch

@watch(capture_prints=True)
def process_data():
    print("Loading data...")
    print("Processing...")
    return True

process_data()
```

```
process_data()
│   · print: Loading data...
│   · print: Processing...
└── return True [0.0028s]
```

---

## 10. Python `logging` Integration

Use a Python `logger` to send tree output to your logging handlers. The default level is `logging.DEBUG`.

```python
import logging
from traceflow import watch

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("my_app")
logger.setLevel(logging.DEBUG)

@watch(logger=logger, log_level=logging.INFO)
def authenticate_user(user_id):
    return True

authenticate_user(42)
```

```
INFO:my_app:authenticate_user(user_id=42)
INFO:my_app:└── return True [0.0000s]
```

---

## 11. Memory Profiling

`track_memory=True` measures the change in memory tracked by `tracemalloc`
across the process. Other threads and tasks can affect the result.
If TraceFlow starts tracing, it stops when the last overlapping measurement
ends, including on exceptions or cancellation. If your application already
started tracing, TraceFlow leaves that session and its settings intact.

```python
from traceflow import watch

@watch(track_memory=True)
def load_large_dataset():
    return [x for x in range(10000)]

load_large_dataset()
```

```
load_large_dataset()
└── return [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, ... [0.0095s] [+0.3787 MB]
```

---

## 12. Class-Level Decorator (`@watch_class`)

`@watch_class` and `@watch_class(...)` wrap Python instance methods, static methods, class methods and `__init__`. They skip properties and other special methods. You can use the same options as `@watch`.

```python
from traceflow import watch_class

@watch_class(track_time=False)
class DataProcessor:
    def __init__(self, data):
        self.data = data

    def process(self):
        return self._transform(self.data)

    def _transform(self, data):
        return [x * 2 for x in data]

processor = DataProcessor([1, 2, 3])
processor.process()
```

```
__init__(self=<__main__.DataProcessor object at ...>, data=[1, 2, 3])
└── return None
process(self=<__main__.DataProcessor object at ...>)
├── _transform(self=<__main__.DataProcessor object at ...>, data=[1, 2, 3])
│   └── return [2, 4, 6]
└── return [2, 4, 6]
```

---

## 13. Keyword Arguments

TraceFlow displays both positional and keyword arguments.

```python
from traceflow import watch

@watch()
def greet(name, greeting="Hello", punctuation="!"):
    return f"{greeting}, {name}{punctuation}"

greet("Aarav", greeting="Hey", punctuation="!!")
```

```
greet(name='Aarav', greeting='Hey', punctuation='!!')
└── return 'Hey, Aarav!!' [0.0001s]
```

---

## 14. Data Masking (Security)

Pass a list of names to `mask_args` to replace matching parameters and individual
`**kwargs` keys with `***`. During variable tracking, TraceFlow also checks
the arguments of wrappers that use `functools.wraps`. A wrapper's `*args`
tuple stays hidden when it can contain a masked positional argument.
If TraceFlow can't match values to parameter names,
it hides all supplied argument values when masking is enabled. Set `track_return=False`
to hide the result. Prints, exception messages, copies in other variables and nested
data may still contain sensitive values.

```python
from traceflow import watch

@watch(mask_args=['password', 'secret_key'], track_return=False)
def login(username, password, secret_key=None):
    return "example"

login("aarav", "example", secret_key="example")
```

```
login(username='aarav', password=***, secret_key=***)
└── return <hidden> [0.0000s]
```

---

## 15. Return Assertions (`assert_return`)

Pass a predicate to `assert_return`. If it returns `False` or raises, the trace contains a warning and your function still returns its result.

```python
from traceflow import watch

@watch(assert_return=lambda x: x > 0)
def process_positive_only(val):
    return val

process_positive_only(-5)
```

```
process_positive_only(val=-5)
│   · [WARNING] assert_return failed
└── return -5 [0.0000s]
```

---

## 16. Context Manager (`watch_block`)

Use `watch_block` to group related operations in the tree. Blocks support nesting, timing, `capture_prints`, and `track_memory`.
You can reuse the same block in nested `with` statements, separate threads
or concurrent tasks. Each entry keeps its own depth, timing and print capture.

```python
from traceflow import watch_block

with watch_block("Main Pipeline"):
    with watch_block("Step 1: Load Data"):
        data = [1, 2, 3]
    with watch_block("Step 2: Process"):
        result = sum(data)
```

```
Main Pipeline
├── Step 1: Load Data
│   └── done [0.0000s]
├── Step 2: Process
│   └── done [0.0000s]
└── done [0.0001s]
```

A block can also capture printed output.

```python
from traceflow import watch_block

with watch_block("Print Test", capture_prints=True):
    print("Hello from inside a block!")
```

```
Print Test
│   · print: Hello from inside a block!
└── done [0.0001s]
```

---

## 17. JSON Export (Observability)

`export_json=True` emits one JSON Lines record per completed call. This differs from the CLI’s `--json` report, which contains the entire run in one document.

```python
from traceflow import watch

@watch(export_json=True)
def parse_data(item_id, debug=False):
    if not debug:
        return {"status": "ok"}
    raise ValueError("Debug failed")

parse_data(42)
```

```json
{
  "name": "parse_data",
  "depth": 0,
  "timestamp": "2026-12-19T08:09:39.078831+00:00",
  "thread_id": 1234,
  "args": {
    "item_id": "42",
    "debug": "False"
  },
  "duration_ms": 27.097,
  "return": "{'status': 'ok'}"
}
```

---

## 18. Multi-Threading Support

`thread_safe=True` buffers a call tree until the outer buffered call or block
finishes. Async functions buffer automatically. Within one process, TraceFlow
serializes buffered writes to stdout and to files. Consecutive lines from
one file exporter share a handle. The watched functions can run concurrently.

Use the option on every root that writes to a shared destination. Unbuffered
calls, ordinary application output and other processes can still interleave.
Switching destinations splits a tree into separate groups. Loggers receive
one record per line and handle their own synchronization.

```python
import concurrent.futures
from traceflow import watch

@watch(thread_safe=True)
def threaded_worker(worker_id):
    return f"Worker {worker_id} done"

with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
    futures = [executor.submit(threaded_worker, i) for i in range(3)]
```
