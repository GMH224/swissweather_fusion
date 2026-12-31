# v0.4.2 evidence

- `mutations.py`: 26 deliberate code breaks; each must fail a test. Needs a
  Python 3.14 environment with `homeassistant==2026.12.3`,
  `requirements-test.txt` and `requirements-test-ha.txt`.
- The parser fuzz was rerun with `tools/v0_4_1_evidence/fuzz_parsers.py`.
