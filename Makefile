# crewboard — the CLI is one python3 file with no dependencies, so the whole
# verification is: does it compile, and do the pure helpers decide what the tests
# say they decide. No network, no board, no install step in between.
.PHONY: test crew-check

test:
	python3 -m py_compile crew.py test_crew.py fakeboard.py
	python3 test_crew.py

crew-check:
	@python3 crew.py check || (echo "crew check FAILED — coordinate before you commit" && exit 1)
