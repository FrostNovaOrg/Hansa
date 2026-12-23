# `hansa/bench`, `contrib/bench`

## Responsibility

The optional Linux test bench: a disposable Debian VM under Lima on an Apple silicon Mac, where a worker hands in a script for offline Linux server, browser and terminal checks and gets its evidence back. `hansa/bench/` holds the host side (building and managing the VM, the acceptance self-test, the hand-in channel, the broker that runs hand-ins, the source snapshot) and the guest's gateway; `contrib/bench/` holds the guest recipe: the Lima configuration, the provisioning script, the firewall rules and kernel settings. Registering a worker for the bench and polling it each round is [run](run.md)'s; the `hansa bench` commands are parsed in [cli](cli.md).

## Where to enter

- `hansa/bench/manage.py::command`, `hansa/bench/manage.py::build` and `hansa/bench/manage.py::acceptance_problem`: the coordinator's commands, the build, and whether the bench may accept hand-ins.
- `hansa/bench/selftest.py::run` and `hansa/bench/probes.py::fixtures`: the acceptance checks.
- `hansa/bench/channel.py::Channel` and `hansa/bench/channel.py::submit`: the worker's hand-in queue.
- `hansa/bench/broker.py::Broker`: polling channels and running hand-ins.
- `hansa/bench/snapshot.py::export`: the source a hand-in sends.
- `hansa/bench/vm.py::VM`: the Lima transport.
- `hansa/bench/guest.py::main`: the guest's gateway.
- `contrib/bench/lima.yaml` and `contrib/bench/provision.sh`: the guest.

## Data

The bench's settings (`bench` in the settings), its private state under `.hansa/bench/`, the kept system image, the acceptance record, and each hand-in's channel and artifacts.

## Dependencies

`hansa/bench/archive.py`, `hansa/bench/probes.py` and `hansa/bench/vm.py` import nothing of hansa; `archive` is installed alone in the guest. `manage` uses the desk checked by `hansa/cli.py::_prepare_start`. `snapshot` imports `desk`, `run` and `attach`. `run` and `cli` import the bench inside functions only; nothing outside the bench imports it at load.

## Traps

- Any change to the recipe, the guest files or the host broker, channel, snapshot, VM, probes or self-test changes the recipe's hash (`hansa/bench/manage.py::recipe_hash`; `manage` and `image` are not in it) and needs a rebuild and a new self-test before `on`; most files' docstrings name the controls to keep.
- Hand-ins are untrusted: keep the caps, the epochs and the stop on uncertainty.
- Its tests are numbered classes under `tests/bench/`, run through `tests/test_hansa.py`, with clocks and connections of their own.

## Documentation

[The Linux test bench](../bench.md), [Bench test clocks and connections](../testing.md#bench-test-clocks-and-connections).
