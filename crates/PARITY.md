# Engine parity against OpenGAMS 0.6.3

| Source | Programs | Equal | Different | Unsupported or unmeasured | Exact before solve |
| --- | ---: | ---: | ---: | ---: | ---: |
| tests | 14773 | 9077 | 970 | 4726 | 6210/6210 |
| library | 7 | 7 | 0 | 0 | 7/7 |
| tutorials | 7 | 5 | 0 | 2 | 7/7 |
| public | 304 | 177 | 58 | 69 | 125/130 |
| random | 5000 | 3935 | 176 | 889 | 5000/5000 |
| steel | 1 | 0 | 0 | 1 | 1/1 |
| manage | 4 | 4 | 0 | 0 | 4/4 |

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
MANAGE counts the source invocations of a complete workflow. Later steps
consume Rust-generated files. The comparison supplies the same external
clock and memory readings, scratch name and workbook clock to each side.
