# OpenGAMS Tutorials

Five complete examples. Install OpenGAMS first, as shown in the [README](../../README.md#install). `pip install opengams` is enough: the examples need no other solver and no other package.

| Tutorial | What you do | You need to know |
| --- | --- | --- |
| [1. Scenarios in GAMS](01_gms_scenarios.md) | A transport model over several periods, solved for four scenarios in a loop and saved as a CSV file; then with integer decisions (MIP) and with rising costs (NLP) | GAMS |
| [2. Models in Python](02_opengamspy.md) | An electricity model, a consumer model and a carbon price scenario, written in Python instead of GAMS | Python |
| [3. Data exchange](03_gdx_ogdx_connect.md) | Read and write GDX, JSON and CSV files; prepare data with GAMS Connect | GAMS and Python |
| [4. Equilibrium models (MCP)](04_mcp_equilibrium.md) | Trade between regions with a tariff and a quota; a small general equilibrium model with a tax; common errors | GAMS |
| [5. A small open-economy CGE model](05_small_cge.md) | A three-sector open-economy CGE model calibrated from a SAM, with balance and homogeneity checks, two tariff-removal closures and a CSV results table | GAMS |

Save a `gams` example as a file, for example `model.gms`, and run it with `opengams run model.gms`. Save a `python` example as `example.py` and run it with `python example.py`.

The tests of OpenGAMS run every example and check the results ([`tests/test_tutorials.py`](../../tests/test_tutorials.py)).

For larger models, install IPOPT or HiGHS; the models need no change. See [Choosing a solver](../GETTING_STARTED.md#7-choosing-a-solver).
