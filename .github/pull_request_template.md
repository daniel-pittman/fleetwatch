### What this PR changes
- 

### Steps to review
1. Check out the branch.
2. Install: `pip install -e ".[memory,test]" numpy` (inside a virtualenv).
3. Lint: `ruff check .` and the leak check: `python scripts/leak_check.py`
4. Run the suite: `FLEETWATCH_NO_MIGRATE=1 python -m unittest discover -s tests`
5. Describe how to see the change running (the command, the screen, what you should see).

### Checklist
- [ ] Tests cover the change.
- [ ] The README, help text and `docs/` describe the change, and changed screens have new screenshots (see CONTRIBUTING, "Keep the docs current").
- [ ] Fixtures, docs and examples use fictional names and paths only (no real people, home directories, email addresses or cloud-drive paths).
- [ ] No credentials or tokens in the diff.
- [ ] Nothing personal in the design: no default into a private folder, no undeclared program, nothing keyed to one person's tools or naming (see CONTRIBUTING); this body passed `python scripts/leak_check.py --text`.
