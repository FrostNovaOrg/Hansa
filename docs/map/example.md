# `hansa/example`

## Responsibility

`hansa example`: a small sample project (a receipt program with its test and data), a desk for it and a first task in the desk's notes, made without starting anything, with the next steps printed in English or Chinese. It does not start the server or the coordinator; the principal does that from the menu ([bringing up](bringing-up.md)). The command is parsed in [cli](cli.md).

## Where to enter

- `hansa/example/__init__.py::make`: making the sample's repository, desk and lane.
- `hansa/example/__init__.py::next_steps` and `hansa/example/__init__.py::STEPS`: what it prints next, in both languages.
- `hansa/example/first-task.md`: the task the principal gives the coordinator.
- `hansa/example/sample_receipt.py`, `hansa/example/sample_test_receipt.py`, `hansa/example/sample_receipt.txt`: the sample's files, copied under the names in `COPY`.

## Data

None in an existing desk: it makes a new folder with its own repository and desk, and lists that desk on the account's desk list.

## Dependencies

It imports `alert`, `menu` and `up` at load and `cli` inside a function; only `cli` imports it, inside `hansa example`. The sample's test imports `receipt`, the name the sample file is copied to, so it runs only in the made repository.

## Traps

- The sample's files ship with hansa only as `.py`, `.md` and `.txt` files directly in this folder (`hansa/__init__.py::shipped`).
- The printed steps name menu keys; when the menu's keys change ([bringing up](bringing-up.md), `hansa/menu.py`), change them here in both languages.

## Documentation

[Try the sample first](../getting-started.md#try-the-sample-first).
