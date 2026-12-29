# Engine parity against OpenGAMS 0.6.3

| Source | Programs | Equal | Different | Unsupported or unmeasured |
| --- | ---: | ---: | ---: | ---: |
| tests | 14773 | 7119 | 760 | 6894 |
| library | 7 | 5 | 0 | 2 |
| tutorials | 7 | 3 | 0 | 4 |
| public | 304 | 151 | 25 | 128 |
| random | 5000 | 2859 | 0 | 2141 |
| steel | 1 | 0 | 0 | 1 |
| manage | 4 | 0 | 0 | 4 |

A dash means no completed sweep. An equal refusal matches the diagnostic,
including its class, message, original position and include chain. A Rust
feature gap never counts as a matching refusal. Crashes are differences.
An unavailable reference, timeout or job requiring external execution stays
unmeasured. See [STATUS.md](STATUS.md) for reproduction and coverage limits.

Tests are distinct source jobs recorded during discovery. Tutorials count
runnable GAMS blocks. The steel row repeats one program from the public
corpus, with 29 scenarios in that job. Random cases use seeds starting at 0.
MANAGE counts source invocations replayed with captured inputs. These are
intermediate checks. An end-to-end run must produce its own inputs for later steps.
