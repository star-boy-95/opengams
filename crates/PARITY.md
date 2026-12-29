# Engine parity against OpenGAMS 0.6.3

| Source | Programs | Equal | Different | Unsupported or unmeasured | Exact before solve |
| --- | ---: | ---: | ---: | ---: | ---: |
| tests | 14773 | 9601 | 1044 | 4128 | 6216/6216 |
| library | 7 | 7 | 0 | 0 | 7/7 |
| tutorials | 7 | 6 | 1 | 0 | 7/7 |
| public | 304 | 208 | 40 | 56 | 125/130 |
| random | 5000 | 4483 | 207 | 310 | 5000/5000 |
| steel | 1 | 1 | 0 | 0 | 1/1 |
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
Of 175 published steel percentages, 58 are within half a unit of the last
printed digit and 0 are missing. The largest absolute deviation is
2.509196 percentage points. Both engines produced identical results CSV files.
This comparison is independent of the Python parity score.
MANAGE counts the source invocations of a complete workflow. Later steps
consume Rust-generated files. The comparison supplies the same external
clock and memory readings, scratch name and workbook clock to each side.
