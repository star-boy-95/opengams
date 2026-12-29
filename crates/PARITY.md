# Engine parity against OpenGAMS 0.6.3

| Source | Programs | Equal | Different | Unsupported or unmeasured | Exact before solve |
| --- | ---: | ---: | ---: | ---: | ---: |
| tests | 14773 | 8956 | 980 | 4837 | 6210/6210 |
| library | 7 | 5 | 1 | 1 | 7/7 |
| tutorials | 7 | 3 | 2 | 2 | 7/7 |
| public | 304 | 171 | 63 | 70 | 122/130 |
| random | 5000 | 3765 | 159 | 1076 | 5000/5000 |
| steel | 1 | 0 | 0 | 1 | 1/1 |
| manage | 4 | 0 | 3 | 1 | 4/4 |

The last column counts identical states immediately before the first
solve, over jobs where both runs supplied that snapshot. It includes
partial runs. Only complete observations can count as equal. A dash means
there is no comparison in that cell.

An equal refusal matches the diagnostic,
including its class, message, original position and include chain. A Rust
feature gap never counts as a matching refusal. Crashes are differences.
An unavailable reference, timeout or job requiring external execution stays
unmeasured. See [STATUS.md](STATUS.md) for reproduction and coverage limits.

Tests are distinct source jobs recorded during discovery. Tutorials count
runnable GAMS blocks. The steel row repeats one program from the public
corpus, with 29 scenarios in that job. Random cases use seeds starting at 0.
MANAGE counts source invocations replayed with captured inputs. These are
intermediate checks. An end-to-end run must produce its own inputs for later steps.
