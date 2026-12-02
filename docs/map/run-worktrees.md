# `hansa/run_worktrees.py`

## Responsibility

Prepare the checkout for a worker, verifier, merge check or lane try. Guard Git's files before using the checkout. Stage and commit the worker's changes, then scan the change that would land. [Run](run.md) imports these names for existing callers.

## Worktree preparation and Git state

- `hansa/run_worktrees.py::prepare` chooses the starting commit and task branch. For `retry --update`, `hansa/run_worktrees.py::update_branch` merges the current base into the task branch. `hansa/run_worktrees.py::ready_worktree` creates or checks the linked worktree and sets aside earlier work. `hansa/run_worktrees.py::LaneCannotStart` carries the reason a lane must wait.
- `hansa/run_worktrees.py::git_write_deny` and `hansa/run_worktrees.py::make_git_write_deny` build the sandbox's Git write denials. `hansa/run_worktrees.py::git_folders_kept` shares folder lookups within one start.
- `hansa/run_worktrees.py::NO_SUBMODULES` and `hansa/run_worktrees.py::worktree_git_settings` govern Git in the checkout. `hansa/run_worktrees.py::no_hooks` creates the empty hooks folder on first use and keeps it in `hansa/run_worktrees.py::_NO_HOOKS`.
- `hansa/run_worktrees.py::check_git_file` and `hansa/run_worktrees.py::check_git_folder` check the linked worktree's pointers. `hansa/run_worktrees.py::check_head`, `hansa/run_worktrees.py::check_branch_ref` and `hansa/run_worktrees.py::check_no_operation` guard the branch and pending Git operations.
- `hansa/run_worktrees.py::refuse_repos_inside` checks for nested repositories. `hansa/run_worktrees.py::clear_project_files` uses [worker support](worker-support.md) to restore the project's agent settings.

## Commits and landing

- `hansa/run_worktrees.py::full_paths` through `hansa/run_worktrees.py::commit_work` cover path spellings, Git guards and commits. `hansa/run_worktrees.py::stage_work` and `hansa/run_worktrees.py::commit_work` use `hansa/run_worktrees.py::stage_tree` to check the staged tree against protected paths and the files on disk.
- `hansa/run_worktrees.py::words_in_merge`, `hansa/run_worktrees.py::keys_in_change` and `hansa/run_worktrees.py::markers_in_change` inspect the proposed change. `hansa/run_worktrees.py::markers_text` reports where conflict markers occur.
